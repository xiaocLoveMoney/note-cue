"""app_setting 表数据访问：系统设置（全站共用，不带 ``user_id``）。个人设置见 ``user_setting_dao``。"""

from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.dao.dialect import upsert_insert
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import AppSetting


@wrap_dao_errors
async def get_value(session: AsyncSession, key: str) -> str | None:
    """读取一个系统设置项；不存在返回 None。"""
    return await session.scalar(select(AppSetting.value).where(AppSetting.key == key))


@wrap_dao_errors
async def upsert_value(session: AsyncSession, key: str, value: str, now: int) -> None:
    """新增或更新一个系统设置项，一条 upsert 完成，并发写不会撞主键（调用方负责提交）。"""
    insert = upsert_insert(session, AppSetting)
    statement = insert.values(key=key, value=value, gmt_create=now, gmt_modified=now).on_conflict_do_update(
        index_elements=[AppSetting.key], set_={"value": insert.excluded.value, "gmt_modified": now}
    )
    await session.execute(statement)


async def get_initial_owner_id(session: AsyncSession) -> int | None:
    """初始 owner 的用户 id；还没记录或库里的值不是整数时返回 None。

    Raises:
        DAOError: 读库失败。
    """
    value = await get_value(session, SystemSettingKey.INITIAL_OWNER_ID)
    if value is None or not value.isdecimal():
        return None
    return int(value)


@wrap_dao_errors
async def insert_if_absent(session: AsyncSession, key: str, value: str, now: int) -> None:
    """只在该键不存在时写入，已有的值不覆盖（调用方负责提交）。"""
    insert = upsert_insert(session, AppSetting)
    await session.execute(
        insert.values(key=key, value=value, gmt_create=now, gmt_modified=now).on_conflict_do_nothing(
            index_elements=[AppSetting.key]
        )
    )


@wrap_dao_errors
async def list_values(session: AsyncSession, keys: Collection[str] | None = None) -> dict[str, str]:
    """读取系统设置项的键和值（不取其余列）。

    Args:
        keys: 只读这些键；None 表示全部。
    """
    statement = select(AppSetting.key, AppSetting.value)
    if keys is not None:
        statement = statement.where(AppSetting.key.in_(sorted(keys)))
    result = await session.execute(statement)
    return {key: value for key, value in result}
