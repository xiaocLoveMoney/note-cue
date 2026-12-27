"""接管旧部署的演练：真实的旧版本、真实的 Docker，核对撤回、断电与更新之后的现场。

旧部署按 ``origin/main`` 的 ``deploy/deploy.sh`` 安装，前面是校验回源头的 nginx，同机另有一个无关的 compose 项目。
断电用 ``docker kill`` 模拟：进程全部立即消失，但已经写进页缓存的内容不会丢，比真实断电宽松。
"""

import json
import secrets
import subprocess
import time

from actions import (
    check_settled,
    complete_release,
    expected_revision,
    owner_site,
    release,
    release_next,
    release_state,
    sync_release,
    wait_version,
)
from support import DEPLOY_DIR, STATE_DIR, E2EError, Node, Site, check, copy_text, docker, log, wait_for
from world import ADOPTED, ROOT, World

OLD_DIR = "/home/ubuntu/note-cue"
OLD_REF = "origin/main"
OLD_REVISION = "e6b1c4d8f203"
OLD_ENV_NAMES = ("DASHBOARD_PASSWORD", "SESSION_SECRET", "CALENDAR_TOKEN", "ONEBOT_TOKEN")
INSTALL_ATTEMPTS = 4
MESSAGE_COUNT = 40
USERNAME, EMAIL = "keeper", "keeper@example.com"
OUTPUT_LIMIT = 2000
EXIT_CHECK_FAILED, EXIT_RESTORED, EXIT_NOT_RESTORED = 3, 4, 5
OTHER_PROJECT = "neighbour"
NEW_SERVICES = ["app", "slot1-egress", "slot1-llbot"]
NGINX_FILE = "/etc/nginx/sites-enabled/note-cue"
EVENTS_LOG = "/root/events.log"
STOPPED_LOG = "/root/adopt.log"
UNIT_NAMES = "note-cue-node.timer note-cue-node.path note-cue-slot-watchdog.timer"

NGINX_SITE = """server {{
    listen 443 ssl;
    server_name {domain};
    ssl_certificate /etc/nginx/e2e.crt;
    ssl_certificate_key /etc/nginx/e2e.key;
    if ($http_x_origin_auth != "{secret}") {{ return 403; }}
    location / {{
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Origin-Auth "";
    }}
}}
server {{
    listen 80 default_server;
    return 403;
}}
"""

OTHER_COMPOSE = """name: {project}
services:
  web:
    image: {image}
    restart: unless-stopped
    volumes: ["kept:/data"]
volumes:
  kept: {{}}
"""

INSERT_CODE = f"""
import sqlite3
connection = sqlite3.connect("/app/data/note_cue.db", timeout=20)
rows = [
    (1, f"e2e-{{i}}", 10001, "", 1, "[]", f"message {{i}}", 0, 0, 0, "drop", 1, 0, 1, 1) for i in range({MESSAGE_COUNT})
]
connection.executemany(
    "INSERT INTO raw_message (group_id, message_id, sender_id, sender_name, sent_at, segments, plain_text, is_at_me,"
    " is_at_all, is_announcement, prefilter_result, is_processed, llm_request_failures, gmt_create, gmt_modified)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
connection.commit()
"""

FILES_CODE = f"""
import hashlib, json, os, stat
found = {{}}
for folder, names, files in os.walk("{OLD_DIR}"):
    if folder == "{OLD_DIR}/data":
        names.clear()
        files.clear()
    for path in [folder, *(os.path.join(folder, name) for name in files)]:
        info = os.lstat(path)
        is_file = stat.S_ISREG(info.st_mode)
        content = hashlib.sha256(open(path, "rb").read()).hexdigest() if is_file else ""
        found[path] = [oct(info.st_mode), info.st_uid, info.st_gid, content]
print(json.dumps(found, sort_keys=True))
"""
"""旧目录里除 ``data/`` 内容之外每个文件的权限、属主与内容哈希。"""

