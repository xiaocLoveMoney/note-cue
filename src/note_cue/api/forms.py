"""看板表单校验（Web 层入参）。"""

import re
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, field_validator

from note_cue.clock import from_local
from note_cue.consts.calendar_view_consts import MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR
from note_cue.consts.compose_consts import DEFAULT_COMPOSE_CATEGORY, DEFAULT_COMPOSE_URGENCY
from note_cue.consts.item_consts import (
    MAX_ACTION_LENGTH,
    MAX_LOCATION_LENGTH,
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    ItemCategory,
    Urgency,
)
from note_cue.consts.llbot_consts import MAX_AUTH_TOKEN_LENGTH
from note_cue.consts.notify_consts import DEFAULT_SMTP_PORT, SmtpSecurity
from note_cue.consts.setting_consts import (
    MAX_DAILY_BUDGET_USD,
    MAX_EMAIL_LENGTH,
    MAX_HOSTNAME_LENGTH,
    MAX_MODEL_NAME_LENGTH,
    MAX_SECRET_LENGTH,
    MAX_URL_LENGTH,
)
from note_cue.consts.web_consts import DATETIME_INPUT_FORMAT
from note_cue.service.feedback_service import ItemCorrection
from note_cue.service.manual_item_service import ManualItemDraft
from note_cue.service.user_settings_service import (
    BarkSettingsUpdate,
    LlmSettingsUpdate,
    SecretUpdate,
    SmtpSettingsUpdate,
)

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
"""收件地址格式：字符类互不重叠、重复次数有上限，不会回溯爆炸；也不可能匹配换行，杜绝邮件头注入。"""
HTTP_URL_PATTERN = re.compile(r"https?://[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~%/-]{0,190})?")
"""只接受 http(s)，主机与路径的字符类不含冒号和斜杠以外的分隔符，无回溯风险。"""
HOSTNAME_PATTERN = re.compile(r"[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}")
MODEL_NAME_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,64}")
CONTROL_CHARACTER_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
"""文本里不该出现的控制字符（换行、回车、制表符除外）。其中 NUL 写不进 PostgreSQL 的文本列。"""
PRINTABLE_TOKEN_PATTERN = re.compile(r"[\x21-\x7e]+")
"""账号、密钥：可见 ASCII，不含空白与换行。"""


def _check_pattern(value: str, pattern: re.Pattern[str], name: str, *, allow_empty: bool) -> str:
    value = value.strip()
    if not value and allow_empty:
        return value
    if pattern.fullmatch(value) is None:
        raise ValueError(f"invalid {name}")
    return value


def _reject_control_characters(value: str) -> str:
    if CONTROL_CHARACTER_PATTERN.search(value):
        raise ValueError("control character")
    return value


class CorrectionForm(BaseModel):
    """纠正表单。时间字段为 ``datetime-local`` 输入框格式，空串表示清空。"""

    title: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    start_time: str = Field("", max_length=len("2026-12-31T23:59"))
    deadline: str = Field("", max_length=len("2026-12-31T23:59"))
    location: str = Field("", max_length=MAX_LOCATION_LENGTH)
    action_required: str = Field("", max_length=MAX_ACTION_LENGTH)

    @field_validator("title", "location", "action_required", "start_time", "deadline")
    @classmethod
    def _strip(cls, value: str) -> str:
        return _reject_control_characters(value.strip())

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        # 长度下限在去空白之前检查，只有空格的标题会漏过去
        if not value:
            raise ValueError("blank title")
        return value

    @field_validator("start_time", "deadline")
    @classmethod
    def _check_time(cls, value: str) -> str:
        if value:
            datetime.strptime(value, DATETIME_INPUT_FORMAT)
        return value

    def to_correction(self, tz: ZoneInfo) -> ItemCorrection:
        """转为 Service 层的纠正对象。"""

        def parse(value: str) -> int | None:
            return from_local(datetime.strptime(value, DATETIME_INPUT_FORMAT), tz) if value else None

        return ItemCorrection(
            title=self.title,
            start_at=parse(self.start_time),
            deadline_at=parse(self.deadline),
            location=self.location or None,
            action_required=self.action_required or None,
        )


