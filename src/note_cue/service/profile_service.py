"""按用户的个人画像：判断时写进 system prompt。没有保存过的用户画像为空。"""

import logging
from collections.abc import Mapping

from note_cue.clock import now_millis
from note_cue.dao import profile_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import UserProfile
from note_cue.model.schemas import ProfileConfig

logger = logging.getLogger(__name__)

PROFILE_FIELDS = ("identity", "roles", "interests", "ignore_topics", "alert_keywords")
"""画像的五个字段，设置页表单字段同名。"""


def split_profile_lines(text: str) -> list[str]:
    """把多行文本拆成画像条目：每行一项，去掉首尾空白、空行与重复项，保持原有顺序。"""
    seen: set[str] = set()
    entries: list[str] = []
    for line in text.splitlines():
        entry = line.strip()
        if entry and entry not in seen:
            seen.add(entry)
            entries.append(entry)
    return entries


def profile_from_text(fields: Mapping[str, str]) -> ProfileConfig:
    """由设置页的五个多行文本框构造画像。

    Args:
        fields: 字段名（见 ``PROFILE_FIELDS``）到多行文本的映射，缺的字段按空处理。

    Raises:
        pydantic.ValidationError: 条数或单项长度超过上限。
    """
    return ProfileConfig(**{name: split_profile_lines(fields.get(name, "")) for name in PROFILE_FIELDS})


def profile_to_text(profile: ProfileConfig) -> dict[str, str]:
    """画像转成设置页文本框里的内容：每项一行。"""
    return {name: "\n".join(getattr(profile, name)) for name in PROFILE_FIELDS}


def profile_from_row(row: UserProfile | None) -> ProfileConfig:
    """把 ``user_profile`` 行转成 ``ProfileConfig``；没有行返回空画像。"""
    if row is None:
        return ProfileConfig()
    return ProfileConfig(
        identity=list(row.identity),
        roles=list(row.roles),
        interests=list(row.interests),
        ignore_topics=list(row.ignore_topics),
        alert_keywords=list(row.alert_keywords),
    )


class ProfileService:
    """画像服务（单例）。每次读库，保存后下一次判断即用新画像。"""

    def __init__(self, session_factory: SessionFactory) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
        """
        self._session_factory = session_factory

    async def get_profile(self, user_id: int) -> ProfileConfig:
        """该用户的画像；没保存过返回空画像。"""
        async with self._session_factory() as session:
            return profile_from_row(await profile_dao.get_profile(session, user_id))

    async def update_profile(self, user_id: int, profile: ProfileConfig) -> None:
        """覆盖保存该用户的画像（条目数量与长度已由 ``ProfileConfig`` 校验）。"""
        async with self._session_factory() as session:
            await profile_dao.upsert_profile(session, user_id, profile, now_millis())
            await session.commit()
        # 画像内容是个人信息，只记录谁改了
        logger.info("profile updated, user_id=%s", user_id)
