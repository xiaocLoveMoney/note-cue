"""更新程序用到的路径，以及 ``config.json``。"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from note_cue_node.consts import (
    ADOPT_BACKUP_DIR_NAME,
    ADOPT_FILE_NAME,
    ADOPT_WORK_DIR_NAME,
    CONFIG_DIR,
    DEFAULT_DEPLOY_DIR,
    DEPLOY_DIR_VARIABLE,
    LOG_DIR,
    MAX_CONFIG_BYTES,
    MAX_URL_LENGTH,
    PRIVATE_DIR_MODE,
    PRIVATE_FILE_MODE,
    PROGRAM_PATH,
    REHEARSAL_DIR_NAME,
    REHEARSAL_REPORT_NAME,
    STATE_DIR,
)
from note_cue_node.errors import ConfigError
from note_cue_node.files import dump_json, parse_object, read_limited, require_text, write_atomic
from note_cue_node.patterns import IMAGE_PREFIX_PATTERN, TOKEN_PATTERN
from note_cue_release.consts import MANIFEST_FILE_NAME

_CONFIG_KEYS = ("hub_url", "node_token", "image_prefix", "release_base_url")


@dataclass(frozen=True)
class NodePaths:
    """本机文件的位置。"""

    deploy_dir: Path
    config_dir: Path = Path(CONFIG_DIR)
    state_dir: Path = Path(STATE_DIR)
    log_dir: Path = Path(LOG_DIR)
    program: Path = Path(PROGRAM_PATH)

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] = os.environ) -> "NodePaths":
        """部署目录取自环境变量，其余固定。

        Raises:
            ConfigError: 部署目录不是绝对路径。
        """
        deploy_dir = Path(environment.get(DEPLOY_DIR_VARIABLE) or DEFAULT_DEPLOY_DIR)
        if not deploy_dir.is_absolute():
            raise ConfigError(f"环境变量 {DEPLOY_DIR_VARIABLE} 必须是绝对路径")
        return cls(deploy_dir=deploy_dir)

    @property
    def config_file(self) -> Path:
        """管理后台地址与节点令牌。"""
        return self.config_dir / "config.json"

    @property
    def allowed_signers(self) -> Path:
        """验签公钥。"""
        return self.config_dir / "allowed_signers"

    @property
    def state_file(self) -> Path:
        """当前版本、最高序号与进行中的步骤。"""
        return self.state_dir / "state.json"

    @property
    def adopt_file(self) -> Path:
        """接管旧部署的进度；没有接管过时不存在。"""
        return self.state_dir / ADOPT_FILE_NAME

    @property
    def adopt_backup_root(self) -> Path:
        """每次接管各占一个子目录的备份。"""
        return self.state_dir / ADOPT_BACKUP_DIR_NAME

    @property
    def adopt_work_dir(self) -> Path:
        """接管与演练的临时目录。"""
        return self.state_dir / ADOPT_WORK_DIR_NAME

    @property
    def rehearsal_dir(self) -> Path:
        """演练用的数据副本。"""
        return self.state_dir / REHEARSAL_DIR_NAME

    @property
    def rehearsal_report(self) -> Path:
        """演练报告。"""
        return self.state_dir / REHEARSAL_REPORT_NAME

    @property
    def lock_file(self) -> Path:
        """操作锁。"""
        return self.state_dir / "lock"

    @property
    def public_dir(self) -> Path:
        """状态目录，对前台容器只读。"""
        return self.state_dir / "public"

    @property
    def requests_dir(self) -> Path:
        """请求目录，前台容器可写，内容不可信。"""
        return self.state_dir / "requests"

    @property
    def bundle_file(self) -> Path:
        """下载中的发布包。"""
        return self.state_dir / "bundle.tar.gz"

    @property
    def step_file(self) -> Path:
        """部署脚本写的当前步骤。"""
        return self.state_dir / "deploy-step"

    @property
    def result_file(self) -> Path:
        """部署脚本写的结果。"""
        return self.state_dir / "deploy-result.json"

    @property
    def env_file(self) -> Path:
        """事务前台的环境变量文件。"""
        return self.deploy_dir / ".env"

    @property
    def releases_dir(self) -> Path:
        """各版本的部署文件。"""
        return self.deploy_dir / "releases"

    @property
    def staging_dir(self) -> Path:
        """正在解开的发布包，解完才改名成正式目录。"""
        return self.releases_dir / ".incoming"

    @property
    def replaced_dir(self) -> Path:
        """换下来等着删除的同名版本目录。"""
        return self.releases_dir / ".replaced"

    def release_dir(self, commit: str) -> Path:
        """某个版本的部署文件。"""
        return self.releases_dir / commit

    def manifest_file(self, commit: str) -> Path:
        """某个版本已验签的清单，随部署文件一起留着，回滚与恢复时还要用。"""
        return self.release_dir(commit) / MANIFEST_FILE_NAME


@dataclass(frozen=True)
class NodeConfig:
    """``config.json`` 的内容。"""

    hub_url: str
    node_token: str = field(repr=False)
    image_prefix: str
    release_base_url: str


def normalize_base_url(value: str) -> str:
    """核对并规整网址：只收 HTTPS，去掉末尾的斜杠。

    Raises:
        ConfigError: 不是可用的 HTTPS 网址。
    """
    text = value.strip().rstrip("/")
    try:
        parts = urlsplit(text)
        is_valid = (
            parts.scheme == "https"
            and bool(parts.hostname)
            and (parts.port is None or parts.port > 0)
            and parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
        )
    except ValueError:
        is_valid = False
    is_plain = text.isascii() and text.isprintable() and " " not in text and len(text) <= MAX_URL_LENGTH
    if not is_valid or not is_plain:
        raise ConfigError("网址不对，要以 https:// 开头，例如 https://hub.example.com")
    return text


def require_image_prefix(value: str) -> str:
    """核对镜像前缀。

    Raises:
        ConfigError: 格式不对。
    """
    if IMAGE_PREFIX_PATTERN.fullmatch(value) is None:
        raise ConfigError("镜像前缀格式不对，例如 ghcr.io/example")
    return value


def load_config(paths: NodePaths) -> NodeConfig | None:
    """读取配置；还没登记过时返回空值。

    Raises:
        ConfigError: 文件损坏或读不了。
    """
    try:
        document = parse_object(read_limited(paths.config_file, MAX_CONFIG_BYTES), _CONFIG_KEYS)
        if not all(isinstance(value, str) for value in document.values()):
            raise ValueError("取值必须是文字")
        return NodeConfig(
            hub_url=normalize_base_url(document["hub_url"]),
            node_token=require_text(document["node_token"], TOKEN_PATTERN),
            image_prefix=require_image_prefix(document["image_prefix"]),
            release_base_url=normalize_base_url(document["release_base_url"]),
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, ConfigError) as error:
        raise ConfigError(f"{paths.config_file} 不可用（{error}），请重新登记") from error


def save_config(paths: NodePaths, config: NodeConfig) -> None:
    """写入配置，只有 root 可读。"""
    document = {
        "hub_url": config.hub_url,
        "node_token": config.node_token,
        "image_prefix": config.image_prefix,
        "release_base_url": config.release_base_url,
    }
    paths.config_dir.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    write_atomic(paths.config_file, dump_json(document), PRIVATE_FILE_MODE)