class ManualItemForm(CorrectionForm):
    """手动新建事务的表单。标题、时间、地点、需要做与纠正表单同一套规则（截止早于开始同样允许），另加分类、紧急度与备注。"""

    category: ItemCategory = DEFAULT_COMPOSE_CATEGORY
    urgency: Urgency = DEFAULT_COMPOSE_URGENCY
    summary: str = Field("", max_length=MAX_SUMMARY_LENGTH)

    @field_validator("summary", mode="before")
    @classmethod
    def _normalize_summary(cls, value: str) -> str:
        # 浏览器提交多行文本时把换行写成 CRLF，输入框的 maxlength 却按一个字算，先统一再检查长度
        return _reject_control_characters(value.replace("\r\n", "\n").strip())

    @field_validator("start_time", "deadline")
    @classmethod
    def _check_year(cls, value: str) -> str:
        if value and not MIN_CALENDAR_YEAR <= datetime.strptime(value, DATETIME_INPUT_FORMAT).year <= MAX_CALENDAR_YEAR:
            raise ValueError("year out of range")
        return value

    def to_draft(self, tz: ZoneInfo) -> ManualItemDraft:
        """转为 Service 层的新建对象。"""
        fields = self.to_correction(tz)
        return ManualItemDraft(
            title=fields.title,
            category=self.category,
            urgency=self.urgency,
            start_at=fields.start_at,
            deadline_at=fields.deadline_at,
            location=fields.location,
            action_required=fields.action_required,
            summary=self.summary,
        )


TIME_FIELD_MESSAGE = f"请选完整的日期和时间（{MIN_CALENDAR_YEAR}–{MAX_CALENDAR_YEAR} 年），或整个清空"
MANUAL_ITEM_FIELD_MESSAGES: dict[str, tuple[str, str]] = {
    "title": ("title", f"请填写标题，最多 {MAX_TITLE_LENGTH} 个字"),
    "category": ("category", "请从列表里选一种"),
    "urgency": ("urgency", "请从列表里选一种"),
    "start_time": ("start_time", TIME_FIELD_MESSAGE),
    "deadline": ("deadline", TIME_FIELD_MESSAGE),
    "location": ("location", f"最多 {MAX_LOCATION_LENGTH} 个字"),
    "action_required": ("action_required", f"最多 {MAX_ACTION_LENGTH} 个字"),
    "summary": ("summary", f"最多 {MAX_SUMMARY_LENGTH} 个字"),
}
"""``ManualItemForm`` 校验不通过的字段 →（页面上的输入框名, 写在那一栏旁边的说明）。"""


class MailSettingsForm(BaseModel):
    """邮件设置表单。收件地址为空表示清空。"""

    mail_to: str = Field("", max_length=MAX_EMAIL_LENGTH)
    is_enabled: bool = False

    @field_validator("mail_to")
    @classmethod
    def _check_mail_to(cls, value: str) -> str:
        value = value.strip()
        if value and EMAIL_PATTERN.fullmatch(value) is None:
            raise ValueError("invalid email address")
        return value


class LlmSettingsForm(BaseModel):
    """模型设置表单。API Key 留空表示保持不变。"""

    base_url: str = Field(max_length=MAX_URL_LENGTH)
    model: str = Field(max_length=MAX_MODEL_NAME_LENGTH)
    daily_budget_usd: Decimal = Field(ge=0, le=MAX_DAILY_BUDGET_USD)
    api_key: str = Field("", max_length=MAX_SECRET_LENGTH)
    should_clear_api_key: bool = False

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        return _check_pattern(value, HTTP_URL_PATTERN, "url", allow_empty=False)

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str) -> str:
        return _check_pattern(value, MODEL_NAME_PATTERN, "model name", allow_empty=False)

    @field_validator("api_key")
    @classmethod
    def _check_api_key(cls, value: str) -> str:
        return _check_pattern(value, PRINTABLE_TOKEN_PATTERN, "api key", allow_empty=True)

    def to_update(self) -> LlmSettingsUpdate:
        """转为 Service 层的修改对象。"""
        return LlmSettingsUpdate(
            base_url=self.base_url,
            model=self.model,
            daily_budget_usd=self.daily_budget_usd,
            api_key=SecretUpdate(self.api_key, self.should_clear_api_key),
        )


