"""接管之前的检查：全部只读，一次跑完再汇总。原因里只写键名，不写任何取值。"""

import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from note_cue_node.adopt_backup import RELEASES_DIR, backup_bytes, irregular_names
from note_cue_node.adopt_files import CONFIG_DIR_NAME, DATA_DIR, DATABASE_FILE
from note_cue_node.adopt_host import AdoptHost, Container
from note_cue_node.config import NodeConfig
from note_cue_node.consts import (
    ADOPT_APP_BINDING,
    ADOPT_APP_PORT,
    ADOPT_DATABASE_URL,
    ADOPT_GATEWAY,
    ADOPT_IMAGE_RESERVE_GB,
    ADOPT_NETWORK_NAME,
    ADOPT_PROJECT_NAME,
    ADOPT_SOURCE_SERVICES,
    ADOPT_SUBNET,
    APP_IMAGE_REPOSITORY,
    APP_UID,
    BYTES_PER_GB,
    LOOPBACK_ADDRESS,
    MIN_AVAILABLE_MEMORY_MB,
    MIN_COMPOSE_VERSION,
    MIN_DOCKER_VERSION,
    MIN_FREE_DISK_GB,
    MIN_SECRET_LENGTH,
    ORIGIN_REFUSED_STATUS,
    SINGLE_USER_REVISION,
)
from note_cue_node.context import NodeContext
from note_cue_node.deployment import DEPLOY_JOURNAL
from note_cue_node.doctor import CheckResult
from note_cue_node.env_file import read_env_value
from note_cue_node.errors import NodeError
from note_cue_node.patterns import ADOPT_PATH_PATTERN, DOMAIN_PATTERN, EMAIL_PATTERN, OLD_TAG_PATTERN, USERNAME_PATTERN
from note_cue_node.setup import SiteChecks
from note_cue_node.state import ReleaseTarget
from note_cue_node.updater import fetch_target_manifest
from note_cue_release.consts import ARCHITECTURES
from note_cue_release.errors import ReleaseError

_SOURCE_FILES = (".env", "compose.yaml")
_SOURCE_DIRECTORIES = ("deploy", DATA_DIR, RELEASES_DIR, CONFIG_DIR_NAME)
_SERVER_COMPOSE = "deploy/compose.deploy.yaml"
_NODE_FILES = ("deploy/compose.node.yaml", "deploy/compose.slots.yaml", str(DEPLOY_JOURNAL))
_REQUIRED_SECRET = "SESSION_SECRET"  # noqa: S105 -- 键名
_OPTIONAL_SECRETS = ("DASHBOARD_PASSWORD", "CALENDAR_TOKEN")
_CONFLICTING_VARIABLES = ("PROXY_SLOT_IMAGE", "LLBOT_SLOT_IMAGE", "COMPOSE_PROJECT_NAME")
_PG_OFF_VALUES = ("", "false")
_PASSWORD_VARIABLE = "DASHBOARD_PASSWORD"  # noqa: S105 -- 键名
_PASSWORD_SETTING = "dashboard_password_hash"  # noqa: S105 -- 键名
_SCRYPT_PREFIX = "scrypt$"
_PLACEHOLDER_EMAIL_SUFFIX = ".invalid"
_OWNER_ROLE = "owner"
_SQLITE_OK = "ok"


@dataclass(frozen=True)
class AdoptInputs:
    """命令行给出的内容；没给的可选项为空。"""

    source_dir: str
    domain: str
    owner_username: str = ""
    owner_email: str = ""
    target: ReleaseTarget | None = None


def open_readonly(path: Path) -> sqlite3.Connection:
    """只读打开 SQLite；正在被别的程序使用时也可以。调用方负责关闭。"""
    return sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)


def owner_problem(database: Path, username: str) -> str:
    """升级后的库里是不是只有给定的这一个 owner，并且有口令；正常时返回空串。"""
    try:
        with closing(open_readonly(database)) as connection:
            rows = connection.execute(
                "SELECT username, password_hash <> '' FROM app_user WHERE role = ?", (_OWNER_ROLE,)
            ).fetchall()
    except sqlite3.Error as error:
        return f"读不了数据库（{type(error).__name__}）"
    if len(rows) != 1:
        return f"数据库里有 {len(rows)} 个 owner 账号，应当恰好一个"
    if rows[0][0] != username:
        return "owner 的用户名与给定的不一致"
    return "" if rows[0][1] else "owner 没有口令"


