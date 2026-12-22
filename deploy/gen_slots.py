#!/usr/bin/env python3
"""生成 LLBot 槽位的 compose 覆盖文件与槽位清单，并预建各槽位的数据目录。

在部署目录（compose.yaml 所在目录）执行，所有相对路径都以当前目录为准::

    python3 deploy/gen_slots.py --count 10
    docker compose -f compose.yaml -f deploy/compose.slots.yaml --profile llbot up -d

自带服务器节点（``NODE_MODE=true``）上加 ``--node``：数量默认且最多为 3，与 note-cue 启动时的检查一致。

一个槽位是一个 LLBot 容器 ``slotN-llbot`` 加一个出口边车 ``slotN-egress``，设计见
``docs/design/multi-user/CONTRACT-P2.md``「槽位是什么」与 ``proxy-slot.md``。

- 输出是确定的：参数相同，重复运行的结果逐字节相同。
- 不读写任何密钥，也不写 ``egress.conf``：新槽位启动后处于断网状态，由 note-cue 分配时写入出站模式。
- 不自己提权：当前用户不是 uid 1000 时，只打印需要执行的 ``chown`` 命令。

只用标准库，宿主机 Python 3.10 及以上可以直接运行。
"""

import argparse
import json
import os
import secrets
import stat
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST_VERSION = 1
MIN_SLOT_ID = 1
"""0 号是 owner 原有的 llbot 服务，由 note-cue 用环境变量合成，不进清单。"""
MAX_SLOT_ID = 999
DEFAULT_SLOT_COUNT = 10
NODE_SLOT_LIMIT = 3
"""节点模式下整台服务器的槽位总数上限，与 ``slot_consts.NODE_SLOT_LIMIT`` 相同。"""
DEFAULT_OUTPUT = "deploy/compose.slots.yaml"
DEFAULT_MANIFEST = "data/llbot-slots/slots.json"
SLOT_DATA_ROOT = "data/llbot-slots"
EGRESS_DATA_ROOT = "data/proxy-slots"

SLOT_UID = 1000
"""槽位里的 LLBot 与 note-cue 应用容器共用的 uid / gid：回收时 note-cue 才删得掉 LLBot 写的文件。"""
PRIVATE_DIR_MODE = 0o700
GENERATED_FILE_MODE = 0o644
"""两个输出都不含密钥；用 sudo 生成时，uid 1000 的 note-cue 也要能读清单。"""
MAX_GENERATED_BYTES = 8 * 1024 * 1024
"""读已有输出的上限，放得下最多槽位时的 compose 文件。"""
TEMPORARY_NAME_BYTES = 8
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY

WEBUI_PORT = 3080
ONEBOT_WS_PORT = 3001

EXIT_OK = 0
EXIT_FAILED = 1

GENERATED_MARKER = "# 由 deploy/gen_slots.py 生成，不要手工修改"

COMPOSE_HEADER = f"""\
{GENERATED_MARKER}：要增减槽位就重新运行脚本。
# 生成参数：{{arguments}}
#
# 与仓库根目录的 compose.yaml 叠加使用（相对路径都以 compose.yaml 所在目录为准）：
#   docker compose -f compose.yaml -f deploy/compose.slots.yaml --profile llbot up -d
#
# - 槽位不发布任何端口：note-cue 经 compose 网络访问 slotN-llbot 的 {WEBUI_PORT}（WebUI）与 {ONEBOT_WS_PORT}（OneBot）。
# - 这里不设 OneBot token：由 note-cue 在分配槽位时生成，经 LLBot 的插件配置接口写入。
# - 部署说明见 docs/deploy.md「槽位」一节。
"""

