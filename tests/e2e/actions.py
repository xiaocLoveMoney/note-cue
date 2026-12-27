"""端到端演练里各个阶段共用的动作：操作管理后台、发布版本、安装与核对节点。"""

import json
import re
import secrets
import time

from support import DEPLOY_DIR, Node, Site, check, copy_text, log, wait_for
from world import BASE_REVISION, RELEASE_BASE_URL, World

DOCKER_MIRROR = "https://mirrors.aliyun.com/docker-ce/linux"
ADVANCE_SECONDS = 150
UPDATE_SECONDS = 420
SETUP_CODE_PATTERN = re.compile(r"开通码：(\S+)")
MARKER_TABLE = "e2e_marker"
LIST_JOURNAL = f"ls {DEPLOY_DIR}/.deploy-journal 2>/dev/null; true"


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


def expected_revision(world: World, sequence: int) -> str:
    """某个版本的数据库结构。"""
    return world.state.get("revisions", {}).get(str(sequence), BASE_REVISION)


def check_settled(world: World, node: Node, what: str) -> None:
    """版本、镜像与数据库结构彼此一致，网站能打开，没有残留现场。"""
    check(node.app_image() == f"{node.sequence:040x}", f"{what}：运行的镜像与登记的版本一致")
    check(node.revision() == expected_revision(world, node.sequence), f"{what}：数据库结构与版本一致")
    check(wait_for(node.is_healthy, "网站能打开", 60), f"{what}：网站能打开")
    check(not node.sh(LIST_JOURNAL), f"{what}：没有残留现场")
