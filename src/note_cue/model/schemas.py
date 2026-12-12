"""pydantic Schema 与数据类（DTO / BO 层）：配置文件、模型输出、流水线中间对象。"""

from dataclasses import dataclass, field

from pydantic import BaseModel, Field, field_validator

from note_cue.consts.group_consts import DEFAULT_GROUP_TIER, GroupTier
from note_cue.consts.item_consts import (
    MAX_ACTION_LENGTH,
    MAX_LOCATION_LENGTH,
    MAX_REASON_LENGTH,
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    ItemCategory,
)

MAX_PROFILE_ENTRIES = 50
MAX_PROFILE_ENTRY_LENGTH = 100
MAX_GROUPS = 1000
MAX_GROUP_NOTE_LENGTH = 64
MIN_GROUP_ID = 10_000
MAX_GROUP_ID = 99_999_999_999

ProfileEntries = list[str]


def _validate_entries(values: ProfileEntries) -> ProfileEntries:
    if len(values) > MAX_PROFILE_ENTRIES:
        raise ValueError(f"at most {MAX_PROFILE_ENTRIES} entries")
    for value in values:
        if len(value) > MAX_PROFILE_ENTRY_LENGTH:
            raise ValueError(f"entry longer than {MAX_PROFILE_ENTRY_LENGTH} characters")
    return values


class ProfileConfig(BaseModel):
    """个人画像，来自 config/profile.yaml，写进 system prompt。

    Attributes:
        identity: 身份描述，如学校、年级、专业、班级。
        roles: 担任的职务、加入的社团。
        interests: 关心的主题。
        ignore_topics: 明确不关心的主题。
        alert_keywords: 出现即直通的关键词（如自己的姓名、学号后几位）；只在本地匹配，不发给模型。
    """

    identity: ProfileEntries = Field(default_factory=list)
    roles: ProfileEntries = Field(default_factory=list)
    interests: ProfileEntries = Field(default_factory=list)
    ignore_topics: ProfileEntries = Field(default_factory=list)
    alert_keywords: ProfileEntries = Field(default_factory=list)

    @field_validator("identity", "roles", "interests", "ignore_topics", "alert_keywords")
    @classmethod
    def check_entries(cls, values: ProfileEntries) -> ProfileEntries:
        """限制条目数量与长度，防止超大配置撑爆 prompt。"""
        return _validate_entries(values)


class GroupRule(BaseModel):
    """单个群的分级配置。"""

    group_id: int = Field(ge=MIN_GROUP_ID, le=MAX_GROUP_ID)
    tier: GroupTier
    note: str = Field("", max_length=MAX_GROUP_NOTE_LENGTH)


class GroupsConfig(BaseModel):
    """群分级配置，来自 config/groups.yaml。"""

    default_tier: GroupTier = DEFAULT_GROUP_TIER
    groups: list[GroupRule] = Field(default_factory=list, max_length=MAX_GROUPS)

    def rule_for(self, group_id: int) -> GroupRule | None:
        """查找某个群的配置，未配置返回 None。"""
        return next((rule for rule in self.groups if rule.group_id == group_id), None)


class LlmJudgement(BaseModel):
    """模型对一个候选的判断与字段抽取结果。时间字段为本地时间 ``YYYY-MM-DD HH:MM`` 字符串。"""

    is_relevant: bool
    confidence: float = Field(ge=0.0, le=1.0)
    category: ItemCategory = ItemCategory.OTHER
    title: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    summary: str = Field("", max_length=MAX_SUMMARY_LENGTH)
    start_time: str | None = None
    deadline: str | None = None
    location: str | None = Field(None, max_length=MAX_LOCATION_LENGTH)
    action_required: str | None = Field(None, max_length=MAX_ACTION_LENGTH)
    reason: str = Field("", max_length=MAX_REASON_LENGTH)
    is_update: bool = False
    """这条消息是在补充或修改 prompt 里给出的「可能相关的已有事务」。"""

    @field_validator("category", mode="before")
    @classmethod
    def _fallback_category(cls, value: object) -> object:
        # 模型偶尔会输出枚举外的类别，归为 other 而不是整条判废
        return value if value in set(ItemCategory) else ItemCategory.OTHER

    @field_validator("start_time", "deadline", "location", "action_required", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value


@dataclass(frozen=True, slots=True)
class ParsedMessage:
    """从 OneBot 消息段解析出的结构化信息。"""

    plain_text: str
    reply_to_message_id: str | None
    is_at_me: bool
    is_at_all: bool
    segment_types: tuple[str, ...]
    has_at_all_text: bool = False
    """正文里有字面的「@全体成员」而不是真正的 @：多半是从别的群转发 / 复制过来的通知。"""


@dataclass(frozen=True, slots=True)
class DiscussionLine:
    """候选之后群内的一条讨论发言；发言人只用代称，不带 QQ 号。"""

    raw_message_id: int
    speaker: str
    sent_at: int
    text: str


@dataclass(frozen=True, slots=True)
class RelatedItem:
    """候选可能在补充或修改的已有事务，随候选一起交给模型判断。"""

    item_id: int
    title: str
    summary: str
    start_at: int | None
    deadline_at: int | None
    location: str | None


@dataclass(slots=True)
class Candidate:
    """聚合后的待判断候选：同群同发送者在时间窗内的连续消息。"""

    group_id: int
    sender_id: int
    raw_message_ids: list[int]
    text: str
    first_sent_at: int
    last_sent_at: int
    is_direct: bool
    is_at_me: bool
    group_note: str = ""
    reply_text: str = ""
    reply_to_message_id: str | None = None
    """候选首条消息回复的消息 id。"""
    related_item: RelatedItem | None = None
    discussion: list[DiscussionLine] = field(default_factory=list)
    """同群其他人（以及发起人未被并入的发言）在这段对话里的讨论，可能修改了原通知。"""
    extra: dict[str, str] = field(default_factory=dict)
