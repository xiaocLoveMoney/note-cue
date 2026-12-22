"""运行配置：全部来自环境变量或项目根目录的 .env 文件。"""

from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, field_validator

from note_cue.config_base import WebSettings
from note_cue.consts.app_consts import APP_ENV_VAR, DEFAULT_APP_ENV, AppEnv
from note_cue.consts.llbot_consts import (
    DEFAULT_LLBOT_INSTANCE,
    DEFAULT_LLBOT_WEBUI_PASSWORD_FILE,
    DEFAULT_LLBOT_WEBUI_URL,
)
from note_cue.consts.llm_consts import DEFAULT_DAILY_BUDGET_USD, DEFAULT_LLM_BASE_URL, DEFAULT_LLM_MODEL
from note_cue.consts.node_update_consts import (
    DEFAULT_NODE_REQUEST_DIR,
    DEFAULT_NODE_STATUS_DIR,
    SETUP_CODE_HASH_ENV_VAR,
    SETUP_CODE_HASH_PATTERN,
)
from note_cue.consts.notify_consts import DEFAULT_BARK_SERVER, DEFAULT_DIGEST_HOUR
from note_cue.consts.slot_consts import NODE_MODE_ENV_VAR

DEFAULT_ONEBOT_WS_URL = "ws://127.0.0.1:3001"
DEFAULT_RECORD_DIR = Path("data/records")
DEFAULT_SLOT_DATA_ROOT = Path("data/llbot-slots")
DEFAULT_EGRESS_DATA_ROOT = Path("data/proxy-slots")
DEFAULT_PROFILE_PATH = Path("config/profile.yaml")
DEFAULT_GROUPS_PATH = Path("config/groups.yaml")
DEFAULT_AGGREGATE_WINDOW_SECONDS = 90
MAX_AGGREGATE_WINDOW_SECONDS = 3600
MAX_HOUR_OF_DAY = 23
BOOLEAN_TEXTS = {"": False, "false": False, "true": True}
"""环境变量里开关的写法，不分大小写；留空等于关。"""


