"""运行配置：全部来自环境变量或项目根目录的 .env 文件。"""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_ONEBOT_WS_URL = "ws://127.0.0.1:3001"
DEFAULT_RECORD_DIR = Path("data/records")


class Settings(BaseSettings):
    """应用配置。

    Attributes:
        onebot_ws_url: OneBot 11 正向 WebSocket 地址。
        onebot_token: OneBot access token，为空表示 OneBot 实现 未启用鉴权。
        record_dir: 原始事件录制目录（含隐私数据，已被 .gitignore 忽略）。
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    onebot_ws_url: str = DEFAULT_ONEBOT_WS_URL
    onebot_token: SecretStr = SecretStr("")
    record_dir: Path = DEFAULT_RECORD_DIR
