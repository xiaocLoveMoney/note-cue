"""管理后台的配置：公共部分见 ``note_cue.config_base.WebSettings``，只有数据库地址用自己的变量名。"""

from pydantic import Field
from pydantic_settings import SettingsConfigDict

from note_cue.config_base import WebSettings

HUB_ENV_FILE = ".env.hub"
HUB_DATABASE_URL_ENV_VAR = "HUB_DATABASE_URL"
DEFAULT_HUB_DATABASE_URL = "sqlite+aiosqlite:///data/hub.db"


class HubSettings(WebSettings):
    """从环境变量与 ``.env.hub`` 读取。

    Attributes:
        database_url: 只认 ``HUB_DATABASE_URL``。没有开 ``populate_by_name``，所以事务前台的 ``DATABASE_URL``
            即使在同一个环境里也不会被读到，两个应用不会误连同一个库。代码里构造时也要写成
            ``HubSettings(HUB_DATABASE_URL=...)``，写 ``database_url=`` 会被忽略。
    """

    model_config = SettingsConfigDict(env_file=HUB_ENV_FILE, env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(DEFAULT_HUB_DATABASE_URL, validation_alias=HUB_DATABASE_URL_ENV_VAR)
