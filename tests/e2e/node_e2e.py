"""端到端演练的各个场景，由 ``node_e2e.sh`` 调用。每个阶段都可以在保留的环境里单独重跑。

时间上的捷径只有一处：灰度的观察期至少 1 小时，演练里把管理后台数据库里的开始时间往前拨，判断逻辑仍由管理后台自己执行。
"""

import json
import re
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path

from support import DEPLOY_DIR, STATE_DIR, ZONE, E2EError, Node, Site, check, copy_text, docker, fail, log, wait_for
from world import HUB_URL, PREFIX, RELEASE_BASE_URL, World

DOCKER_MIRROR = "https://mirrors.aliyun.com/docker-ce/linux"
MILLIS_PER_HOUR = 3_600_000
CANARY_HOURS_SHIFT = 1
ADVANCE_SECONDS = 150
UPDATE_SECONDS = 420
TIMER_SECONDS = 420
INVITE_PATTERN = re.compile(r'data-testid="invite-code">([^<]+)<')
SETUP_CODE_PATTERN = re.compile(r"开通码：(\S+)")
RESTORED_STEPS = ("download", "backup", "migrate")
"""被杀后一定退回旧版本的步骤。"""
SETTLED_STEPS = ("start", "health")
"""新版本的容器可能已经建好，被杀后补完或退回都算恢复。"""
MARKER_TABLE = "e2e_marker"
ROLLBACK_QUESTION = "请输入要回到的版本号"
LIST_JOURNAL = f"ls {DEPLOY_DIR}/.deploy-journal 2>/dev/null; true"
KILL_UPDATER = "pkill -KILL -f 'note-cue-node|deploy/deploy.sh|deploy.sh --node'"


# ---------- 公共动作 ----------


def owner_site(world: World) -> Site:
    """以所有者登录管理后台。"""
    site = world.hub_site()
    site.secret = world.state["owner_totp"]
    site.post("/login", "/login", identifier="owner", password=world.state["owner_password"])
    site.post("/login/totp", "/login/totp", code=site.code())
    return site


def release_action(world: World, sequence: int, action: str) -> None:
    """在发布管理页对一个版本执行需要二次验证的动作。"""
    site, path = owner_site(world), f"/admin/releases/{sequence}"
    response = site.post(
        f"{path}/{action}", path, current_password=world.state["owner_password"], totp_code=site.code()
    )
    notice = response.headers["location"].rpartition("=")[2]
    check(not notice.startswith(("reauth", "state")), f"{action} v0.0.{sequence}（{notice}）")


def enable_rollout(world: World) -> None:
    """打开自动灰度并把观察期缩到最短；要二次验证，没填口令时不保存。"""
    site, fields = owner_site(world), {"rollout_enabled": "on", "canary_hours": "1"}
    site.post("/admin/system/rollout", "/admin/system", status=400, **fields)
    password = world.state["owner_password"]
    response = site.post(
        "/admin/system/rollout", "/admin/system", current_password=password, totp_code=site.code(), **fields
    )
    check(response.headers["location"].endswith("saved"), "打开自动灰度要二次验证")


def release_state(world: World, sequence: int) -> str:
    """管理后台里一个版本的状态与暂停原因。"""
    rows = world.hub_sql("SELECT state, pause_reason FROM release WHERE sequence = ?", sequence)
    return "/".join(filter(None, rows[0])) if rows else ""


def release(world: World, sequence: int, base: int, *, is_broken: bool = False) -> None:
    """构建并发布一个版本；重跑阶段时已经发布过的不再做。"""
    if str(sequence) not in world.state.get("published", []):
        world.build_app(sequence, base, is_broken=is_broken)
        world.publish(sequence)
        world.save(published=[*world.state.get("published", []), str(sequence)])


def release_next(world: World) -> int:
    """发布比已有版本都新的一版，返回它的序号。"""
    newest = max(map(int, world.state["published"]))
    release(world, newest + 1, newest)
    return newest + 1


def sync_release(world: World, sequence: int) -> None:
    """让管理后台发现刚发布的版本。"""
    world.restart_hub()
    wait_for(lambda: release_state(world, sequence), f"管理后台发现 v0.0.{sequence}", 60)


