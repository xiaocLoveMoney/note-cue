"""多用户迁移 c5e8a1d4f7b2：带数据升级（回填 owner、搬设置、按用户唯一）、降级（只留 owner 的数据）、再升级。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑，开始前清空 public schema。
"""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.dao.database import create_engine
from note_cue.model.orm import new_account_key
from tests.fakes import test_database_url as resolve_test_database_url
from tests.test_notification_index_migration import _config

PREVIOUS_REVISION = "e6b1c4d8f203"
"""单用户版（main）的最后一个版本。"""
MULTI_USER_REVISION = "c5e8a1d4f7b2"
NOW_MILLIS = 1_766_000_000_000
GROUP_ID = 900000001
OTHER_GROUP_ID = 900000002
MESSAGE_ID = "1"
SENDER_ID = 700000001
DEDUP_KEY = "immediate:1:0:bark"
DAY = "2026-12-21"
MAIL_TO = "me@example.com"
PERSONAL_KEY = "mail_to"
SESSION_VERSION_KEY = "session_version"
SYSTEM_KEY = "llbot_webui_password_origin"
OWNER_USERNAME = "owner"
OWNER_EMAIL = "owner@localhost.invalid"
OTHER_USERNAME = "second"
TENANT_TABLES = (
    "group_info",
    "sync_cursor",
    "raw_message",
    "notice_item",
    "feedback",
    "llm_usage",
    "notification_log",
    "bulk_batch",
)
NEW_TABLES = ("app_user", "invite_code", "auth_token", "audit_log", "user_setting", "user_profile", "announcement")
POSTGRES_PREFIX = "postgresql"


@pytest.fixture
async def migration_db(tmp_path: Path) -> AsyncIterator[tuple[str, AsyncEngine]]:
    url = resolve_test_database_url(tmp_path)
    engine = create_engine(url)
    if url.startswith(POSTGRES_PREFIX):
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    try:
        yield url, engine
    finally:
        await engine.dispose()


async def _migrate(url: str, revision: str, *, down: bool = False) -> None:
    action = command.downgrade if down else command.upgrade
    await asyncio.to_thread(action, _config(url), revision)


async def _execute(engine: AsyncEngine, sql: str, params: dict[str, Any] | list[dict[str, Any]] | None = None) -> None:
    async with engine.begin() as connection:
        await connection.execute(text(sql), params or {})


async def _rows(engine: AsyncEngine, sql: str, params: dict[str, Any] | None = None) -> list[tuple]:
    async with engine.connect() as connection:
        return [tuple(row) for row in (await connection.execute(text(sql), params or {})).all()]


async def _tables(engine: AsyncEngine) -> set[str]:
    def names(sync_connection) -> set[str]:
        from sqlalchemy import inspect

        return set(inspect(sync_connection).get_table_names())

    async with engine.connect() as connection:
        return await connection.run_sync(names)


async def _columns(engine: AsyncEngine, table: str) -> set[str]:
    def names(sync_connection) -> set[str]:
        from sqlalchemy import inspect

        return {column["name"] for column in inspect(sync_connection).get_columns(table)}

    async with engine.connect() as connection:
        return await connection.run_sync(names)


