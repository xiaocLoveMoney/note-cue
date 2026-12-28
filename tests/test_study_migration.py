"""学习平台的迁移：来源按有没有来源群回填；降级丢弃平台账号与作业，事务保留，「已完成」改为已过期。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑，开始前清空 public schema。
"""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.test_item_state_migration import CREATED_AT, GROUP_ID, MODIFIED_AT, STATUSES, _owner_id, _rows, _seed_items
from tests.test_migration_round_trip import _migrate, _schema_diff, _table_names, empty_db

__all__ = ["empty_db"]

PREVIOUS_REVISION = "d7b4e8f1c203"
STUDY_REVISION = "a5c8d2e7f914"
HEAD_REVISION = "head"
STUDY_TABLES = frozenset({"study_account", "study_task"})
MANUAL_TITLE = "手动新建的"
INSERT_ACCOUNT = text(
    "INSERT INTO study_account (user_id, platform, state, state_changed_at, bound_at, gmt_create, gmt_modified)"
    " VALUES (:user_id, 'chaoxing', 'ok', :now, :now, :now, :now)"
)
INSERT_TASK = text(
    "INSERT INTO study_task (user_id, platform, external_key, course_key, course_name, title, state, item_id,"
    " gmt_create, gmt_modified) VALUES (:user_id, 'chaoxing', :key, 'c', '课程', '作业', 'todo', :item_id, :now, :now)"
)
SELECT_ITEMS = "SELECT title, status, group_id, gmt_create, gmt_modified FROM notice_item"


async def _seed_previous(engine: AsyncEngine) -> int:
    user_id = await _owner_id(engine)
    await _seed_items(engine, user_id, {status: status for status in STATUSES}, GROUP_ID)
    await _seed_items(engine, user_id, {MANUAL_TITLE: "confirmed"}, None)
    return user_id


async def test_origin_is_backfilled_and_items_survive_round_trip(empty_db: tuple[str, AsyncEngine]) -> None:
    url, engine = empty_db
    await _migrate(url, PREVIOUS_REVISION)
    user_id = await _seed_previous(engine)
    before = await _rows(engine, SELECT_ITEMS)

    await _migrate(url, STUDY_REVISION)
    assert await _rows(engine, SELECT_ITEMS) == before
    origins = dict(await _rows(engine, "SELECT title, origin FROM notice_item"))
    assert origins == {**dict.fromkeys(STATUSES, "group"), MANUAL_TITLE: "manual"}
    # 不写来源的旧写法按群消息算
    await _seed_items(engine, user_id, {"新来的": "pending"}, GROUP_ID)
    assert (await _rows(engine, "SELECT origin FROM notice_item WHERE title = '新来的'")) == [("group",)]

    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE notice_item SET status = 'done', origin = 'chaoxing' WHERE group_id IS NULL")
        )
        await connection.execute(INSERT_ACCOUNT, {"user_id": user_id, "now": CREATED_AT})
        await connection.execute(INSERT_TASK, {"user_id": user_id, "key": "k", "item_id": None, "now": CREATED_AT})
    await _migrate(url, PREVIOUS_REVISION, down=True)
    assert STUDY_TABLES.isdisjoint(await _table_names(engine))
    # 旧版本不认识「已完成」，改为已过期；其余一字不动
    after = {row[0]: row[1:] for row in await _rows(engine, SELECT_ITEMS)}
    assert after.pop("新来的")[0] == "pending"
    expected = {row[0]: row[1:] for row in before}
    assert after == {**expected, MANUAL_TITLE: ("expired", None, CREATED_AT, MODIFIED_AT)}

    await _migrate(url, HEAD_REVISION)
    assert await _table_names(engine) >= STUDY_TABLES
    assert await _schema_diff(engine) == []


async def test_constraints_and_cascades(empty_db: tuple[str, AsyncEngine]) -> None:
    """同一平台只能绑一次、作业键不重复；删事务只断开关联，删账号连作业一起删。"""
    url, engine = empty_db
    await _migrate(url, PREVIOUS_REVISION)
    user_id = await _seed_previous(engine)
    await _migrate(url, HEAD_REVISION)
    ((item_id,),) = await _rows(engine, "SELECT id FROM notice_item WHERE group_id IS NULL")
    account = {"user_id": user_id, "now": CREATED_AT}
    task = {**account, "key": "k", "item_id": item_id}
    async with engine.begin() as connection:
        await connection.execute(INSERT_ACCOUNT, account)
        await connection.execute(INSERT_TASK, task)
    for statement, values in ((INSERT_ACCOUNT, account), (INSERT_TASK, task)):
        with pytest.raises(IntegrityError):
            async with engine.begin() as connection:
                await connection.execute(statement, values)
    async with engine.begin() as connection:
        await connection.execute(text("DELETE FROM notice_item WHERE id = :id"), {"id": item_id})
    assert await _rows(engine, "SELECT external_key, item_id FROM study_task") == [("k", None)]
    async with engine.begin() as connection:
        await connection.execute(text("DELETE FROM app_user WHERE id = :id"), {"id": user_id})
    assert await _rows(engine, "SELECT id FROM study_account UNION ALL SELECT id FROM study_task") == []