class Settings(WebSettings):
    """事务前台的配置：在 ``WebSettings``（数据库、会话、来源地址、SMTP、owner）之上加接入、模型与推送。

    Attributes:
        app_env: 运行环境（``dev`` / ``prod``），只用于在邮件主题与正文里标注 DEV / PROD。
        onebot_ws_url: OneBot 11 正向 WebSocket 地址。
        onebot_token: OneBot access token，为空表示 OneBot 实现未启用鉴权。
        llbot_webui_url: LLBot WebUI 地址，看板「QQ 接入」页经它完成 Auth Token 录入与扫码登录。
        llbot_instance: LLBot 实例名。
        LLBot 管理口令所在的文件（字段 llbot_webui_password_file），看板上没有保存口令时自动读取它。
        slot_manifest_path: 槽位清单（``deploy/gen_slots.py`` 生成的 JSON）；空串表示只有 0 号槽位。
        node_mode: 节点模式（用户自己的服务器）：整台最多 ``NODE_SLOT_LIMIT`` 个槽位，不用 0 号槽位，忽略托管开关。
        setup_code_hash: 节点首次建管理员用的开通码的 SHA-256（小写十六进制）；空串表示不启用 ``/setup``。
        node_status_dir / node_request_dir: 节点更新程序写状态、收请求的目录，「系统更新」页用。
        slot_data_root / egress_data_root: 清单里各槽位的 LLBot 数据目录、边车配置目录必须在它们之下。
        record_dir: M0 原始事件录制目录（含隐私数据，已被 .gitignore 忽略）。
        profile_path / groups_path: 个人画像与群分级配置文件。
        aggregate_window_seconds: 同一发送者连续消息的聚合窗口；消息至少静置这么久才进入判断。
        deepseek_*: 模型调用配置；``llm_daily_budget_usd`` 为每日费用上限，超出后熔断降级。
        bark_* / qq_push_*: 推送渠道；未配置的渠道自动禁用，QQ 私聊默认关闭。
        mail_to: 初始收件地址；在看板设置页保存过之后以数据库里的值为准。
        calendar_token: 日历订阅 token；多用户后只用于保留 owner 现有的订阅地址，由 ``BootstrapService`` 在 owner
            尚未设置时导入一次。
    """

    app_env: AppEnv = DEFAULT_APP_ENV
    onebot_ws_url: str = DEFAULT_ONEBOT_WS_URL
    onebot_token: SecretStr = SecretStr("")
    llbot_webui_url: str = DEFAULT_LLBOT_WEBUI_URL
    llbot_instance: str = Field(DEFAULT_LLBOT_INSTANCE, pattern=r"^[A-Za-z0-9_-]{1,32}$")
    llbot_webui_password_file: Path = Path(DEFAULT_LLBOT_WEBUI_PASSWORD_FILE)
    slot_manifest_path: str = ""
    node_mode: bool = False
    setup_code_hash: SecretStr = SecretStr("")
    node_status_dir: Path = DEFAULT_NODE_STATUS_DIR
    node_request_dir: Path = DEFAULT_NODE_REQUEST_DIR
    slot_data_root: Path = DEFAULT_SLOT_DATA_ROOT
    egress_data_root: Path = DEFAULT_EGRESS_DATA_ROOT
    record_dir: Path = DEFAULT_RECORD_DIR

    profile_path: Path = DEFAULT_PROFILE_PATH
    groups_path: Path = DEFAULT_GROUPS_PATH
    aggregate_window_seconds: int = Field(DEFAULT_AGGREGATE_WINDOW_SECONDS, ge=0, le=MAX_AGGREGATE_WINDOW_SECONDS)

    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_base_url: str = DEFAULT_LLM_BASE_URL
    deepseek_model: str = DEFAULT_LLM_MODEL
    llm_daily_budget_usd: Decimal = Field(DEFAULT_DAILY_BUDGET_USD, ge=0)

    bark_key: SecretStr = SecretStr("")
    bark_server: str = DEFAULT_BARK_SERVER
    mail_to: str = ""
    qq_push_enabled: bool = False
    qq_push_user_id: int | None = None
    digest_hour: int = Field(DEFAULT_DIGEST_HOUR, ge=0, le=MAX_HOUR_OF_DAY)

    calendar_token: SecretStr = SecretStr("")

    @field_validator("app_env", mode="before")
    @classmethod
    def _check_app_env(cls, value: Any) -> Any:
        """非法的 ``APP_ENV`` 在启动时给出带合法取值的明确错误，而不是默默按开发环境运行。

        Raises:
            ValueError: 取值不在 ``AppEnv`` 之内。
        """
        allowed = [env.value for env in AppEnv]
        if value not in allowed:
            raise ValueError(f"{APP_ENV_VAR} 只能是 {' / '.join(allowed)}，当前值：{value!r}")
        return value

    @field_validator("node_mode", mode="before")
    @classmethod
    def _check_node_mode(cls, value: Any) -> Any:
        """``NODE_MODE`` 只认 true / false（部署脚本也读它，不接受 1、yes 之类的写法），留空等于 false。

        Raises:
            ValueError: 其他取值。
        """
        if isinstance(value, bool):
            return value
        parsed = BOOLEAN_TEXTS.get(value.strip().lower()) if isinstance(value, str) else None
        if parsed is None:
            raise ValueError(f"{NODE_MODE_ENV_VAR} 只能是 true 或 false，当前值：{value!r}")
        return parsed

    @field_validator("setup_code_hash")
    @classmethod
    def _check_setup_code_hash(cls, value: SecretStr) -> SecretStr:
        """留空，或 64 位小写十六进制。写错时没有任何开通码能通过，启动时就指出。

        Raises:
            ValueError: 格式不对；错误信息不含取值。
        """
        text = value.get_secret_value().strip()
        if text and not SETUP_CODE_HASH_PATTERN.fullmatch(text):
            raise ValueError(f"{SETUP_CODE_HASH_ENV_VAR} 只能留空，或填 64 位小写十六进制的 SHA-256")
        return SecretStr(text)

    @field_validator("qq_push_user_id", mode="before")
    @classmethod
    def _blank_push_user_id_is_unset(cls, value: Any) -> Any:
        """``QQ_PUSH_USER_ID`` 留空（``.env.example`` 的写法）等同于没设置，不挡住启动。"""
        return None if isinstance(value, str) and not value.strip() else value