def wait_state(world: World, sequence: int, state: str, seconds: float = ADVANCE_SECONDS) -> None:
    """等版本进入某个状态。"""
    wait_for(lambda: release_state(world, sequence).startswith(state), f"v0.0.{sequence} 进入 {state}", seconds, 3)
    log(f"  ✓ v0.0.{sequence}：{release_state(world, sequence)}")


def complete_release(world: World, sequence: int) -> None:
    """放行一个版本，等它变成已完成。"""
    release_action(world, sequence, "approve")
    wait_state(world, sequence, "completed")


def install(world: World, site: Site, name: str, label: str, database: str) -> Node:
    """按向导给出的命令在节点上真实安装，再创建账号。"""
    location = site.post("/nodes", "/nodes/new", name=label).headers["location"]
    public_id = location.split("/")[2]
    page = site.post(f"/nodes/{public_id}/command", location, status=200).text
    command, code = copy_text(page, "node-command"), copy_text(page, "node-code")
    check(command.startswith(f"curl -fsSL {RELEASE_BASE_URL}/download/"), "安装命令从发布页下载")
    check(code not in command, "安装码不在命令里")
    # docs/node.md 写给国内服务器的换镜像站办法
    command = command.replace("sudo bash", f"sudo NOTE_CUE_DOCKER_APT_URL={DOCKER_MIRROR} bash")
    world.save(**{f"{name}_id": public_id, f"{name}_command": command})
    node = world.create_node(name)
    wait_for(lambda: node.sh("systemctl is-system-running", is_checked=False) in ("running", "degraded"), "节点开机")
    started = time.monotonic()
    output = node.talk(command, [("直接回车选 1：", database), ("然后按回车：", code), ("请输入域名", node.domain)])
    (world.work / f"install-{name}.log").write_text(output)
    log(f"  安装用时 {time.monotonic() - started:.0f} 秒")
    check("第 7 步，共 7 步" in output and "网站已安装" in output, "七步全部完成")
    check(wait_for(node.is_healthy, "网站能打开", 60), "网站能打开")
    setup_code = SETUP_CODE_PATTERN.search(output)
    check(setup_code, "终端里显示了开通码")
    create_account(world, node, setup_code[1])
    step = json.loads(site.page(f"/nodes/{public_id}/progress"))["step"]
    check(step == 5, "向导进到最后一屏")
    check(code not in node.sh("cat /var/log/note-cue-node/*.log; journalctl --no-pager"), "安装码不在日志里")
    return node


def node_site(node: Node) -> Site:
    """访问节点网站的客户端。"""
    return Site(f"https://{node.domain}", {node.domain: node.port}, None)


def create_account(world: World, node: Node, setup_code: str) -> None:
    """在 ``/setup`` 创建所有者并开启二步验证。"""
    site, password = node_site(node), secrets.token_urlsafe(18)
    fields = {"username": "host", "email": "host@example.com", "password": password, "password_confirm": password}
    site.post("/setup", "/setup", status=401, setup_code=secrets.token_urlsafe(16), **fields)
    site.post("/setup", "/setup", setup_code=setup_code, **fields)
    site.enable_totp()
    site.page("/setup", status=404)
    check(True, "错误的开通码被拒；创建账号后 /setup 是 404")
    world.save(**{f"{node.name}_password": password, f"{node.name}_totp": site.secret})
    create = f"CREATE TABLE {MARKER_TABLE} (value INTEGER)"
    if node.is_heavy:
        node.compose(f'exec -T postgres psql -U note_cue -d note_cue -c "{create}"')
    else:
        node.query(create)


def host_site(world: World, node: Node) -> Site:
    """以节点主人登录节点的网站。"""
    site = node_site(node)
    site.secret = world.state[f"{node.name}_totp"]
    site.post("/login", "/login", identifier="host", password=world.state[f"{node.name}_password"])
    site.post("/login/totp", "/login/totp", code=site.code())
    return site


def approve_on_page(world: World, node: Node, sequence: int) -> None:
    """在「系统更新」页同意安装，由路径单元触发更新。"""
    site = host_site(world, node)
    password = world.state[f"{node.name}_password"]
    response = site.post(
        "/admin/update/approve",
        "/admin/update",
        sequence=str(sequence),
        current_password=password,
        totp_code=site.code(),
    )
    check(response.headers["location"].endswith("approved"), "在「系统更新」页同意安装")


