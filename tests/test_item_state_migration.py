"""已读 / 星标 / 延后与手动事务的迁移：已读回填、「板式」改为「阅读窗格」、来源群可空，可升可降不丢事务。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑，开始前清空 public schema。
"""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.test_migration_round_trip import _migrate, _schema_diff, empty_db

__all__ = ["empty_db"]

PREVIOUS_REVISION = "c1f6a9e3d724"
STATE_REVISION = "d7b4e8f1c203"
HEAD_REVISION = "head"
CREATED_AT = 1_766_000_000_000
MODIFIED_AT = CREATED_AT + 5
GROUP_ID = 900000001
STATUSES = ("pending", "confirmed", "ignored", "expired")
INSERT_ITEM = text(
    "INSERT INTO notice_item (user_id, title, summary, category, reason, is_relevant, is_direct, confidence, urgency,"
    " status, fingerprint, source_text, group_id, reschedule_count, gmt_create, gmt_modified)"
    " VALUES (:user_id, :title, '', 'meeting', '', :is_relevant, :is_direct, 0.9, 'digest', :status, :title, '原文',"
    " :group_id, 0, :created, :modified)"
)
INSERT_SETTING = text(
    "INSERT INTO user_setting (user_id, key, value, gmt_create, gmt_modified)"
    " VALUES (:user_id, :key, :value, :created, :created)"
)


async def _owner_id(engine: AsyncEngine) -> int:
    async with engine.connect() as connection:
        return (await connection.execute(text("SELECT id FROM app_user"))).scalar_one()


async def _seed_items(engine: AsyncEngine, user_id: int, titles: dict[str, str], group_id: int | None) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            INSERT_ITEM,
            [
                {
                    "user_id": user_id,
                    "title": title,
                    "status": status,
                    "is_relevant": True,
                    "is_direct": False,
                    "group_id": group_id,
                    "created": CREATED_AT,
                    "modified": MODIFIED_AT,
                }
                for title, status in titles.items()
            ],
        )


async def _rows(engine: AsyncEngine, sql: str) -> list[tuple]:
    async with engine.connect() as connection:
        return [tuple(row) for row in await connection.execute(text(sql))]


async def test_items_survive_both_directions(empty_db: tuple[str, AsyncEngine]) -> None:
    url, engine = empty_db
    await _migrate(url, PREVIOUS_REVISION)
    user_id = await _owner_id(engine)
    await _seed_items(engine, user_id, {status: status for status in STATUSES}, GROUP_ID)

    await _migrate(url, STATE_REVISION)
    states = await _rows(engine, "SELECT title, read_at, snoozed_until, is_starred, gmt_modified FROM notice_item")
    # 待确认的算未读，其余当作在最后一次改动时读过；改动时间不变
    assert {row[0]: row[1:] for row in states} == {
        status: (None if status == "pending" else MODIFIED_AT, None, False, MODIFIED_AT) for status in STATUSES
    }

    async with engine.begin() as connection:
        await connection.execute(text("UPDATE notice_item SET group_id = NULL WHERE title = 'confirmed'"))
    await _migrate(url, PREVIOUS_REVISION, down=True)
    groups = dict(await _rows(engine, "SELECT title, group_id FROM notice_item"))
    # 旧表结构不允许没有来源群：手动新建的事务保留下来，群号填 0
    assert groups == {**dict.fromkeys(STATUSES, GROUP_ID), "confirmed": 0}
    await _migrate(url, HEAD_REVISION)
    assert await _schema_diff(engine) == []


@pytest.mark.parametrize(("layout", "pane"), [("focus", "none"), ("triage", "right"), ("bogus", "bogus")])
async def test_layout_setting_becomes_reading_pane(empty_db: tuple[str, AsyncEngine], layout: str, pane: str) -> None:
    url, engine = empty_db
    await _migrate(url, PREVIOUS_REVISION)
    settings = {"ui_layout": layout, "ui_default_home": "inbox"}
    user_id = await _owner_id(engine)
    async with engine.begin() as connection:
        await connection.execute(
            INSERT_SETTING,
            [
                {"user_id": user_id, "key": key, "value": value, "created": CREATED_AT}
                for key, value in settings.items()
            ],
        )
    select_settings = (
        "SELECT key, value FROM user_setting WHERE key IN ('ui_layout', 'reading_pane', 'ui_default_home')"
    )
    await _migrate(url, STATE_REVISION)
    assert dict(await _rows(engine, select_settings)) == {"reading_pane": pane, "ui_default_home": "inbox"}
    await _migrate(url, PREVIOUS_REVISION, down=True)
    assert dict(await _rows(engine, select_settings)) == settings
