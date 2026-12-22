"""user_profile 表数据访问（按用户隔离）。没有行等同于空画像。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import UserProfile
from note_cue.model.schemas import ProfileConfig


@wrap_dao_errors
async def get_profile(session: AsyncSession, user_id: int) -> UserProfile | None:
    """该用户的画像行；没有返回 None。"""
    return await session.scalar(select(UserProfile).where(UserProfile.user_id == user_id))


@wrap_dao_errors
async def upsert_profile(session: AsyncSession, user_id: int, profile: ProfileConfig, now: int) -> None:
    """新增或覆盖该用户的画像（调用方负责提交；条目已由 ``ProfileConfig`` 校验数量与长度）。"""
    fields = {
        "identity": list(profile.identity),
        "roles": list(profile.roles),
        "interests": list(profile.interests),
        "ignore_topics": list(profile.ignore_topics),
        "alert_keywords": list(profile.alert_keywords),
    }
    insert = upsert_insert(session, UserProfile)
    statement = insert.values(user_id=user_id, gmt_create=now, gmt_modified=now, **fields).on_conflict_do_update(
        index_elements=[UserProfile.user_id], set_={**fields, "gmt_modified": now}
    )
    await session.execute(statement)


@wrap_dao_errors
async def insert_if_absent(session: AsyncSession, user_id: int, profile: ProfileConfig, now: int) -> bool:
    """该用户还没有画像时插入（启动时导入 ``profile.yaml`` 用）；已有的不覆盖（调用方负责提交）。

    Returns:
        是否插入了。
    """
    statement = (
        upsert_insert(session, UserProfile)
        .values(
            user_id=user_id,
            identity=list(profile.identity),
            roles=list(profile.roles),
            interests=list(profile.interests),
            ignore_topics=list(profile.ignore_topics),
            alert_keywords=list(profile.alert_keywords),
            gmt_create=now,
            gmt_modified=now,
        )
        .on_conflict_do_nothing(index_elements=[UserProfile.user_id])
        .returning(UserProfile.user_id)
    )
    return (await session.execute(statement)).scalar_one_or_none() is not None