def set_policy(world: World, node: Node, policy: str) -> None:
    """在「系统更新」页改更新方式。"""
    site = host_site(world, node)
    password = world.state[f"{node.name}_password"]
    site.post("/admin/update/policy", "/admin/update", policy=policy, current_password=password, totp_code=site.code())
    wait_for(lambda: node.state["update_policy"] == policy, f"更新方式改成 {policy}", 60)
    log(f"  ✓ 更新方式改成 {policy}")


def wait_version(node: Node, sequence: int) -> None:
    """等节点升到某一版，并核对网站、镜像与登记的状态。"""
    wait_for(lambda: node.status["version"] == f"v0.0.{sequence}", f"升级到 v0.0.{sequence}", UPDATE_SECONDS, 3)
    check(node.app_image() == f"{sequence:040x}", f"正在运行 v0.0.{sequence}")
    check(wait_for(node.is_healthy, "网站能打开", 60), "网站能打开")


def add_marker(node: Node, value: int) -> None:
    """写一行业务数据，用来核对有没有丢。"""
    if node.is_heavy:
        node.query(f"INSERT INTO {MARKER_TABLE} VALUES ({value}) RETURNING value")
    else:
        node.query(f"INSERT INTO {MARKER_TABLE} VALUES ({value})")


def marker(node: Node) -> str:
    """最大的标记值。"""
    return node.query(f"SELECT MAX(value) FROM {MARKER_TABLE}")


# ---------- 阶段 ----------


def stage_services(world: World) -> None:
    """测试证书与签名密钥、镜像仓库、发布页。"""
    world.create_keys()
    world.start_services()


def stage_images(world: World) -> None:
    """五个镜像与 v0.0.1。"""
    world.build_base_images()
    world.publish(1)


def stage_hub(world: World) -> None:
    """管理后台启动，所有者第一次登录，放行 v0.0.1。"""
    world.start_hub()
    wait_for(lambda: release_state(world, 1), "管理后台发现 v0.0.1", 60)
    site, password = world.hub_site(), secrets.token_urlsafe(18)
    initial = world.state["owner_initial"]
    site.post("/login", "/login", identifier="owner", password=initial)
    site.post("/account/password", "/account/password", current_password=initial, password=password,
              password_confirm=password)  # fmt: skip
    site.enable_totp()
    world.save(owner_password=password, owner_totp=site.secret)
    complete_release(world, 1)


def stage_install1(world: World) -> None:
    """Debian 13、轻量数据库：安装、核对权限边界、重复安装。"""
    node = install(world, owner_site(world), "n1", "一号", "")
    check(node.state["update_policy"] == "manual", "默认手动更新")
    check_boundaries(world, node)
    output = node.sh(world.state["n1_command"])
    check(output.count("完成") >= 6 and "已经登记过，跳过" in output, "重复安装：已做完的跳过")
    log("doctor：\n" + node.cli("doctor", is_checked=False))


def check_boundaries(world: World, node: Node) -> None:
    """容器读不到令牌，只能写请求目录；令牌不外泄。"""
    probe = node.compose(
        "exec -T app sh -c 'id -u; touch /app/node/requests/probe && rm /app/node/requests/probe && echo can-request; "
        "touch /app/node/public/probe 2>/dev/null || echo cannot-publish; ls /etc/note-cue-node 2>/dev/null; true'"
    ).split()
    check(probe == ["1000", "can-request", "cannot-publish"], "容器内 uid 1000：请求目录可写、状态目录只读、看不到配置")
    token = json.loads(node.sh("cat /etc/note-cue-node/config.json"))["node_token"]
    places = "/var/log/note-cue-node /var/lib/note-cue-node /opt/note-cue"
    search = f'read -r token; grep -rlF "$token" {places}; journalctl --no-pager | grep -F "$token"; true'
    leaks = node.sh(search, stdin=f"{token}\n")
    check(not leaks, "节点令牌不在日志、状态目录与部署目录里")
    hub_logs = docker("logs", f"{PREFIX}hub")
    check(token not in hub_logs and token not in json.dumps(world.hub_sql("SELECT * FROM node")), "管理后台只有摘要")
    check(
        node.sh("stat -c %a /etc/note-cue-node/config.json /opt/note-cue/.env").split() == ["600", "600"], "权限 0600"
    )