async def _seed_single_user(engine: AsyncEngine) -> None:
    """旧版本（单用户）下的数据：每张业务表一行，外加个人与系统设置。"""
    now = {"now": NOW_MILLIS}
    await _execute(
        engine,
        "INSERT INTO group_info (group_id, name, note, tier, gmt_create, gmt_modified)"
        " VALUES (:group_id, '班群', '', 'full', :now, :now)",
        {"group_id": GROUP_ID, **now},
    )
    await _execute(
        engine,
        "INSERT INTO sync_cursor (group_id, last_message_seq, last_notice_at, gmt_modified)"
        " VALUES (:group_id, 5, 0, :now)",
        {"group_id": GROUP_ID, **now},
    )
    await _execute(
        engine,
        "INSERT INTO raw_message (group_id, message_id, sender_id, sender_name, sent_at, segments, plain_text,"
        " is_at_me, is_at_all, is_announcement, prefilter_result, is_processed, llm_request_failures,"
        " gmt_create, gmt_modified) VALUES (:group_id, :message_id, :sender, '', :now, :segments, '原文',"
        " :no, :no, :no, 'direct', :no, 0, :now, :now)",
        {
            "group_id": GROUP_ID,
            "message_id": MESSAGE_ID,
            "sender": SENDER_ID,
            "segments": json.dumps([]),
            "no": False,
            **now,
        },
    )
    await _execute(
        engine,
        "INSERT INTO notice_item (title, summary, category, reason, is_relevant, is_direct, confidence, urgency,"
        " status, fingerprint, source_text, group_id, reschedule_count, gmt_create, gmt_modified)"
        " VALUES ('班会', '', 'meeting', '', :yes, :no, 0.9, 'digest', 'pending', 'fp', '原文', :group_id, 0,"
        " :now, :now)",
        {"group_id": GROUP_ID, "yes": True, "no": False, **now},
    )
    await _execute(
        engine,
        "INSERT INTO feedback (item_id, verdict, source_text, expected, gmt_create)"
        " VALUES (1, 'relevant', '', :expected, :now)",
        {"expected": json.dumps({}), **now},
    )
    await _execute(
        engine,
        "INSERT INTO bulk_batch (verdict, changed_count, remaining_count, restored_count, gmt_create, gmt_modified)"
        " VALUES ('relevant', 1, 0, 0, :now, :now)",
        now,
    )
    await _execute(
        engine,
        "INSERT INTO bulk_batch_item (batch_id, item_id, previous_status, previous_is_relevant, applied_status,"
        " applied_is_relevant, applied_modified, feedback_id)"
        " VALUES (1, 1, 'pending', :yes, 'confirmed', :yes, :now, 1)",
        {"yes": True, **now},
    )
    await _execute(
        engine,
        "INSERT INTO llm_usage (day, model, cache_hit_tokens, cache_miss_tokens, completion_tokens, cost_micro_usd,"
        " is_success, gmt_create) VALUES (:day, 'm', 0, 0, 0, 10, :yes, :now)",
        {"day": DAY, "yes": True, **now},
    )
    await _execute(
        engine,
        "INSERT INTO notification_log (dedup_key, item_id, channel, kind, result, error, attempts, gmt_create,"
        " gmt_modified) VALUES (:key, 1, 'bark', 'immediate', 'sent', '', 1, :now, :now)",
        {"key": DEDUP_KEY, **now},
    )
    await _execute(
        engine,
        "INSERT INTO app_setting (key, value, gmt_create, gmt_modified) VALUES (:key, :value, :now, :now)",
        [
            {"key": PERSONAL_KEY, "value": MAIL_TO, **now},
            {"key": SESSION_VERSION_KEY, "value": "3", **now},
            {"key": SYSTEM_KEY, "value": "file", **now},
        ],
    )


async def _insert_second_user(engine: AsyncEngine) -> int:
    await _execute(
        engine,
        "INSERT INTO app_user (username, email, nickname, password_hash, role, status, is_email_verified,"
        " must_change_password, session_version, account_key, recovery_code_hashes, gmt_create, gmt_modified)"
        " VALUES (:name, :email, '', '', 'user', 'active', :no, :no, 1, :key, :codes, :now, :now)",
        {
            "key": new_account_key(),
            "name": OTHER_USERNAME,
            "email": "second@example.com",
            "no": False,
            "codes": json.dumps([]),
            "now": NOW_MILLIS,
        },
    )
    rows = await _rows(engine, "SELECT id FROM app_user WHERE username = :name", {"name": OTHER_USERNAME})
    return int(rows[0][0])