EGRESS_TEMPLATE = """\

x-slot-egress: &slot-egress
  image: ${PROXY_SLOT_IMAGE:-note-cue-proxy-slot:local}
  build:
    context: ./deploy/proxy-slot
    args:
      # 国内服务器传 Debian 镜像源（http），例如 http://mirrors.cloud.tencent.com
      APT_MIRROR: ${APT_MIRROR:-}
  profiles: ["llbot"]
  init: true
  restart: unless-stopped
  # 只留用得到的权限：NET_ADMIN 改网络规则；DAC_OVERRIDE 读写属主为 uid 1000 的配置目录；
  # SETUID、SETGID、KILL 用来以专用账号启动、停止中继
  security_opt:
    - no-new-privileges:true
  cap_drop:
    - ALL
  cap_add:
    - NET_ADMIN
    - DAC_OVERRIDE
    - SETUID
    - SETGID
    - KILL
  # 只表示「防火墙已就位」，不表示代理可用；LLBot 等它健康后才启动，保证第一个包发出前出站已收紧
  healthcheck:
    test: ["CMD", "/usr/local/bin/proxy-slot-health.sh"]
    interval: 30s
    timeout: 5s
    retries: 3
    start_period: 30s
    start_interval: 1s
"""

LLBOT_TEMPLATE = f"""\

x-slot-llbot: &slot-llbot
  image: ${{LLBOT_SLOT_IMAGE:-note-cue/llbot-slot:9.0.13-p1}}
  build:
    context: ./deploy/llbot-slot
    args:
      # 留空表示环境里有同名变量才传，没有就用 Dockerfile 里固定摘要的默认值
      LLBOT_IMAGE:
  profiles: ["llbot"]
  # 与 note-cue 应用容器同一个 uid，回收槽位时 note-cue 才删得掉这里写的文件
  user: "{SLOT_UID}:{SLOT_UID}"
  init: true
  stop_grace_period: 30s
  restart: unless-stopped
  security_opt:
    - no-new-privileges:true
  # 防止用 AF_PACKET 原始套接字绕过边车的 iptables
  cap_drop:
    - NET_RAW
  environment:
    WEBUI_PORT: "{WEBUI_PORT}"
    NTQQ_MODE: direct
    ONEBOT_WS_HOST: 0.0.0.0
    ONEBOT_WS_PORT: "{ONEBOT_WS_PORT}"
  healthcheck:
    test:
      - CMD-SHELL
      - node -e "fetch('http://127.0.0.1:'+(process.env.WEBUI_PORT||{WEBUI_PORT})).then(()=>process.exit(0),()=>process.exit(1))"
    interval: 30s
    timeout: 10s
    retries: 3
    start_period: 40s
"""

SLOT_WITH_EGRESS_TEMPLATE = """\

  # ---------- 槽位 {id} ----------
  {egress_service}:
    <<: *slot-egress
    volumes:
      - ./{egress_dir}:/proxy-slot
    networks:
      default:
        # LLBot 与边车共用网络命名空间，别的容器用这个名字访问它
        aliases:
          - {service}

  {service}:
    <<: *slot-llbot
    network_mode: service:{egress_service}
    depends_on:
      {egress_service}:
        condition: service_healthy
        # 只在经 compose 重启边车时连带重启；Docker 自动拉起边车的情况由 deploy/slot_watchdog.py 处理
        restart: true
    volumes:
      - ./{data_dir}:/app/llbot/data:rw
"""

SLOT_WITHOUT_EGRESS_TEMPLATE = """\

  # ---------- 槽位 {id}（不带边车，仅供测试：出站直连，不受出口代理约束） ----------
  {service}:
    <<: *slot-llbot
    volumes:
      - ./{data_dir}:/app/llbot/data:rw
"""


class SlotGenerationError(Exception):
    """无法安全生成：输出位置被别的文件占用、已有清单读不懂等；``str(e)`` 可以直接给部署者看。"""


@dataclass(frozen=True)
class SlotPlan:
    """要生成的一个槽位：编号与是否带边车，其余名称和路径都由编号推出。"""

    id: int
    has_egress: bool = True

    @property
    def service(self) -> str:
        """LLBot 的 compose 服务名，也是 note-cue 访问它的主机名。"""
        return llbot_service_name(self.id)

    @property
    def data_dir(self) -> str:
        """LLBot 数据目录，相对部署目录（在 note-cue 容器里相对 ``/app``，两者写法相同）。"""
        return f"{SLOT_DATA_ROOT}/{self.id}"

    @property
    def egress_dir(self) -> str | None:
        """边车配置目录；不带边车时为 ``None``。"""
        return f"{EGRESS_DATA_ROOT}/{self.id}" if self.has_egress else None