def stage_manual(world: World) -> None:
    """v0.0.2：完成放量后，手动更新的节点在网页上同意。"""
    node = world.node("n1")
    release(world, 2, 1)
    sync_release(world, 2)
    complete_release(world, 2)
    node.cli("check")
    check(node.status["available"]["version"] == "v0.0.2" and node.version == "v0.0.1", "看到推荐，没有自动安装")
    add_marker(node, 1)
    approve_on_page(world, node, 2)
    wait_version(node, 2)
    check(node.revision() == world.state["revisions"]["2"] and marker(node) == "1", "迁移完成，数据还在")


def stage_broken(world: World) -> None:
    """改成自动；启动必失败的 v0.0.3 自动恢复，灰度暂停。"""
    node = world.node("n1")
    enable_rollout(world)
    set_policy(world, node, "auto")
    release(world, 3, 2, is_broken=True)
    sync_release(world, 3)
    wait_state(world, 3, "canary")
    add_marker(node, 2)
    output = node.cli("run", is_checked=False)
    last = node.status["last_update"]
    check((last["sequence"], last["result"]) == (3, "rolled_back"), f"v0.0.3 自动恢复（{last['error_code']}）")
    check(node.app_image() == f"{2:040x}" and node.is_healthy(), "仍在运行 v0.0.2")
    check(node.revision() == world.state["revisions"]["2"] and marker(node) == "2", "数据库恢复到更新前，数据还在")
    wait_state(world, 3, "paused")
    node.cli("run", is_checked=False)
    check(node.status["last_update"] == last, "不会再次尝试失败过的版本")
    log(output[-300:])


def stage_canary(world: World) -> None:
    """v0.0.4：灰度节点自动更新，观察期满后放量。"""
    node = world.node("n1")
    release_action(world, 3, "withdraw")
    release(world, 4, 2)
    sync_release(world, 4)
    wait_state(world, 4, "canary")
    node.cli("run")
    wait_version(node, 4)
    check(release_state(world, 4) == "canary", "观察期内不放量")
    shift = CANARY_HOURS_SHIFT * MILLIS_PER_HOUR
    world.hub_sql("UPDATE release SET canary_started_at = canary_started_at - ? WHERE sequence = 4", shift)
    world.hub_sql("UPDATE node SET last_update_at = last_update_at - ? WHERE last_update_sequence = 4", shift)
    # 节点下次上报会把更新时间改回真实值，所以这之后不再触发上报
    wait_for(lambda: release_state(world, 4) in ("rolling", "completed"), "v0.0.4 放量", ADVANCE_SECONDS, 3)
    log(f"  ✓ 观察期满后放量：{release_state(world, 4)}")


def stage_rollback1(world: World) -> None:
    """轻量数据库的本机回滚。"""
    roll_back(world, world.node("n1"), 4, 2)


def roll_back(world: World, node: Node, current: int, previous: int) -> None:
    """回滚并核对：数据库回到更新前，最高序号不降，不再装回这一版。"""
    set_policy(world, node, "manual")
    before = marker(node)
    add_marker(node, 9000)
    node.talk("sudo note-cue-node rollback", [(ROLLBACK_QUESTION, f"v0.0.{previous}")])
    check(node.version == f"v0.0.{previous}" and node.app_image() == f"{previous:040x}", f"回到 v0.0.{previous}")
    check(node.revision() == world.state["revisions"][str(previous)], "数据库结构回到更新前")
    check(marker(node) == before, "更新之后写的数据随备份恢复而丢失（文档写明的行为）")
    check(node.state["highest_sequence"] == current, "最高序号不降低")
    node.cli("run")
    check(node.status["available"] is None, "不再推荐回滚过的版本")
    check("不能再装回去" in node.cli("update --latest"), "说明为什么不装")
    check(node.version == f"v0.0.{previous}", "也不能用 --latest 装回去")
    node.cli_fails("rollback", "没有可以回到的版本")


def stage_kill1(world: World) -> None:
    """轻量数据库：每一步被杀后恢复。"""
    kill_everywhere(world, world.node("n1"))