async def _seed_second_user(engine: AsyncEngine, user_id: int) -> None:
    """第二个用户在同一个群号、消息号、去重键上的数据：升级后按用户唯一，必须能插入。"""
    params = {"uid": user_id, "group_id": GROUP_ID, "now": NOW_MILLIS}
    await _execute(
        engine,
        "INSERT INTO group_info (user_id, group_id, name, note, tier, gmt_create, gmt_modified)"
        " VALUES (:uid, :group_id, '', '', 'full', :now, :now)",
        params,
    )
    await _execute(
        engine,
        "INSERT INTO raw_message (user_id, group_id, message_id, sender_id, sender_name, sent_at, segments,"
        " plain_text, is_at_me, is_at_all, is_announcement, prefilter_result, is_processed, llm_request_failures,"
        " gmt_create, gmt_modified) VALUES (:uid, :group_id, :message_id, :sender, '', :now, :segments, '',"
        " :no, :no, :no, 'direct', :no, 0, :now, :now)",
        {**params, "message_id": MESSAGE_ID, "sender": SENDER_ID, "segments": json.dumps([]), "no": False},
    )
    await _execute(
        engine,
        "INSERT INTO notification_log (user_id, dedup_key, channel, kind, result, error, attempts, gmt_create,"
        " gmt_modified) VALUES (:uid, :key, 'bark', 'immediate', 'sent', '', 1, :now, :now)",
        {**params, "key": DEDUP_KEY},
    )
    await _execute(
        engine,
        "INSERT INTO notice_item (user_id, title, summary, category, reason, is_relevant, is_direct, confidence,"
        " urgency, status, fingerprint, source_text, group_id, reschedule_count, gmt_create, gmt_modified)"
        " VALUES (:uid, '别人的', '', 'meeting', '', :yes, :no, 0.9, 'digest', 'pending', 'fp', '', :group_id, 0,"
        " :now, :now)",
        {**params, "yes": True, "no": False},
    )
    await _execute(
        engine,
        "INSERT INTO bulk_batch (user_id, verdict, changed_count, remaining_count, restored_count, gmt_create,"
        " gmt_modified) VALUES (:uid, 'relevant', 1, 0, 0, :now, :now)",
        params,
    )
    await _execute(
        engine,
        "INSERT INTO bulk_batch_item (batch_id, item_id, previous_status, previous_is_relevant, applied_status,"
        " applied_is_relevant, applied_modified) SELECT b.id, i.id, 'pending', :yes, 'confirmed', :yes, :now"
        " FROM bulk_batch b JOIN notice_item i ON i.user_id = b.user_id WHERE b.user_id = :uid",
        {"uid": user_id, "yes": True, "now": NOW_MILLIS},
    )
    await _execute(
        engine,
        "INSERT INTO user_setting (user_id, key, value, gmt_create, gmt_modified)"
        " VALUES (:uid, :key, 'other@example.com', :now, :now)",
        {**params, "key": PERSONAL_KEY},
    )


