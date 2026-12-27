"""管理后台的配置：公共部分见 ``note_cue.config_base.WebSettings``，只有数据库地址用自己的变量名。"""

import re

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict

from note_cue.config_base import WebSettings, normalize_url
from note_cue_release.manifest import is_image_prefix

HUB_ENV_FILE = ".env.hub"
HUB_DATABASE_URL_ENV_VAR = "HUB_DATABASE_URL"
DEFAULT_HUB_DATABASE_URL = "sqlite+aiosqlite:///data/hub.db"
DEFAULT_RELEASE_BASE_URL = "https://github.com/xiaocLoveMoney/note-cue/releases"
DEFAULT_NODE_RELEASE_BASE_URL = "https://notice.xiaoclab.top/releases"
DEFAULT_NODE_IMAGE_PREFIX = "notice.xiaoclab.top/xiaoclovemoney"
RELEASE_URL_SCHEMES = frozenset({"https"})
MAX_RELEASE_BASE_URL_LENGTH = 512
RELEASE_URL_PATTERN = re.compile(r"^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[A-Za-z0-9._/-]*)?$")
"""与安装脚本 ``deploy/node/install.template.sh`` 的 ``URL_PATTERN`` 相同，由测试核对。"""
RELEASE_URL_HINT = "发布页地址需形如 https://github.com/<账号>/<仓库>/releases"
IMAGE_PREFIX_HINT = "镜像前缀需形如 ghcr.io/<账号>，全部小写，不带 https:// 与末尾斜杠"


def normalize_release_url(text: str) -> str:
    """校验发布页地址，去掉首尾空白与末尾斜杠。

    Args:
        text: 发布页地址。

    Raises:
        ValueError: 不是 https、太长，或含安装脚本不认的字符。
    """
    url = normalize_url(
        text.strip(), schemes=RELEASE_URL_SCHEMES, max_length=MAX_RELEASE_BASE_URL_LENGTH, hint=RELEASE_URL_HINT
    )
    if RELEASE_URL_PATTERN.fullmatch(url) is None:
        raise ValueError(RELEASE_URL_HINT)
    return url


def normalize_image_prefix(text: str) -> str:
    """校验镜像前缀，去掉首尾空白。

    Args:
        text: 镜像前缀，末尾不能有斜杠。

    Raises:
        ValueError: 格式不对或太长。
    """
    prefix = text.strip()
    if not is_image_prefix(prefix):
        raise ValueError(IMAGE_PREFIX_HINT)
    return prefix


class HubSettings(WebSettings):
    """从环境变量与 ``.env.hub`` 读取。

    Attributes:
        database_url: 只认 ``HUB_DATABASE_URL``。没有开 ``populate_by_name``，所以事务前台的 ``DATABASE_URL``
            即使在同一个环境里也不会被读到，两个应用不会误连同一个库。代码里构造时也要写成
            ``HubSettings(HUB_DATABASE_URL=...)``，写 ``database_url=`` 会被忽略。
        release_base_url: 管理后台自己去哪读新版本。必须是 https，不带账号口令、查询串与片段。
        node_release_base_url: 写进安装命令、给服务器用的发布页，格式同上。
        node_image_prefix: 写进安装命令、给服务器用的镜像前缀。

    最后三项只是兜底：在「系统设置」页保存过之后以页面上的为准（``service/release_address_service.py``）。
    """

    model_config = SettingsConfigDict(env_file=HUB_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(DEFAULT_HUB_DATABASE_URL, validation_alias=HUB_DATABASE_URL_ENV_VAR)
    release_base_url: str = DEFAULT_RELEASE_BASE_URL
    node_release_base_url: str = DEFAULT_NODE_RELEASE_BASE_URL
    node_image_prefix: str = DEFAULT_NODE_IMAGE_PREFIX

    @field_validator("release_base_url", "node_release_base_url")
    @classmethod
    def _check_release_base_url(cls, value: str) -> str:
        """校验发布页地址，去掉末尾斜杠。

        Raises:
            ValueError: 地址不合规。
        """
        return normalize_release_url(value)

    @field_validator("node_image_prefix")
    @classmethod
    def _check_image_prefix(cls, value: str) -> str:
        """校验镜像前缀。

        Raises:
            ValueError: 前缀不合规。
        """
        return normalize_image_prefix(value)
