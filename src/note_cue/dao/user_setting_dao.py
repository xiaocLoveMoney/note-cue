"""user_setting 表数据访问：个人设置（按用户隔离），与 ``app_setting_dao`` 同形。"""

from collections.abc import Collection

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import UserSetting


@wrap_dao_errors
async def get_value(session: AsyncSession, user_id: int, key: str) -> str | None:
    """读取该用户的一个设置项；不存在返回 None。"""
    statement = select(UserSetting.value).where(UserSetting.user_id == user_id, UserSetting.key == key)
    return await session.scalar(statement)


@wrap_dao_errors
async def upsert_value(session: AsyncSession, user_id: int, key: str, value: str, now: int) -> None:
    """新增或更新该用户的一个设置项，一条 upsert 完成（调用方负责提交）。"""
    insert = upsert_insert(session, UserSetting)
    statement = insert.values(
        user_id=user_id, key=key, value=value, gmt_create=now, gmt_modified=now
    ).on_conflict_do_update(
        index_elements=[UserSetting.user_id, UserSetting.key],
        set_={"value": insert.excluded.value, "gmt_modified": now},
    )
    await session.execute(statement)


@wrap_dao_errors
async def list_values(session: AsyncSession, user_id: int, keys: Collection[str] | None = None) -> dict[str, str]:
    """读取该用户设置项的键和值（不取其余列）。

    Args:
        keys: 只读这些键；None 表示全部。邮件模板最长 64 KB、密钥是密文，只需要外观偏好时不要读全部。
    """
    statement = select(UserSetting.key, UserSetting.value).where(UserSetting.user_id == user_id)
    if keys is not None:
        statement = statement.where(UserSetting.key.in_(sorted(keys)))
    result = await session.execute(statement)
    return {key: value for key, value in result}


@wrap_dao_errors
async def delete_values(session: AsyncSession, user_id: int, keys: Collection[str]) -> None:
    """删除该用户的这些设置项（调用方负责提交）。"""
    if not keys:
        return
    statement = delete(UserSetting).where(UserSetting.user_id == user_id, UserSetting.key.in_(sorted(keys)))
    await session.execute(statement)
