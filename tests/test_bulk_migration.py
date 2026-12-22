"""批量处理迁移：已有反馈记为单条人工反馈（仍进 few-shot），批次表可建可删，可升可降不丢反馈。"""

import asyncio
import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).parent.parent
PREVIOUS_REVISION = "361ed094ab61"
BULK_REVISION = "e6b1c4d8f203"
FEEDBACK_ROWS = 3
NOW_MILLIS = 1_766_000_000_000


def _config(url: str) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = url
    config.attributes["configure_logger"] = False
    return config


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _seed(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO notice_item (title, summary, category, reason, is_relevant, is_direct, confidence, urgency,"
            " status, fingerprint, source_text, group_id, reschedule_count, gmt_create, gmt_modified)"
            " VALUES ('班会', '', 'meeting', '', 1, 0, 0.9, 'digest', 'pending', 'fp', '原文', 900000001, 0, ?, ?)",
            (NOW_MILLIS, NOW_MILLIS),
        )
        connection.executemany(
            "INSERT INTO feedback (item_id, verdict, source_text, expected, gmt_create) VALUES (1, ?, '原文', '{}', ?)",
            [("relevant", NOW_MILLIS + index) for index in range(FEEDBACK_ROWS)],
        )


async def test_bulk_migration_marks_existing_feedback_single(tmp_path: Path) -> None:
    path = tmp_path / "bulk.db"
    config = _config(f"sqlite+aiosqlite:///{path}")
    await asyncio.to_thread(command.upgrade, config, PREVIOUS_REVISION)
    _seed(path)

    await asyncio.to_thread(command.upgrade, config, BULK_REVISION)
    assert {"bulk_batch", "bulk_batch_item"} <= _tables(path)
    with sqlite3.connect(path) as connection:
        sources = [row[0] for row in connection.execute("SELECT source FROM feedback")]
    assert sources == ["single"] * FEEDBACK_ROWS

    await asyncio.to_thread(command.downgrade, config, PREVIOUS_REVISION)
    assert not {"bulk_batch", "bulk_batch_item"} & _tables(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == FEEDBACK_ROWS