def kill_everywhere(world: World, node: Node) -> None:
    """在更新的每一步 ``kill -9`` 并核对恢复，中间断电一次；结束时装着最新的版本。"""
    current, sequence = node.sequence, release_next(world)
    for index, step in enumerate(RESTORED_STEPS):
        kill_update(world, node, step, 100 * sequence + index)
        check(node.sequence == current, f"{step} 被杀：恢复到旧版本")
    cut_power(node)
    check_settled(world, node, "断电")
    check(node.sequence == current, "断电后由定时器恢复到旧版本")
    for index, step in enumerate(SETTLED_STEPS):
        target = release_next(world) if index else sequence
        value = 100 * target + 50 + index
        kill_update(world, node, step, value)
        log(f"  {step} 被杀后的结果：{'补完，装着新版本' if node.sequence == target else '退回旧版本'}")
        check(node.sequence in (current, target), f"{step} 被杀：不停在中间")
        if node.sequence != target:
            node.cli("update --latest")
        wait_version(node, target)
        check(marker(node) == str(value), f"升级到 v0.0.{target} 后数据还在")
        current = target


def kill_update(world: World, node: Node, step: str, value: int) -> None:
    """写一行数据，更新到某一步时强行结束，再运行一次更新程序让它恢复。"""
    add_marker(node, value)
    interrupt(node, "note-cue-node update --latest", step)
    node.sh(KILL_UPDATER, is_checked=False)
    node.cli("run")
    check_settled(world, node, f"{step} 被杀")
    check(marker(node) == str(value), f"{step} 被杀：数据没丢")


def check_settled(world: World, node: Node, what: str) -> None:
    """版本、镜像与数据库结构彼此一致，网站能打开，没有残留现场。"""
    check(node.app_image() == f"{node.sequence:040x}", f"{what}：运行的镜像与登记的版本一致")
    check(node.revision() == world.state["revisions"][str(node.sequence)], f"{what}：数据库结构与版本一致")
    check(wait_for(node.is_healthy, "网站能打开", 60), f"{what}：网站能打开")
    check(not node.sh(LIST_JOURNAL), f"{what}：没有残留现场")


def cut_power(node: Node) -> None:
    """迁移途中断电，重新开机后等定时器自己恢复。"""
    interrupt(node, "note-cue-node update --latest", "migrate")
    docker("kill", node.container)
    docker("start", node.container)
    log("  断电后重新开机，等定时器自己恢复")
    wait_for(lambda: node.sh("systemctl is-active docker", is_checked=False) == "active", "Docker 启动", 120, 2)
    wait_for(
        lambda: (
            not node.sh(LIST_JOURNAL)
            and node.sh("systemctl is-active note-cue-node.service", is_checked=False) == "inactive"
            and node.is_healthy()
        ),
        "定时器触发后恢复",
        TIMER_SECONDS,
        5,
    )


def interrupt(node: Node, command: str, step: str) -> None:
    """在后台运行一个更新命令，等它走到某一步。"""
    node.sh(f"rm -f {STATE_DIR}/deploy-step")
    watch = (
        f"setsid {command} >/tmp/interrupted.log 2>&1 & "
        f'for i in $(seq 1 6000); do [ "$(cat {STATE_DIR}/deploy-step 2>/dev/null)" = {step} ] && exit 0; '
        "kill -0 $! 2>/dev/null || { cat /tmp/interrupted.log; exit 1; }; sleep 0.05; done; exit 1"
    )
    node.sh(watch)


def stage_kill_rollback1(world: World) -> None:
    """轻量数据库：回滚途中被杀。"""
    kill_rollback(world, world.node("n1"))


def kill_rollback(world: World, node: Node) -> None:
    """回滚恢复数据库时被杀，回到回滚之前；启动旧版本时被杀，补完或退回都算恢复。"""
    current, previous = node.sequence, node.state["previous"]["sequence"]
    before = marker(node)
    # 确认版本号要在终端里输入，用 script 提供一个
    command = f"script -qec 'note-cue-node rollback' /dev/null <<<v0.0.{previous}"
    for step, allowed in (("migrate", (current,)), ("start", (current, previous))):
        interrupt(node, command, step)
        node.sh(KILL_UPDATER, is_checked=False)
        node.cli("run")
        check_settled(world, node, f"回滚到 {step} 被杀")
        check(node.sequence in allowed, f"回滚到 {step} 被杀：现在是 v0.0.{node.sequence}")
        if node.sequence == current:
            check(marker(node) == before, f"回滚到 {step} 被杀：数据没丢")