def llbot_service_name(slot_id: int) -> str:
    """槽位里 LLBot 的 compose 服务名。"""
    return f"slot{slot_id}-llbot"


def egress_service_name(slot_id: int) -> str:
    """槽位里出口边车的 compose 服务名。"""
    return f"slot{slot_id}-egress"


def plan_slots(
    count: int, start: int = MIN_SLOT_ID, *, has_egress: bool = True, is_node: bool = False
) -> list[SlotPlan]:
    """从 ``start`` 起连续规划 ``count`` 个槽位。

    Raises:
        SlotGenerationError: 数量小于 1，节点模式下大于 ``NODE_SLOT_LIMIT``，
            或编号超出 ``MIN_SLOT_ID``–``MAX_SLOT_ID``。
    """
    if count < 1:
        raise SlotGenerationError("--count 至少为 1")
    if is_node and count > NODE_SLOT_LIMIT:
        raise SlotGenerationError(f"节点模式（--node）下每台服务器最多 {NODE_SLOT_LIMIT} 个槽位，本次为 {count}")
    last = start + count - 1
    if start < MIN_SLOT_ID or last > MAX_SLOT_ID:
        raise SlotGenerationError(f"槽位编号必须在 {MIN_SLOT_ID}–{MAX_SLOT_ID} 之间，本次为 {start}–{last}")
    return [SlotPlan(slot_id, has_egress) for slot_id in range(start, last + 1)]


def render_compose(plans: Sequence[SlotPlan], *, is_node: bool = False) -> str:
    """渲染 compose 覆盖文件全文。``plans`` 来自 :func:`plan_slots`：非空、编号连续、是否带边车一致。

    ``is_node`` 只影响文件头记下的生成参数。
    """
    has_egress = plans[0].has_egress
    arguments = f"--count {len(plans)} --start {plans[0].id}"
    if not has_egress:
        arguments += " --no-egress"
    if is_node:
        arguments += " --node"
    template = SLOT_WITH_EGRESS_TEMPLATE if has_egress else SLOT_WITHOUT_EGRESS_TEMPLATE
    parts = [COMPOSE_HEADER.format(arguments=arguments)]
    if has_egress:
        parts.append(EGRESS_TEMPLATE)
    parts.append(LLBOT_TEMPLATE)
    parts.append("\nservices:")
    parts.extend(
        template.format(
            id=plan.id,
            service=plan.service,
            egress_service=egress_service_name(plan.id),
            data_dir=plan.data_dir,
            egress_dir=plan.egress_dir,
        )
        for plan in plans
    )
    return "".join(parts)


def build_manifest(plans: Sequence[SlotPlan]) -> dict[str, Any]:
    """组出 note-cue 启动时读的槽位清单（格式见 CONTRACT-P2「槽位清单」）。"""
    return {
        "version": MANIFEST_VERSION,
        "slots": [
            {
                "id": plan.id,
                "service": plan.service,
                "webui_url": f"http://{plan.service}:{WEBUI_PORT}",
                "onebot_ws_url": f"ws://{plan.service}:{ONEBOT_WS_PORT}",
                "data_dir": plan.data_dir,
                "egress_dir": plan.egress_dir,
            }
            for plan in plans
        ],
    }


def render_manifest(plans: Sequence[SlotPlan]) -> str:
    """槽位清单的 JSON 文本。"""
    return json.dumps(build_manifest(plans), ensure_ascii=False, indent=2) + "\n"


