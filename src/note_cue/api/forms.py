"""看板表单校验（Web 层入参）。"""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator

from note_cue.clock import from_local
from note_cue.consts.item_consts import MAX_ACTION_LENGTH, MAX_LOCATION_LENGTH, MAX_TITLE_LENGTH
from note_cue.consts.setting_consts import MAX_EMAIL_LENGTH
from note_cue.consts.web_consts import DATETIME_INPUT_FORMAT
from note_cue.service.feedback_service import ItemCorrection

EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
"""收件地址格式：字符类互不重叠、重复次数有上限，不会回溯爆炸；也不可能匹配换行，杜绝邮件头注入。"""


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
        return value.strip()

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