def stage_tamper(world: World) -> None:
    """篡改清单、篡改发布包、重放旧清单都被拒，且部署目录没有变化。"""
    node = world.node("n1")
    sequence = release_next(world)
    version = f"v0.0.{sequence}".encode()
    folder = world.work / "srv/releases/download" / f"v0.0.{sequence}"
    for name, change in (
        ("manifest.json", lambda content: content.replace(version, version + b"0", 1)),
        ("bundle.tar.gz", lambda content: content[:-1] + bytes([content[-1] ^ 1])),
    ):
        original = (folder / name).read_bytes()
        (folder / name).write_bytes(change(original))
        try:
            reject(node, f"改过的 {name}")
        finally:
            (folder / name).write_bytes(original)
    world.write_edge("v0.0.1")
    # 签名是真的，只是旧：当作没有新版本，不算出错
    reject(node, "重放 v0.0.1 的清单", exit_code=0)
    world.write_edge(f"v0.0.{sequence}")


def reject(node: Node, what: str, exit_code: int = 1) -> None:
    """``update --latest`` 不安装，部署目录与正在运行的版本不变。"""
    fingerprint = (
        f"cd {DEPLOY_DIR} && find . -path ./data -prune -o -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum"
    )
    before = node.sh(fingerprint), node.app_image()
    output = node.sh("note-cue-node update --latest; echo exit=$?")
    check(output.endswith(f"exit={exit_code}"), f"{what}：没有安装（{output.splitlines()[-2][:80]}）")
    check((node.sh(fingerprint), node.app_image()) == before and node.is_healthy(), f"{what}：没有任何变化")


def stage_offline(world: World) -> None:
    """管理后台停机：网站照常，``update --latest`` 可用。"""
    node = world.node("n1")
    docker("stop", f"{PREFIX}hub")
    try:
        node.cli("run", is_checked=False)
        check(node.state["hub_status"] == "unavailable" and node.is_healthy(), "管理后台停机时网站照常")
        node.cli("update --latest")
        wait_version(node, max(map(int, world.state["published"])))
    finally:
        docker("start", f"{PREFIX}hub")
        world.wait_hub()


def stage_revoke(world: World) -> None:
    """吊销后收不到推荐、网站照常；重新登记后恢复。"""
    node, site = world.node("n1"), owner_site(world)
    path = f"/nodes/{world.state['n1_id']}"
    password = world.state["owner_password"]
    site.post(f"{path}/revoke", path, current_password=password, totp_code=site.code())
    node.cli("run", is_checked=False)
    check(node.state["hub_status"] == "rejected" and node.is_healthy(), "断开后不再被接受，网站照常")
    page = site.post(f"{path}/command", f"{path}/setup?step=2", status=200).text
    command, code = copy_text(page, "node-command"), copy_text(page, "node-code")
    check(" enroll " in command, "给出重新登记的命令")
    node.talk(command, [("安装码", code)])
    node.cli("run")
    check(node.state["hub_status"] == "ok", "重新登记后恢复")
    check(node.sh(f"{command} </dev/null; echo exit=$?").endswith("exit=1"), "没有安装码时登记失败")
    node.cli("run")
    check(node.state["hub_status"] == "ok", "登记失败不影响原来的登记")


def stage_stale(world: World) -> None:
    """装过更新版本的服务器拒绝旧的安装脚本。"""
    output = world.node("n1").sh(f"{world.state['n1_command']}; echo exit=$?")
    check(output.endswith("exit=1") and "装过更新的版本" in output, "旧的安装命令被拒")


def stage_measure(world: World) -> None:
    """记录内存、磁盘与 doctor 的结果。"""
    for name in ("n1", "n2"):
        if docker("ps", "--quiet", "--filter", f"name=^{PREFIX}{name}$"):
            node = world.node(name)
            log(node.sh("docker stats --no-stream --format '{{.Name}} {{.MemUsage}}'; docker system df; "
                        f"du -sh {DEPLOY_DIR}/data; free -m"))  # fmt: skip
            log("doctor：\n" + node.cli("doctor", is_checked=False))