def open_directory(path: Path, *, is_created: bool = False) -> int:
    """逐级打开目录，返回描述符，由调用方关闭。

    ``data/`` 归容器的用户所有，而本脚本常以 root 运行：路径中间被换成符号链接时，按路径读写会落到部署目录以外。
    所以从第二级起都不跟随链接；第一级允许是链接，方便把 ``data`` 放到别的硬盘。绝对路径由操作者指定，直接打开。

    Args:
        path: 目录；相对路径以当前目录为准。
        is_created: 不存在时是否创建。

    Raises:
        OSError: 不存在、没有权限，或其中一级是链接或普通文件。
    """
    if path.is_absolute():
        if is_created:
            path.mkdir(parents=True, exist_ok=True)
        return os.open(path, DIRECTORY_FLAGS)
    descriptor = os.open(".", DIRECTORY_FLAGS)
    for level, name in enumerate(path.parts):
        parent = descriptor
        try:
            if is_created:
                # 已经有了也继续；是不是目录由下一步打开时判断
                with suppress(FileExistsError):
                    os.mkdir(name, dir_fd=parent)
            descriptor = os.open(name, DIRECTORY_FLAGS | (os.O_NOFOLLOW if level else 0), dir_fd=parent)
        finally:
            os.close(parent)
    return descriptor


def read_regular_file(path: Path) -> bytes | None:
    """读普通文件，不跟随链接、不等待管道、限长；不存在时返回 ``None``。

    Raises:
        OSError: 打不开，例如是符号链接。
        ValueError: 不是普通文件，或太大。
    """
    try:
        directory = open_directory(path.parent)
    except FileNotFoundError:
        return None
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    finally:
        os.close(directory)
    with open(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("不是普通文件")
        content = source.read(MAX_GENERATED_BYTES + 1)
    if len(content) > MAX_GENERATED_BYTES:
        raise ValueError("文件太大")
    return content


def read_manifest_ids(path: Path) -> set[int]:
    """读已有清单里的槽位编号；文件不存在时返回空集。

    Raises:
        SlotGenerationError: 文件存在但不是槽位清单，不能当作可以覆盖的旧输出。
    """
    try:
        content = read_regular_file(path)
        if content is None:
            return set()
        slots = json.loads(content.decode("utf-8"))["slots"]
        return {int(slot["id"]) for slot in slots}
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
        raise SlotGenerationError(f"{path} 已存在但不是槽位清单，请确认后移走再运行") from error


def ensure_overwritable(path: Path) -> None:
    """确认 compose 输出位置是空的或是本脚本以前生成的，避免参数写错时盖掉手写的 compose 文件。

    Raises:
        SlotGenerationError: 该位置已有别的文件。
    """
    try:
        content = read_regular_file(path)
    except (OSError, ValueError) as error:
        raise SlotGenerationError(f"{path} 不是普通文件，拒绝覆盖") from error
    if content is not None and not content.startswith(GENERATED_MARKER.encode()):
        raise SlotGenerationError(f"{path} 已存在且不是本脚本生成的，拒绝覆盖")


def ensure_private_dir(path: Path) -> None:
    """建目录并把权限收紧到 0700（里面是 QQ 登录会话或代理口令）；已经是 0700 的不动。

    Raises:
        SlotGenerationError: 路径中有一级是符号链接或普通文件。
    """
    try:
        descriptor = open_directory(path, is_created=True)
    except PermissionError:
        raise
    except OSError as error:
        raise SlotGenerationError(f"{path} 不能用：路径里有符号链接或普通文件，请移走后再运行") from error
    try:
        if stat.S_IMODE(os.fstat(descriptor).st_mode) != PRIVATE_DIR_MODE:
            os.fchmod(descriptor, PRIVATE_DIR_MODE)
    finally:
        os.close(descriptor)


def write_generated_file(path: Path, content: str) -> None:
    """先写同目录的随机名临时文件再替换：中途失败不会留下半截文件，也不会写进别人预先放好的链接。"""
    directory = open_directory(path.parent, is_created=True)
    temporary = f".{path.name}.{secrets.token_hex(TEMPORARY_NAME_BYTES)}.tmp"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, GENERATED_FILE_MODE, dir_fd=directory)
        try:
            with open(descriptor, "w", encoding="utf-8") as output:
                os.fchmod(descriptor, GENERATED_FILE_MODE)
                output.write(content)
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(temporary, dir_fd=directory)
            raise
    finally:
        os.close(directory)