CONTAINERS_CODE = """
import hashlib, json, subprocess
ids = subprocess.run(
    ["docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=note-cue"], capture_output=True, text=True
).stdout.split()
found = {}
for item in json.loads(subprocess.run(["docker", "inspect", *ids], capture_output=True).stdout):
    config, host = item["Config"], item["HostConfig"]
    parts = [item["Image"], sorted(config["Env"]), config["Cmd"], config["Entrypoint"], sorted(host["Binds"] or [])]
    parts += [host["PortBindings"], host["RestartPolicy"]]
    name = config["Labels"]["com.docker.compose.service"]
    found[name] = hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()
print(json.dumps(found, sort_keys=True))
"""
"""每个容器启动参数的哈希；里面有口令，不打印原文。"""

OUTSIDE_CODE = f"""
import json, os
allowed = ("{OLD_DIR}", "{DEPLOY_DIR}", "{STATE_DIR}", "/etc/note-cue-node", "/usr/local/sbin/note-cue-node",
           "/etc/systemd/system/note-cue-node.", "/etc/systemd/system/note-cue-slot-watchdog.")
others = ("/proc", "/sys", "/dev", "/run", "/var/log", "/var/lib/docker", "/var/lib/containerd", "/var/lib/nginx",
          "/var/lib/systemd", "/root/events.log", "/note-cue-install.sh")
found = {{}}
for folder, names, files in os.walk("/"):
    names[:] = [name for name in names if not os.path.join(folder, name).startswith(allowed + others)]
    for path in (os.path.join(folder, name) for name in files):
        is_enabled_unit = ".wants/note-cue-" in path and path.startswith("/etc/systemd/system/")
        if not path.startswith(allowed + others) and not is_enabled_unit:
            info = os.lstat(path)
            found[path] = [info.st_ctime_ns, info.st_size]
print(json.dumps(found))
"""
"""接管可以写的位置（契约 N8）之外的每个文件；``others`` 是系统与 Docker 自己一直在写的，
以及安装命令用 ``curl`` 下载到当前目录的脚本。打开定时器时 systemd 自己建的 ``*.wants`` 链接也不算。"""

HOLD_CODE = f"""
import json, pathlib, subprocess, sys, time
stage, step = sys.argv[1], sys.argv[2]
deadline = time.monotonic() + 600
while time.monotonic() < deadline:
    try:
        now = json.loads(pathlib.Path("{STATE_DIR}/adopt.json").read_text())["stage"]
        current = pathlib.Path("{STATE_DIR}/deploy-step").read_text().strip() if step else ""
    except (FileNotFoundError, ValueError):
        now = current = ""
    if now == stage and current == step:
        subprocess.run(["pkill", "-STOP", "-f", "note-cue-node adopt|deploy/deploy.sh"])
        sys.exit(0)
    time.sleep(0.001)
sys.exit(1)
"""
"""等接管走到某一步，立刻让它停住，好在那个位置断电。"""


# ---------- 旧部署 ----------


def _python(node: Node, code: str, arguments: str = "") -> str:
    return node.sh(f"python3 -I - {arguments}", stdin=code)


def _old_app(node: Node, code: str) -> str:
    return node.sh("docker exec -i note-cue-app-1 python -", stdin=code)


def _database_facts(node: Node) -> str:
    """正在运行的网站的迁移版本与消息条数。"""
    code = (
        "import sqlite3; c = sqlite3.connect('/app/data/note_cue.db'); "
        "print(*c.execute('SELECT version_num FROM alembic_version').fetchone(), "
        "*c.execute('SELECT count(*) FROM raw_message WHERE message_id LIKE \"e2e-%\"').fetchone())"
    )
    return _old_app(node, code)


def _site(world: World, node: Node) -> Site:
    return Site(f"https://{node.domain}", {node.domain: node.port}, world.authority)