def find_old_tag(containers: list[Container], source: Path) -> str:
    """核对旧部署的容器，返回旧应用的版本哈希。

    Raises:
        NodeError: 不是预期的样子。
    """
    services = sorted(container.service for container in containers)
    if services != sorted(ADOPT_SOURCE_SERVICES):
        found = "、".join(services) or "没有容器"
        raise NodeError(f"项目 {ADOPT_PROJECT_NAME} 应当恰好有 app 与 llbot 各一个容器，现在是：{found}")
    if stopped := [container.service for container in containers if not container.is_running]:
        raise NodeError(f"没有在运行：{'、'.join(stopped)}")
    if any(container.working_dir != str(source) for container in containers):
        raise NodeError("容器不是从给定的旧目录启动的")
    repository, _, tag = _container_of(containers, "app").image.partition(":")
    if repository != APP_IMAGE_REPOSITORY or OLD_TAG_PATTERN.fullmatch(tag) is None:
        raise NodeError("app 的镜像不是 note-cue:<提交哈希>")
    if not _is_real(source / RELEASES_DIR / tag, stat.S_ISDIR):
        raise NodeError(f"缺少旧版本的源码 {RELEASES_DIR}/{tag}")
    return tag


class AdoptChecks:
    """逐项预检。"""

    def __init__(
        self,
        context: NodeContext,
        host: AdoptHost,
        site_checks: SiteChecks,
        inputs: AdoptInputs,
        config: NodeConfig,
    ) -> None:
        """``config`` 在登记之前由命令行的地址拼成，``hub_url`` 可以为空，表示不检查管理后台。"""
        self._context = context
        self._host = host
        self._site_checks = site_checks
        self._inputs = inputs
        self._config = config
        self._source = Path(inputs.source_dir)

    def run(self) -> list[CheckResult]:
        """依次执行全部检查。"""
        checks: tuple[tuple[str, Callable[[], str]], ...] = (
            ("系统", self._system_problem),
            ("旧目录", self._source_problem),
            ("旧部署形态", self._layout_problem),
            ("目标目录", self._target_problem),
            ("容器", self._container_problem),
            ("端口", self._port_problem),
            ("网络", self._network_problem),
            ("配置取值", self._secret_problem),
            ("配置冲突", self._conflict_problem),
            ("数据库", self._database_problem),
            ("看板口令", self._password_problem),
            ("源站校验", self._origin_problem),
            ("公网", self._site_problem),
            ("内存", self._memory_problem),
            ("硬盘", self._disk_problem),
            ("发布页与管理后台", self._release_problem),
            ("输入", self._input_problem),
        )
        return [CheckResult(name, _problem_of(check)) for name, check in checks]

    def old_tag(self) -> str:
        """旧应用的版本哈希，异常见 ``find_old_tag``。"""
        return find_old_tag(self._host.containers(ADOPT_PROJECT_NAME), self._source)

    # ---------- 系统与目录 ----------

    def _system_problem(self) -> str:
        if not self._host.has_systemd():
            return "系统没有用 systemd 启动"
        if self._context.arch not in ARCHITECTURES:
            return "不支持这台服务器的 CPU 架构"
        for name, version, minimum in (
            ("Docker", self._host.docker_version(), MIN_DOCKER_VERSION),
            ("Docker Compose", self._host.compose_version(), MIN_COMPOSE_VERSION),
        ):
            if version < minimum:
                return f"{name} 版本太旧（{_dotted(version)}），至少要 {_dotted(minimum)}"
        return ""

    def _source_problem(self) -> str:
        text = self._inputs.source_dir
        is_plain_path = ADOPT_PATH_PATTERN.fullmatch(text) is not None and ".." not in self._source.parts
        if not is_plain_path or str(self._source) != text:
            return "旧目录要写成绝对路径，不带 .. 与末尾的斜杠"
        if not _is_real(self._source, stat.S_ISDIR):
            return "不存在，或者不是普通目录"
        missing = [name for name in _SOURCE_FILES if not _is_real(self._source / name, stat.S_ISREG)]
        missing += [name for name in _SOURCE_DIRECTORIES if not _is_real(self._source / name, stat.S_ISDIR)]
        if missing:
            return f"缺少，或者是符号链接：{'、'.join(missing)}"
        if irregular := irregular_names(self._source):
            return f"不是普通文件或目录（可能是符号链接）：{'、'.join(irregular)}"
        if self._host.get_owner(self._source / DATA_DIR)[0] != APP_UID:
            return f"{DATA_DIR} 不归 uid {APP_UID} 所有"
        return ""

    def _layout_problem(self) -> str:
        if not (self._source / _SERVER_COMPOSE).is_file():
            return f"没有 {_SERVER_COMPOSE}，不是用部署脚本装的"
        found = [name for name in _NODE_FILES if os.path.lexists(self._source / name)]
        return f"不应当有：{'、'.join(found)}" if found else ""

    def _target_problem(self) -> str:
        target = self._context.paths.deploy_dir
        if os.path.lexists(target):
            return f"{target} 已经存在"
        if os.path.ismount(self._source):
            return "旧目录是挂载点，不能改名"
        # 移动靠改名；接管备份与移走的数据在状态目录，也靠改名
        places = (self._source, self._source / DATA_DIR, target.parent, self._context.paths.state_dir)
        if len({place.stat().st_dev for place in (self._source.parent, *places)}) != 1:
            return f"旧目录、{target.parent} 与 {self._context.paths.state_dir} 不在同一个文件系统"
        return ""

    # ---------- 容器 ----------

    def _container_problem(self) -> str:
        self.old_tag()
        return ""

    def _port_problem(self) -> str:
        containers = self._host.containers(ADOPT_PROJECT_NAME)
        if _container_of(containers, "app").bindings != ((ADOPT_APP_PORT, *ADOPT_APP_BINDING),):
            return f"app 应当只发布 {':'.join(ADOPT_APP_BINDING)}"
        if any(address != LOOPBACK_ADDRESS for _, address, _ in _container_of(containers, "llbot").bindings):
            return f"llbot 的端口应当只发布在 {LOOPBACK_ADDRESS}"
        return ""

    def _network_problem(self) -> str:
        network = self._host.network(ADOPT_NETWORK_NAME)
        if network is None or network.project != ADOPT_PROJECT_NAME:
            return f"没有本项目的网络 {ADOPT_NETWORK_NAME}"
        if network.pools != ((ADOPT_SUBNET, ADOPT_GATEWAY),):
            return f"网段应当是 {ADOPT_SUBNET}，网关 {ADOPT_GATEWAY}"
        own_ids = {container.id for container in self._host.containers(ADOPT_PROJECT_NAME)}
        return "" if network.container_ids <= own_ids else "里面有别的项目的容器"

    # ---------- 配置与数据库 ----------

    def _env_value(self, name: str) -> str:
        return read_env_value(self._source / ".env", name)

    def _secret_problem(self) -> str:
        too_short = [_REQUIRED_SECRET] if len(self._env_value(_REQUIRED_SECRET)) < MIN_SECRET_LENGTH else []
        too_short += [name for name in _OPTIONAL_SECRETS if 0 < len(self._env_value(name)) < MIN_SECRET_LENGTH]
        return f"至少要 {MIN_SECRET_LENGTH} 位：{'、'.join(too_short)}" if too_short else ""

    def _conflict_problem(self) -> str:
        found = [name for name in _CONFLICTING_VARIABLES if self._env_value(name)]
        if self._env_value("DEPLOY_PG").lower() not in _PG_OFF_VALUES:
            found.append("DEPLOY_PG")
        if self._env_value("DATABASE_URL") not in ("", ADOPT_DATABASE_URL):
            found.append("DATABASE_URL")
        return f".env 里这些设置不支持接管：{'、'.join(found)}" if found else ""

    def _open_database(self) -> sqlite3.Connection:
        """只读打开旧库。它是符号链接时不打开：SQLite 会在真正的库旁边新建 ``-wal`` 与 ``-shm``。"""
        path = self._source / DATABASE_FILE
        if not _is_real(path, stat.S_ISREG):
            raise NodeError(f"{DATABASE_FILE} 不存在，或者不是普通文件")
        return open_readonly(path)

    def _database_problem(self) -> str:
        with closing(self._open_database()) as connection:
            revisions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
            if revisions != [(SINGLE_USER_REVISION,)]:
                return f"数据库版本不是 {SINGLE_USER_REVISION}，要先把旧部署更新到单用户版的最后一版"
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'app_user'").fetchone() is not None:
                return "已经是多用户的数据库"
            if connection.execute("PRAGMA quick_check").fetchall() != [(_SQLITE_OK,)]:
                return "没有通过完整性检查"
        return ""

    def _password_problem(self) -> str:
        if self._env_value(_PASSWORD_VARIABLE):
            return ""
        with closing(self._open_database()) as connection:
            row = connection.execute("SELECT value FROM app_setting WHERE key = ?", (_PASSWORD_SETTING,)).fetchone()
        has_password = row is not None and str(row[0]).startswith(_SCRYPT_PREFIX)
        return "" if has_password else "看板没有设置口令，接管之后会登录不了"

    # ---------- 网络与资源 ----------

    def _require_domain(self) -> str:
        if DOMAIN_PATTERN.fullmatch(self._inputs.domain) is None:
            raise NodeError("域名格式不对，没有检查")
        return self._inputs.domain

    def _origin_problem(self) -> str:
        status = self._host.origin_status(self._require_domain())
        if status == ORIGIN_REFUSED_STATUS:
            return ""
        found = f"返回了 {status}" if status else "连不上"
        return f"不带回源头直连本机的 443，应当返回 {ORIGIN_REFUSED_STATUS}，现在{found}"

    def _site_problem(self) -> str:
        return self._site_checks.site_problem(self._require_domain())

    def _memory_problem(self) -> str:
        available = self._host.available_memory_mb()
        if available < MIN_AVAILABLE_MEMORY_MB:
            return f"可用内存只有 {available} MB，至少要 {MIN_AVAILABLE_MEMORY_MB} MB"
        return ""

    def _disk_problem(self) -> str:
        needed = (MIN_FREE_DISK_GB + ADOPT_IMAGE_RESERVE_GB) * BYTES_PER_GB + backup_bytes(self._source, self.old_tag())
        paths = self._context.paths
        for path in (paths.deploy_dir.parent, paths.state_dir, self._host.docker_data_dir()):
            free = self._context.free_bytes(path)
            if free < needed:
                return f"{path} 只剩 {free // BYTES_PER_GB} GB，至少要 {-(-needed // BYTES_PER_GB)} GB"
        return ""

    def _release_problem(self) -> str:
        if self._inputs.target is None:
            self._context.fetch_latest_manifest(self._config)
        else:
            fetch_target_manifest(self._context, self._config, self._inputs.target)
        if self._config.hub_url and not self._host.is_hub_reachable(self._config.hub_url):
            return "连不上管理后台"
        return ""

    def _input_problem(self) -> str:
        inputs = self._inputs
        wrong = [] if DOMAIN_PATTERN.fullmatch(inputs.domain) else ["域名"]
        if inputs.owner_username and USERNAME_PATTERN.fullmatch(inputs.owner_username) is None:
            wrong.append("用户名（3 到 32 位小写字母、数字、下划线）")
        email = inputs.owner_email
        if email and (EMAIL_PATTERN.fullmatch(email) is None or email.endswith(_PLACEHOLDER_EMAIL_SUFFIX)):
            wrong.append("邮箱")
        return f"格式不对：{'、'.join(wrong)}" if wrong else ""


def _problem_of(check: Callable[[], str]) -> str:
    try:
        return check()
    except (NodeError, ReleaseError) as error:
        return str(error)
    except OSError as error:
        return f"没能检查：{error.strerror or type(error).__name__}"
    except (ValueError, sqlite3.Error) as error:
        # 信息里可能带着文件的内容，只写类型
        return f"没能检查（{type(error).__name__}）"


def _container_of(containers: list[Container], service: str) -> Container:
    for container in containers:
        if container.service == service:
            return container
    raise NodeError(f"没有 {service} 容器")


def _is_real(path: Path, is_kind: Callable[[int], bool]) -> bool:
    try:
        return is_kind(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _dotted(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)