KEY_FORMAT_MESSAGE = "不能有空格、换行或中文，请重新复制一次"
SMTP_FIELD_MESSAGES: dict[str, tuple[str, str]] = {
    "host": ("smtp_host", "只填服务器名，不要带 http:// 或端口，例如 smtp.example.com"),
    "port": ("smtp_port", "请填 1 到 65535 之间的数字，常用 465 或 587"),
    "security": ("smtp_security", "请从列表里选一种"),
    "user": ("smtp_user", "不能有空格或中文，一般就是发件邮箱"),
    "password": ("smtp_password", KEY_FORMAT_MESSAGE),
}
"""``SmtpSettingsForm`` 校验不通过的字段 →（页面上的输入框名, 写在那一栏旁边的说明）；个人与系统 SMTP 共用。"""


def invalid_fields(exc: ValidationError, messages: dict[str, tuple[str, str]]) -> dict[str, str]:
    """把校验结果翻成（输入框名 → 说明）；只取字段名，不带提交的原值，里面可能有密钥。"""
    names = [str(item["loc"][0]) for item in exc.errors(include_input=False, include_context=False) if item["loc"]]
    return dict(messages[name] for name in names if name in messages)


class SmtpSettingsForm(BaseModel):
    """SMTP 设置表单。主机留空表示不发邮件；授权码留空表示保持不变。"""

    host: str = Field("", max_length=MAX_HOSTNAME_LENGTH)
    port: int = Field(DEFAULT_SMTP_PORT, ge=1, le=65535)
    security: SmtpSecurity = SmtpSecurity.SSL
    user: str = Field("", max_length=MAX_EMAIL_LENGTH)
    password: str = Field("", max_length=MAX_SECRET_LENGTH)
    should_clear_password: bool = False

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        return _check_pattern(value, HOSTNAME_PATTERN, "hostname", allow_empty=True)

    @field_validator("user", "password")
    @classmethod
    def _check_token(cls, value: str) -> str:
        return _check_pattern(value, PRINTABLE_TOKEN_PATTERN, "account", allow_empty=True)

    def to_update(self) -> SmtpSettingsUpdate:
        """转为 Service 层的修改对象。"""
        return SmtpSettingsUpdate(
            host=self.host,
            port=self.port,
            security=self.security,
            user=self.user,
            password=SecretUpdate(self.password, self.should_clear_password),
        )


class BarkSettingsForm(BaseModel):
    """Bark 设置表单。设备 key 留空表示保持不变。"""

    server: str = Field(max_length=MAX_URL_LENGTH)
    device_key: str = Field("", max_length=MAX_SECRET_LENGTH)
    should_clear_device_key: bool = False

    @field_validator("server")
    @classmethod
    def _check_server(cls, value: str) -> str:
        return _check_pattern(value, HTTP_URL_PATTERN, "url", allow_empty=False)

    @field_validator("device_key")
    @classmethod
    def _check_device_key(cls, value: str) -> str:
        return _check_pattern(value, PRINTABLE_TOKEN_PATTERN, "device key", allow_empty=True)

    def to_update(self) -> BarkSettingsUpdate:
        """转为 Service 层的修改对象。"""
        return BarkSettingsUpdate(
            server=self.server, device_key=SecretUpdate(self.device_key, self.should_clear_device_key)
        )


class SecretTokenForm(BaseModel):
    """单个密钥类输入（LLBot Auth Token、WebUI 口令）：可见 ASCII，不含空白与换行。"""

    value: str = Field(min_length=1, max_length=MAX_AUTH_TOKEN_LENGTH)

    @field_validator("value")
    @classmethod
    def _check_value(cls, value: str) -> str:
        return _check_pattern(value, PRINTABLE_TOKEN_PATTERN, "token", allow_empty=False)