def _others(node: Node) -> str:
    """无关项目的容器、启动时间、网络与卷，以及 nginx 的配置。"""
    label = f"label=com.docker.compose.project={OTHER_PROJECT}"
    return node.sh(
        f"docker ps -aq --no-trunc --filter {label} | xargs docker inspect -f '{{{{.Id}}}} {{{{.State.StartedAt}}}}'; "
        f"docker network ls -q --no-trunc --filter {label}; docker volume ls -q --filter {label}; "
        "find /etc/nginx -type f | sort | xargs sha256sum | sha256sum; systemctl show -P MainPID nginx docker"
    )


def _outside_files(node: Node) -> dict[str, list[int]]:
    files: dict[str, list[int]] = json.loads(_python(node, OUTSIDE_CODE))
    return files


def _check_outside(node: Node, before: dict[str, list[int]], what: str) -> None:
    """单元测试的审计钩子看不到子进程与 SQLite 的写入，在这里比对整个文件系统。"""
    now = _outside_files(node)
    changed = sorted(path for path in before.keys() | now.keys() if before.get(path) != now.get(path))
    check(len(before) > 0 and not changed, f"{what}：没有改动允许范围之外的文件 {changed[:5] or ''}")


def _wait_old_site(node: Node) -> None:
    check(wait_for(node.is_healthy, "旧网站能打开", 120), "旧网站能打开")


def _snapshot(node: Node) -> dict[str, str]:
    return {"files": _python(node, FILES_CODE), "containers": _python(node, CONTAINERS_CODE)}


def _check_old_site(world: World, node: Node, what: str) -> None:
    """旧部署和接管之前一模一样，并且在运行。"""
    _wait_old_site(node)
    before, now = world.state["old_snapshot"], _snapshot(node)
    old, new = json.loads(before["files"]), json.loads(now["files"])
    changed = [path for path in old.keys() | new.keys() if old.get(path) != new.get(path)]
    check(not changed, f"{what}：旧目录的内容、权限与属主没变 {changed[:5] or ''}")
    check(now["containers"] == before["containers"], f"{what}：旧容器的启动参数没变")
    check(_database_facts(node) == f"{OLD_REVISION} {MESSAGE_COUNT}", f"{what}：旧数据库的结构与数据都在")
    check(not node.sh(f"ls -d {DEPLOY_DIR} 2>/dev/null; true"), f"{what}：没有留下 {DEPLOY_DIR}")


def stage_old_site(world: World) -> None:
    """Ubuntu 26.04 上按 origin/main 的 deploy.sh 装好旧版本，造数据，另起一个无关的项目。"""
    world.start_cdn()
    node = world.create_node(ADOPTED)
    wait_for(lambda: node.sh("systemctl is-active docker", is_checked=False) == "active", "Docker 启动", 120, 2)
    log("  " + node.sh("docker version -f '{{.Server.Version}}'; docker compose version --short").replace("\n", " / "))
    _start_nginx(world, node)
    _start_neighbour(world, node)
    _install_old_site(node)
    _wait_old_site(node)
    _old_app(node, INSERT_CODE)
    check(_database_facts(node) == f"{OLD_REVISION} {MESSAGE_COUNT}", "旧数据库是单用户版，造好了数据")
    check(node.sh("curl -sk -o /dev/null -w '%{http_code}' https://127.0.0.1/") == "403", "不带回源头时返回 403")
    world.save(old_snapshot=_snapshot(node), others=_others(node))


def _start_nginx(world: World, node: Node) -> None:
    for extension in ("crt", "key"):
        docker("cp", str(world.work / "tls" / f"{ADOPTED}.{extension}"), f"{node.container}:/etc/nginx/e2e.{extension}")
    site = NGINX_SITE.format(domain=node.domain, secret=world.state["origin_secret"])
    node.sh("rm -f /etc/nginx/sites-enabled/default; cat >/etc/nginx/sites-enabled/note-cue", stdin=site)
    node.sh("nginx -t -q && systemctl enable --now nginx && systemctl restart nginx")


