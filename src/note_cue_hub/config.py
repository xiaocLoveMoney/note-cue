"""管理后台的配置：公共部分见 ``note_cue.config_base.WebSettings``，只有数据库地址用自己的变量名。"""

from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict

from note_cue.config_base import WebSettings

HUB_ENV_FILE = ".env.hub"
HUB_DATABASE_URL_ENV_VAR = "HUB_DATABASE_URL"
DEFAULT_HUB_DATABASE_URL = "sqlite+aiosqlite:///data/hub.db"
DEFAULT_RELEASE_BASE_URL = "https://github.com/xiaocLoveMoney/note-cue/releases"
RELEASE_URL_SCHEME = "https"
MAX_RELEASE_BASE_URL_LENGTH = 512


class HubSettings(WebSettings):
    """从环境变量与 ``.env.hub`` 读取。

    Attributes:
        database_url: 只认 ``HUB_DATABASE_URL``。没有开 ``populate_by_name``，所以事务前台的 ``DATABASE_URL``
            即使在同一个环境里也不会被读到，两个应用不会误连同一个库。代码里构造时也要写成
            ``HubSettings(HUB_DATABASE_URL=...)``，写 ``database_url=`` 会被忽略。
        release_base_url: 发布页的地址，管理后台只访问它。必须是 https，不带账号口令、查询串与片段。
    """

    model_config = SettingsConfigDict(env_file=HUB_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(DEFAULT_HUB_DATABASE_URL, validation_alias=HUB_DATABASE_URL_ENV_VAR)
    release_base_url: str = DEFAULT_RELEASE_BASE_URL

    @field_validator("release_base_url")
    @classmethod
    def _check_release_base_url(cls, value: str) -> str:
        """校验发布页地址，去掉末尾斜杠。

        Raises:
            ValueError: 地址不合规。
        """
        text = value.strip()
        hint = "RELEASE_BASE_URL 需形如 https://github.com/<账号>/<仓库>/releases"
        if len(text) > MAX_RELEASE_BASE_URL_LENGTH:
            raise ValueError(hint)
        try:
            parts = urlsplit(text)
            _ = parts.port  # 端口非数字或越界时在这里抛 ValueError
        except ValueError as e:
            raise ValueError(hint) from e
        has_userinfo = parts.username is not None or parts.password is not None
        has_extra = "?" in text or "#" in text
        if parts.scheme != RELEASE_URL_SCHEME or not parts.hostname or has_userinfo or has_extra:
            raise ValueError(hint)
        return text.rstrip("/")