def stage_install2(world: World) -> None:
    """另一个用户的 Ubuntu 22.04、重型数据库；停掉一号节省内存。"""
    docker("stop", "--time", "60", f"{PREFIX}n1")
    owner = owner_site(world)
    page = owner.post("/admin/invites", "/admin/invites", status=200).text
    password = secrets.token_urlsafe(18)
    site = world.hub_site()
    guest = f"guest{secrets.token_hex(3)}"
    fields = {"username": guest, "email": f"{guest}@example.com", "password": password, "password_confirm": password}
    site.post("/register", "/register", status=200, invite_code=INVITE_PATTERN.search(page)[1].strip(), **fields)
    user_id = world.hub_sql("SELECT id FROM app_user WHERE username = ?", guest)[0][0]
    owner.post(f"/admin/users/{user_id}/approve", f"/admin/users/{user_id}")
    site.post("/login", "/login", identifier=guest, password=password)
    path = f"/nodes/{world.state['n1_id']}"
    addresses = (path, f"/nodes/{secrets.token_urlsafe(12)}")
    texts = {site.page(address, status=404) for address in addresses}
    check(len({re.sub(r'value="[^"]+"', "", text) for text in texts}) == 1, "别人的服务器与不存在的一样是 404")
    site.page("/admin/releases", status=403)
    site.enable_totp()
    node = install(world, site, "n2", "二号", "2")
    check_boundaries(world, node)


def stage_rolling2(world: World) -> None:
    """二号自动更新：放量时才收到，灰度时收不到。"""
    node = world.node("n2")
    current = node.sequence
    check(node.revision(), f"二号从 v0.0.{current} 开始，数据库 {node.revision()}")
    set_policy(world, node, "auto")
    sequence = release_next(world)
    sync_release(world, sequence)
    wait_state(world, sequence, "canary")
    node.cli("run")
    check(node.sequence < sequence, "灰度阶段不推荐给别的用户")
    add_marker(node, 1)
    release_action(world, sequence, "approve")
    wait_state(world, sequence, "rolling")
    node.cli("run")
    wait_version(node, sequence)
    check_settled(world, node, "自动更新")
    check(marker(node) == "1", "数据还在")
    wait_state(world, sequence, "completed")


def stage_kill2(world: World) -> None:
    """重型数据库：每一步被杀后恢复，再回滚。"""
    node = world.node("n2")
    kill_everywhere(world, node)
    kill_rollback(world, node)
    previous, sequence = node.sequence, release_next(world)
    node.cli("update --latest")
    wait_version(node, sequence)
    roll_back(world, node, sequence, previous)


STAGES: dict[str, Callable[[World], None]] = {
    "services": stage_services,
    "images": stage_images,
    "hub": stage_hub,
    "install1": stage_install1,
    "manual": stage_manual,
    "broken": stage_broken,
    "canary": stage_canary,
    "rollback1": stage_rollback1,
    "kill1": stage_kill1,
    "kill-rollback1": stage_kill_rollback1,
    "tamper": stage_tamper,
    "offline": stage_offline,
    "revoke": stage_revoke,
    "stale": stage_stale,
    "measure1": stage_measure,
    "install2": stage_install2,
    "rolling2": stage_rolling2,
    "kill2": stage_kill2,
    "measure2": stage_measure,
}


def main(arguments: list[str]) -> None:
    """依次运行各阶段；不写阶段就全部运行。"""
    world = World(Path(arguments[0]).resolve())
    names = arguments[1:] or list(STAGES)
    unknown = [name for name in names if name not in STAGES]
    if unknown:
        fail(f"没有这些阶段：{'、'.join(unknown)}；可选：{'、'.join(STAGES)}")
    for name in names:
        started = time.monotonic()
        log(f"== {name}：{(STAGES[name].__doc__ or '').splitlines()[0]}")
        try:
            STAGES[name](world)
        except E2EError as error:
            fail(f"{name}：{error}")
        log(f"== {name} 通过，用时 {time.monotonic() - started:.0f} 秒")
    log(f"全部通过：{'、'.join(names)}（{HUB_URL}，{ZONE}）")


if __name__ == "__main__":
    main(sys.argv[1:])