def _start_neighbour(world: World, node: Node) -> None:
    image = f"registry.{node.domain.partition('.')[2]}/e2e/caddy@{world.state['digests']['caddy']}"
    node.sh("mkdir -p /srv/neighbour; cat >/srv/neighbour/compose.yaml",
            stdin=OTHER_COMPOSE.format(project=OTHER_PROJECT, image=image))  # fmt: skip
    node.sh("cd /srv/neighbour && docker compose up -d --quiet-pull")


def _install_old_site(node: Node) -> None:
    commit = _local_output(["git", "rev-parse", OLD_REF])
    archive = subprocess.run(["git", "archive", commit], cwd=ROOT, capture_output=True, check=True).stdout  # noqa: S603, S607
    release_dir = f"{OLD_DIR}/releases/{commit}"
    node.sh(f"usermod -aG docker ubuntu && install -d -o ubuntu -g ubuntu {OLD_DIR} {OLD_DIR}/releases {release_dir}")
    subprocess.run(  # noqa: S603
        ["docker", "exec", "-i", "-u", "ubuntu", node.container, "tar", "x", "-C", release_dir],  # noqa: S607
        input=archive, check=True,
    )  # fmt: skip
    values = {name: secrets.token_urlsafe(24) for name in OLD_ENV_NAMES}
    text = "".join(f"{name}={value}\n" for name, value in values.items()) + "TIMEZONE=Asia/Shanghai\n"
    node.sh(f"umask 077; cat >{OLD_DIR}/.env; cp {OLD_DIR}/.env {OLD_DIR}/.env.save; "
            f"chown ubuntu:ubuntu {OLD_DIR}/.env {OLD_DIR}/.env.save", stdin=text)  # fmt: skip
    command = f"su - ubuntu -c 'bash {release_dir}/deploy/deploy.sh {commit}'"
    for attempt in range(1, INSTALL_ATTEMPTS + 1):
        try:
            node.sh(command)
        except E2EError as error:
            # 访问 Docker Hub 与软件源偶尔超时；部署脚本可以重复运行
            if attempt == INSTALL_ATTEMPTS:
                raise
            log(f"  安装旧版本失败，重试：{str(error)[-300:]}")
        else:
            return


