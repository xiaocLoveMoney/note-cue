"""多 QQ 迁移 a3c7e5d91b48：带数据升级、降级、再升级；有人占着多个槽位时拒绝降级。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑。
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.test_multi_user_migration import _execute, _migrate, _rows, _tables, migration_db  # noqa: F401 -- 复用夹具
from tests.test_slot_migration import NOW_MILLIS, SECOND_USER_ID, _owner_id, _transfer_owner

PREVIOUS_REVISION = "f4d2b8a7c130"
MULTI_QQ_REVISION = "a3c7e5d91b48"
NEW_TABLES = {"user_qq", "user_qq_group", "raw_message_qq"}
CURSOR_SQL = "SELECT user_id, group_id, last_message_seq, last_notice_at FROM sync_cursor ORDER BY user_id, group_id"
PROGRESS_SQL = (
    "SELECT q.user_id, q.seq, g.group_id, g.is_joined, g.last_message_seq, g.last_notice_at"
    " FROM user_qq_group g JOIN user_qq q ON q.id = g.user_qq_id ORDER BY q.user_id, q.seq, g.group_id"
)
SYNCED_GROUP, UNSYNCED_GROUP, LEFT_GROUP = 101, 102, 103
OLDER_SEQ, NEWER_SEQ = 40, 90


async def _add_group(engine: AsyncEngine, user_id: int, group_id: int) -> None:
    await _execute(
        engine,
        "INSERT INTO group_info (user_id, group_id, name, note, tier, gmt_create, gmt_modified)"
        " VALUES (:user, :group, '', '', 'full', :now, :now)",
        {"user": user_id, "group": group_id, "now": NOW_MILLIS},
    )


async def _add_cursor(engine: AsyncEngine, user_id: int, group_id: int, seq: int) -> None:
    await _execute(
        engine,
        "INSERT INTO sync_cursor (user_id, group_id, last_message_seq, last_notice_at, gmt_modified)"
        " VALUES (:user, :group, :seq, :now, :now)",
        {"user": user_id, "group": group_id, "seq": seq, "now": NOW_MILLIS},
    )


async def _add_message(engine: AsyncEngine, user_id: int, message_id: str) -> None:
    await _execute(
        engine,
        "INSERT INTO raw_message (user_id, group_id, message_id, sender_id, sender_name, sent_at, segments, plain_text,"
        " is_at_me, is_at_all, is_announcement, prefilter_result, is_processed, gmt_create, gmt_modified)"
        " VALUES (:user, :group, :message, 1, '', :now, '[]', '', :no, :no, :no, 'candidate', :no, :now, :now)",
        {"user": user_id, "group": SYNCED_GROUP, "message": message_id, "no": False, "now": NOW_MILLIS},
    )


async def _seed(engine: AsyncEngine) -> int:
    """初始 owner 占着 0 号槽位，有群、游标与消息；另一个账号没有槽位，只有一条消息。返回前者的 id。"""
    owner_id = await _owner_id(engine)
    await _transfer_owner(engine)
    await _add_group(engine, owner_id, SYNCED_GROUP)
    await _add_group(engine, owner_id, UNSYNCED_GROUP)
    await _add_cursor(engine, owner_id, SYNCED_GROUP, NEWER_SEQ)
    # 群档案已经不在、只剩游标的群
    await _add_cursor(engine, owner_id, LEFT_GROUP, OLDER_SEQ)
    for user_id, message_id in ((owner_id, "a"), (owner_id, "b"), (SECOND_USER_ID, "a")):
        await _add_message(engine, user_id, message_id)
    return owner_id


async def test_upgrade_moves_everything_to_the_first_qq(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    owner_id = await _seed(engine)
    cursors = await _rows(engine, CURSOR_SQL)

    for _ in range(2):
        await _migrate(url, MULTI_QQ_REVISION)
        accounts = await _rows(engine, "SELECT user_id, seq, self_id, label FROM user_qq ORDER BY user_id")
        assert accounts == [(owner_id, 1, None, None), (SECOND_USER_ID, 1, None, None)]
        assert await _rows(engine, PROGRESS_SQL) == [
            (owner_id, 1, SYNCED_GROUP, True, NEWER_SEQ, NOW_MILLIS),
            (owner_id, 1, UNSYNCED_GROUP, True, 0, 0),
            (owner_id, 1, LEFT_GROUP, True, OLDER_SEQ, NOW_MILLIS),
        ]
        slots = await _rows(
            engine,
            "SELECT s.user_id, s.ordinal, q.user_id, s.is_token_sync_pending"
            " FROM qq_slot s JOIN user_qq q ON q.id = s.user_qq_id",
        )
        assert slots == [(owner_id, 1, owner_id, False)]
        sources = await _rows(
            engine,
            "SELECT m.user_id, m.message_id, q.user_id FROM raw_message m"
            " JOIN raw_message_qq s ON s.raw_message_id = m.id JOIN user_qq q ON q.id = s.user_qq_id"
            " ORDER BY m.user_id, m.message_id",
        )
        assert sources == [(owner_id, "a", owner_id), (owner_id, "b", owner_id), (SECOND_USER_ID, "a", SECOND_USER_ID)]
        assert "sync_cursor" not in await _tables(engine)

        await _migrate(url, PREVIOUS_REVISION, down=True)
        assert not await _tables(engine) & NEW_TABLES
        # 从来没同步过的群不留游标，与升级之前一样
        assert await _rows(engine, CURSOR_SQL) == cursors


async def test_downgrade_keeps_the_oldest_progress(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, MULTI_QQ_REVISION)
    owner_id = await _owner_id(engine)
    await _execute(
        engine,
        "INSERT INTO user_qq (user_id, seq, gmt_create, gmt_modified)"
        " VALUES (:user, 2, :now, :now), (:user, 3, :now, :now)",
        {"user": owner_id, "now": NOW_MILLIS},
    )
    accounts = dict(await _rows(engine, "SELECT seq, id FROM user_qq"))
    assert set(accounts) == {1, 2, 3}
    for seq, progress in ((1, NEWER_SEQ), (2, OLDER_SEQ), (3, 0)):
        await _execute(
            engine,
            "INSERT INTO user_qq_group (user_qq_id, group_id, is_joined, last_message_seq, last_notice_at,"
            " gmt_modified) VALUES (:qq, :group, :yes, :seq, 0, :now)",
            {"qq": accounts[seq], "group": SYNCED_GROUP, "yes": True, "seq": progress, "now": NOW_MILLIS},
        )
    await _migrate(url, PREVIOUS_REVISION, down=True)
    assert await _rows(engine, CURSOR_SQL) == [(owner_id, SYNCED_GROUP, OLDER_SEQ, 0)]


async def test_downgrade_is_refused_while_someone_has_two_slots(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, MULTI_QQ_REVISION)
    owner_id = await _owner_id(engine)
    await _execute(
        engine,
        "INSERT INTO qq_slot (id, service_name, webui_url, onebot_ws_url, data_dir, has_egress, is_reclaimable, state,"
        " fault_step, user_id, ordinal, webui_password_origin, rejected_stored_fingerprint, rejected_file_fingerprint,"
        " is_proxy_sync_pending, gmt_create, gmt_modified)"
        " VALUES (1, 'slot1-llbot', '', '', '', :no, :yes, 'assigned', '', :user, 2, '', '', '', :no, :now, :now)",
        {"user": owner_id, "yes": True, "no": False, "now": NOW_MILLIS},
    )
    with pytest.raises(RuntimeError, match="请先释放"):
        await _migrate(url, PREVIOUS_REVISION, down=True)
    assert await _tables(engine) >= NEW_TABLES

    await _execute(engine, "UPDATE qq_slot SET user_id = NULL, ordinal = NULL WHERE id = 1")
    await _migrate(url, PREVIOUS_REVISION, down=True)
    assert not await _tables(engine) & NEW_TABLES