def generate(plans: Sequence[SlotPlan], output: Path, manifest: Path, *, is_node: bool = False) -> set[int]:
    """在当前目录（部署目录）里建目录、写 compose 覆盖文件与清单。所有检查都在写第一个文件之前完成。

    Args:
        plans: 要生成的槽位。
        output: compose 覆盖文件路径。
        manifest: 槽位清单路径。
        is_node: 是否节点模式，记进 compose 文件头。

    Returns:
        旧清单里有、这次没有生成的槽位编号。

    Raises:
        SlotGenerationError: 输出位置被别的文件占用，或槽位目录是符号链接。
        OSError: 没有权限等文件系统错误。
    """
    ensure_overwritable(output)
    dropped = read_manifest_ids(manifest) - {plan.id for plan in plans}
    for plan in plans:
        ensure_private_dir(Path(plan.data_dir))
        if plan.egress_dir is not None:
            ensure_private_dir(Path(plan.egress_dir))
    write_generated_file(output, render_compose(plans, is_node=is_node))
    write_generated_file(manifest, render_manifest(plans))
    return dropped


def chown_command(plans: Sequence[SlotPlan]) -> str:
    """把槽位数据目录交给 uid 1000 的命令，由部署者自己执行。"""
    roots = [SLOT_DATA_ROOT]
    if any(plan.has_egress for plan in plans):
        roots.append(EGRESS_DATA_ROOT)
    return f"sudo chown -R {SLOT_UID}:{SLOT_UID} {' '.join(roots)}"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="生成 LLBot 槽位的 compose 覆盖文件与槽位清单")
    parser.add_argument(
        "--count", type=int, help=f"槽位数量（默认 {DEFAULT_SLOT_COUNT}，带 --node 时默认 {NODE_SLOT_LIMIT}）"
    )
    parser.add_argument("--start", type=int, default=MIN_SLOT_ID, help="起始编号（默认 %(default)s）")
    parser.add_argument("--no-egress", action="store_true", help="不带出口边车，仅供测试")
    parser.add_argument("--node", action="store_true", help=f"自带服务器节点：最多 {NODE_SLOT_LIMIT} 个槽位")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT), help="compose 输出（默认 %(default)s）")
    parser.add_argument("--manifest", type=Path, default=Path(DEFAULT_MANIFEST), help="清单输出（默认 %(default)s）")
    args = parser.parse_args(argv)
    if args.count is None:
        args.count = NODE_SLOT_LIMIT if args.node else DEFAULT_SLOT_COUNT
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码。"""
    args = parse_args(argv)
    try:
        plans = plan_slots(args.count, args.start, has_egress=not args.no_egress, is_node=args.node)
        dropped = generate(plans, args.output, args.manifest, is_node=args.node)
    except SlotGenerationError as error:
        print(f"gen_slots: {error}", file=sys.stderr)
        return EXIT_FAILED
    except OSError as error:
        print(f"gen_slots: 写入失败：{error}；目录属于其他用户时请用 sudo 运行", file=sys.stderr)
        return EXIT_FAILED

    print(f"gen_slots: 已生成 {len(plans)} 个槽位（{plans[0].id}–{plans[-1].id}）：{args.output}、{args.manifest}")
    if dropped:
        ids = "、".join(str(slot_id) for slot_id in sorted(dropped))
        print(
            f"gen_slots: 警告：原清单里的槽位 {ids} 这次没有生成。"
            "note-cue 启动后会删除其中的空闲槽位，把有人占用的标成异常；数据目录没有删除",
            file=sys.stderr,
        )
    if os.getuid() != SLOT_UID:
        print(f"gen_slots: 当前用户不是 uid {SLOT_UID}，请执行（Linux 上必须）：\n  {chown_command(plans)}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