def _local_output(command: list[str]) -> str:
    """在仓库目录里运行一条本机命令，返回标准输出。"""
    return subprocess.run(  # noqa: S603
        command, cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


# ---------- 接管 ----------


def _adopt_command(world: World, options: str) -> tuple[str, str]:
    """网页给出的接管命令加上选项，以及新的安装码。"""
    site = owner_site(world)
    if "adopt_id" not in world.state:
        location = site.post("/nodes", "/nodes/new", name="旧服务器").headers["location"]
        world.save(adopt_id=location.split("/")[2])
    path = f"/nodes/{world.state['adopt_id']}"
    page = site.post(f"{path}/command", f"{path}/setup?step=2", status=200).text
    command, code = copy_text(page, "node-adopt"), copy_text(page, "node-code")
    check(command.endswith(" --adopt ~/note-cue") and code not in command, "网页给出接管命令，安装码不在命令里")
    return f"{command.replace('~/note-cue', OLD_DIR)} {options}", code


def _options(node: Node) -> str:
    return f"--domain {node.domain} --owner-username {USERNAME} --owner-email {EMAIL}"


def _direct_command(world: World, node: Node) -> str:
    sequence = world.state["adopt_sequence"]
    return f"note-cue-node adopt --from {OLD_DIR} {_options(node)} --version v0.0.{sequence} --sequence {sequence}"


def _exit_code(node: Node, command: str, *, stdin: str = "") -> tuple[int, str]:
    output, _, code = node.sh(f"{command}; echo exit=$?", stdin=stdin).rpartition("exit=")
    return int(code), output


def _tail(output: str, failure: int) -> str:
    """失败时附上输出的末尾；``failure`` 为 0 表示符合预期。"""
    return f"\n{output[-OUTPUT_LIMIT:]}" if failure else ""


def stage_check(world: World) -> None:
    """只检查：全部通过，什么都没变；外部入口被绕过时没过。"""
    newest = max(map(int, world.state.get("published", ["1"])))
    if release_state(world, newest) != "completed":
        newest = release_next(world)
        sync_release(world, newest)
        complete_release(world, newest)
    world.save(adopt_sequence=newest)
    node = world.node(ADOPTED)
    command, _ = _adopt_command(world, f"--domain {node.domain} --check")
    code, output = _exit_code(node, command)
    check(code == 0 and output.count("：通过") == 17, f"17 项全部通过（退出码 {code}）{_tail(output, code)}")
    # 去掉回源头校验，应当不让接管
    disable = f"cp {NGINX_FILE} /root/note-cue.bak && sed -i 's/^    if/    #if/' {NGINX_FILE}"
    node.sh(f"{disable} && nginx -s reload && sleep 1")
    code, output = _exit_code(node, command)
    node.sh(f"cat /root/note-cue.bak >{NGINX_FILE} && nginx -s reload && sleep 1")
    check(code == EXIT_CHECK_FAILED and "源站校验：没过" in output, "nginx 不校验回源头时返回 3")
    _check_untouched(world, node, "检查之后")


def _check_untouched(world: World, node: Node, what: str) -> None:
    _check_old_site(world, node, what)
    check(_others(node) == world.state["others"], f"{what}：无关的项目与 nginx 没变")
    check(
        not node.sh(f"systemctl is-enabled {UNIT_NAMES} 2>/dev/null | grep -x enabled; true"), f"{what}：没有启用定时器"
    )


def stage_rehearse(world: World) -> None:
    """用数据副本演练，生产的容器不受影响。"""
    node = world.node(ADOPTED)
    production = node.sh("docker ps -q --no-trunc --filter label=com.docker.compose.project=note-cue | sort")
    command, _ = _adopt_command(world, f"{_options(node)} --rehearse")
    outside = _outside_files(node)
    code, output = _exit_code(node, command)
    check(code == 0, f"演练通过（退出码 {code}）{_tail(output, code)}")
    report = json.loads(node.sh(f"cat {STATE_DIR}/adopt-rehearsal.json"))
    log(f"  {json.dumps(report, ensure_ascii=False)}")
    check(report["is_passed"] and report["rows_after"]["raw_message"] == MESSAGE_COUNT, "报告：通过，行数没少")
    check(0 < report["memory_peak_mb"] < 512, "记下了内存峰值")
    now = node.sh("docker ps -q --no-trunc --filter label=com.docker.compose.project=note-cue | sort")
    check(now == production, "生产的容器没变")
    left = node.sh("docker ps -aq --filter label=com.docker.compose.project=note-cue-rehearsal; "
                   f"docker network ls -q --filter label=com.docker.compose.project=note-cue-rehearsal; "
                   f"ls -d {STATE_DIR}/adopt-rehearsal 2>/dev/null; true")  # fmt: skip
    check(not left, "演练的容器、网络与副本都删掉了")
    _check_untouched(world, node, "演练之后")
    _check_outside(node, outside, "演练之后")


def stage_run(world: World) -> None:
    """正式接管：安装码经标准输入送入。"""
    node = world.node(ADOPTED)
    command, code = _adopt_command(world, _options(node))
    filters = "--filter type=container --filter event=start --filter event=destroy"
    service = '{{index .Actor.Attributes "com.docker.compose.service"}}'
    node.sh(f"setsid docker events {filters} --format '{{{{.Action}}}} {service}' >{EVENTS_LOG} 2>&1 &")
    outside = _outside_files(node)
    started = time.monotonic()
    status, output = _exit_code(node, command, stdin=f"{code}\n")
    (world.work / "adopt.log").write_text(output)
    node.sh("pkill -f 'docker events'", is_checked=False)
    check(
        status == 0,
        f"接管成功，用时 {time.monotonic() - started:.0f} 秒（退出码 {status}）{_tail(output, status)}",
    )
    events = node.sh(f"cat {EVENTS_LOG}").splitlines()
    check(events.index("destroy llbot") < events.index("start slot1-llbot"), "旧 LLBot 删掉之后才启动新槽位")
    _check_outside(node, outside, "接管之后")
    _check_adopted(world, node)
    _check_secrets(node, output, code)


def _check_adopted(world: World, node: Node) -> None:
    services = node.sh("docker ps --filter label=com.docker.compose.project=note-cue "
                       "--format '{{.Label \"com.docker.compose.service\"}}' | sort").split()  # fmt: skip
    check(services == NEW_SERVICES, "只有网站与一个槽位在运行")
    bindings = node.sh(
        "docker ps --filter label=com.docker.compose.project=note-cue --format '{{.Ports}}' | grep -- '->'"
    )
    check(bindings == "127.0.0.1:8000->8000/tcp", "只发布 127.0.0.1:8000")
    check_settled(world, node, "接管之后")
    check(_database_facts(node) == f"{expected_revision(world, node.sequence)} {MESSAGE_COUNT}", "原来的数据都在")
    check(not node.sh(f"ls -d {OLD_DIR} 2>/dev/null; true"), "旧目录已经移走")
    owners = node.sh(
        f"find {DEPLOY_DIR} -path {DEPLOY_DIR}/data -prune -o ! -user root -print; stat -c %a {DEPLOY_DIR}/.env"
    )
    check(owners == "600", "除 data 外都归 root，.env 只有 root 能读")
    check(node.sh(f"systemctl is-active {UNIT_NAMES}").split() == ["active"] * 3, "三个定时与路径单元在运行")
    others = _others(node)
    check(others == world.state["others"], "无关的项目与 nginx 没变")
    _log_in(world, node)


def _log_in(world: World, node: Node) -> None:
    """用新的用户名与原来的看板口令登录；来源地址是访问者的，不是网关。"""
    password = node.sh(f"sed -n 's/^DASHBOARD_PASSWORD=//p' {DEPLOY_DIR}/.env")
    site = _site(world, node)
    site.post("/login", "/login", identifier=USERNAME, password=password)
    check(site.client.get("/account", follow_redirects=True).status_code == 200, "新用户名加原来的看板口令能登录")
    address = node.query("SELECT client_ip FROM audit_log WHERE client_ip <> '' ORDER BY id DESC LIMIT 1")
    check(address and not address.startswith("172.29.254."), "审计日志里的来源不是 Docker 网关")


def _check_secrets(node: Node, output: str, code: str) -> None:
    values = node.sh(f"grep -hE '^({'|'.join(OLD_ENV_NAMES)}|OWNER_EMAIL)=' {DEPLOY_DIR}/.env | cut -d= -f2-").split()
    logs = output + node.sh("cat /var/log/note-cue-node/*; journalctl --no-pager -u 'note-cue*'")
    check(len(values) == len(OLD_ENV_NAMES) + 1 and not any(value in logs for value in [*values, code]),
          "输出与日志里没有口令、邮箱与安装码")  # fmt: skip


def stage_undo(world: World) -> None:
    """撤回：回到旧部署；域名不对时不动。"""
    node = world.node(ADOPTED)
    code, _ = _exit_code(node, "note-cue-node adopt --undo --confirm other.example.com")
    check(code == 1 and node.is_healthy(), "域名不对时不撤回")
    node.sh(f"mkdir -p {OLD_DIR}/data")
    code, _ = _exit_code(node, f"note-cue-node adopt --undo --confirm {node.domain}")
    check(code == EXIT_NOT_RESTORED and node.is_healthy(), f"旧目录又有了部署时拒绝，网站照常运行（退出码 {code}）")
    node.sh(f"rmdir {OLD_DIR}/data {OLD_DIR}")
    outside = _outside_files(node)
    _undo(world, node)
    _check_outside(node, outside, "撤回之后")


def _undo(world: World, node: Node) -> None:
    code, output = _exit_code(node, f"note-cue-node adopt --undo --confirm {node.domain}")
    check(code == 0, f"撤回成功（退出码 {code}）{_tail(output, code)}")
    _check_untouched(world, node, "撤回之后")
    sequence = world.state["adopt_sequence"]
    check(node.state["highest_sequence"] == sequence - 1, "还能再接管同一个版本")


def stage_power(world: World) -> None:
    """备份、移动目录、升级数据库这三步断电，重新开机后再运行一次就回到旧部署。"""
    node = world.node(ADOPTED)
    for stage, step in (("backing_up", ""), ("moving", ""), ("installing", "migrate")):
        _cut_power(node, _direct_command(world, node), stage, step)
        log("  " + node.cli("adopt --status").replace("\n", "；"))
        code, output = _exit_code(node, _direct_command(world, node))
        check(
            code == EXIT_RESTORED,
            f"{stage} 断电：再运行一次，自动撤回（退出码 {code}）{_tail(output, code - EXIT_RESTORED)}",
        )
        _check_old_site(world, node, f"{stage} 断电")
        # 断电让所有容器都重启过，启动时间会变
        check(_steady(_others(node)) == _steady(world.state["others"]), f"{stage} 断电：无关的项目与 nginx 没变")
    world.save(others=_others(node))


def _steady(others: str) -> list[str]:
    """去掉启动时间与进程号，只留身份与内容。"""
    lines = others.splitlines()
    return [lines[0].split()[0], *(line for line in lines[1:] if line and not line.isdigit())]


def _cut_power(node: Node, command: str, stage: str, step: str) -> None:
    node.sh(f"rm -f {STATE_DIR}/deploy-step; setsid {command} >{STOPPED_LOG} 2>&1 </dev/null &")
    _python(node, HOLD_CODE, f"{stage} '{step}'")
    docker("kill", node.container)
    docker("start", node.container)
    for unit in ("docker", "nginx"):
        probe = f"systemctl is-active {unit}"
        wait_for(lambda probe=probe: node.sh(probe, is_checked=False) == "active", f"{unit} 启动", 120, 1)


def stage_update(world: World) -> None:
    """再接管一次；更新失败时自动回到上一个节点版本，更新成功后仍能撤回到旧部署。"""
    node = world.node(ADOPTED)
    code, output = _exit_code(node, _direct_command(world, node))
    check(code == 0, f"撤回之后能再接管（退出码 {code}）{_tail(output, code)}")
    _check_adopted(world, node)
    current = node.sequence
    broken = current + 1
    release(world, broken, current, is_broken=True)
    code, _ = _exit_code(node, "note-cue-node update --latest")
    last = node.status["last_update"]
    check(code == 1 and (last["sequence"], last["result"]) == (broken, "rolled_back"), "启动不了的版本自动恢复")
    check_settled(world, node, "更新失败之后")
    check(node.sequence == current, "回到更新之前的节点版本")
    release(world, broken + 1, current)
    node.cli("update --latest")
    wait_version(node, broken + 1)
    check_settled(world, node, "更新之后")
    check(_others(node) == world.state["others"], "更新之后：无关的项目与 nginx 没变")
    log("doctor：\n" + node.cli("doctor", is_checked=False))
    _undo(world, node)


ADOPT_STAGES = {
    "adopt-old": stage_old_site,
    "adopt-check": stage_check,
    "adopt-rehearse": stage_rehearse,
    "adopt-run": stage_run,
    "adopt-undo": stage_undo,
    "adopt-power": stage_power,
    "adopt-update": stage_update,
}
"""依次运行；命令行写 ``adopt`` 表示全部。"""
