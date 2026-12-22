"""item_source 按消息的索引（迁移 c1f6a9e3d724）：可升、可降、可再升，不动已有数据。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑。
"""

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.test_multi_qq_migration import _add_message
from tests.test_multi_user_migration import _execute, _migrate, _rows, migration_db  # noqa: F401 -- 复用夹具
from tests.test_slot_migration import NOW_MILLIS, _owner_id

PREVIOUS_REVISION = "b8d2f4a6c917"
INDEX_REVISION = "c1f6a9e3d724"
MESSAGE_INDEX = "idx_item_source_message"
SOURCES_SQL = "SELECT item_id, raw_message_id, gmt_create FROM item_source ORDER BY item_id"


async def _source_indexes(engine: AsyncEngine) -> dict[str, list[str]]:
    async with engine.connect() as connection:
        indexes = await connection.run_sync(lambda sync_connection: inspect(sync_connection).get_indexes("item_source"))
    return {index["name"]: index["column_names"] for index in indexes}


async def _seed(engine: AsyncEngine) -> None:
    owner_id = await _owner_id(engine)
    await _add_message(engine, owner_id, "a")
    await _execute(
        engine,
        "INSERT INTO notice_item (user_id, title, summary, category, reason, is_relevant, is_direct, confidence,"
        " urgency, status, fingerprint, source_text, group_id, reschedule_count, gmt_create, gmt_modified)"
        " VALUES (:user, '班会', '', 'meeting', '', :yes, :no, 0.9, 'digest', 'pending', 'fp', '', 1, 0, :now, :now)",
        {"user": owner_id, "yes": True, "no": False, "now": NOW_MILLIS},
    )
    await _execute(
        engine,
        "INSERT INTO item_source (item_id, raw_message_id, gmt_create)"
        " SELECT i.id, m.id, :now FROM notice_item i CROSS JOIN raw_message m",
        {"now": NOW_MILLIS},
    )


async def test_message_index_upgrade_downgrade_upgrade(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    await _seed(engine)
    sources = await _rows(engine, SOURCES_SQL)
    assert len(sources) == 1 and await _source_indexes(engine) == {}
    for _ in range(2):
        await _migrate(url, INDEX_REVISION)
        assert await _source_indexes(engine) == {MESSAGE_INDEX: ["raw_message_id"]}
        assert await _rows(engine, SOURCES_SQL) == sources
        await _migrate(url, PREVIOUS_REVISION, down=True)
        assert await _source_indexes(engine) == {}
        assert await _rows(engine, SOURCES_SQL) == sources