async def test_multi_user_migration_roundtrip(migration_db: tuple[str, AsyncEngine]) -> None:
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    await _seed_single_user(engine)

    await _migrate(url, MULTI_USER_REVISION)
    assert set(NEW_TABLES) <= await _tables(engine)
    owners = await _rows(
        engine, "SELECT id, username, email, password_hash, role, status, must_change_password FROM app_user"
    )
    assert len(owners) == 1
    owner_id, username, email, password_hash, role, status, must_change = owners[0]
    assert (username, email, password_hash, role, status) == (OWNER_USERNAME, OWNER_EMAIL, "", "owner", "active")
    assert bool(must_change)
    for table in TENANT_TABLES:
        assert await _rows(engine, f"SELECT DISTINCT user_id FROM {table}") == [(owner_id,)], table  # noqa: S608
    assert await _rows(engine, "SELECT user_id, key, value FROM user_setting") == [(owner_id, PERSONAL_KEY, MAIL_TO)]
    assert await _rows(engine, "SELECT key FROM app_setting") == [(SYSTEM_KEY,)]

    # 改表会重建 SQLite 的表，批次明细与它引用的反馈不能因此丢失
    assert await _rows(engine, "SELECT batch_id, item_id, feedback_id FROM bulk_batch_item") == [(1, 1, 1)]

    other_id = await _insert_second_user(engine)
    await _seed_second_user(engine, other_id)
    assert await _rows(engine, "SELECT COUNT(*) FROM bulk_batch_item") == [(2,)]
    counts = await _rows(engine, "SELECT user_id, COUNT(*) FROM raw_message GROUP BY user_id ORDER BY user_id")
    assert counts == [(owner_id, 1), (other_id, 1)]
    # 同一用户内仍然唯一
    with pytest.raises(Exception, match="(?i)unique|duplicate"):
        await _seed_second_user(engine, other_id)

    await _migrate(url, PREVIOUS_REVISION, down=True)
    tables = await _tables(engine)
    assert not set(NEW_TABLES) & tables
    for table in TENANT_TABLES:
        assert "user_id" not in await _columns(engine, table), table
    # 只留 owner 的数据；个人设置搬回 app_setting
    assert await _rows(engine, "SELECT COUNT(*) FROM raw_message") == [(1,)]
    assert await _rows(engine, "SELECT COUNT(*) FROM group_info") == [(1,)]
    assert await _rows(engine, "SELECT COUNT(*) FROM notification_log") == [(1,)]
    assert await _rows(engine, "SELECT COUNT(*) FROM feedback") == [(1,)]
    assert await _rows(engine, "SELECT COUNT(*) FROM bulk_batch") == [(1,)]
    assert await _rows(engine, "SELECT batch_id, item_id, feedback_id FROM bulk_batch_item") == [(1, 1, 1)]
    settings = dict(await _rows(engine, "SELECT key, value FROM app_setting"))
    assert settings[PERSONAL_KEY] == MAIL_TO and SYSTEM_KEY in settings
    # 降级后旧版本的唯一约束恢复
    with pytest.raises(Exception, match="(?i)unique|duplicate"):
        await _execute(
            engine,
            "INSERT INTO group_info (group_id, name, note, tier, gmt_create, gmt_modified)"
            " VALUES (:group_id, '', '', 'full', :now, :now)",
            {"group_id": GROUP_ID, "now": NOW_MILLIS},
        )

    # 再升级一次：降级后的库能再次升级，数据仍归 owner
    await _execute(
        engine,
        "INSERT INTO group_info (group_id, name, note, tier, gmt_create, gmt_modified)"
        " VALUES (:group_id, '', '', 'full', :now, :now)",
        {"group_id": OTHER_GROUP_ID, "now": NOW_MILLIS},
    )
    await _migrate(url, MULTI_USER_REVISION)
    regrown = await _rows(engine, "SELECT DISTINCT user_id FROM group_info")
    owner_after = await _rows(engine, "SELECT id FROM app_user")
    assert regrown == owner_after and len(owner_after) == 1
    assert await _rows(engine, "SELECT COUNT(*) FROM group_info") == [(2,)]


async def test_deleted_user_id_is_not_reused(migration_db: tuple[str, AsyncEngine]) -> None:
    """R 审阅 H1：SQLite 下 ``app_user`` 用 AUTOINCREMENT，删掉 id 最大的账号后新账号拿到新 id；
    每个账号都有账号标识。
    """
    url, engine = migration_db
    await _migrate(url, MULTI_USER_REVISION)
    first_id = await _insert_second_user(engine)
    await _execute(engine, "DELETE FROM app_user WHERE id = :id", {"id": first_id})
    second_id = await _insert_second_user(engine)
    assert second_id > first_id
    keys = await _rows(engine, "SELECT account_key FROM app_user")
    assert keys
    assert all(key for (key,) in keys)


async def test_failed_upgrade_can_be_rerun(migration_db: tuple[str, AsyncEngine]) -> None:
    """R 审阅 L1：升级中途失败时整个迁移回滚（SQLite 也在一个事务里做 DDL），去掉故障后可以直接重跑。"""
    url, engine = migration_db
    if url.startswith(POSTGRES_PREFIX):
        pytest.skip("故障注入用的是 SQLite 触发器；PostgreSQL 的 DDL 本来就有事务")
    await _migrate(url, PREVIOUS_REVISION)
    await _seed_single_user(engine)
    await _execute(
        engine, "CREATE TRIGGER fail_cleanup BEFORE DELETE ON app_setting BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(Exception, match="injected"):
        await _migrate(url, MULTI_USER_REVISION)
    assert "app_user" not in await _tables(engine)
    assert await _rows(engine, "SELECT version_num FROM alembic_version") == [(PREVIOUS_REVISION,)]
    await _execute(engine, "DROP TRIGGER fail_cleanup")
    await _migrate(url, MULTI_USER_REVISION)
    assert set(NEW_TABLES) <= await _tables(engine)
