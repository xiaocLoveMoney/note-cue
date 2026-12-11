"""测试公共夹具：临时 SQLite 数据库、合成样例、配置。"""

import json
from pathlib import Path
from typing import Any

import pytest

from note_cue.consts.group_consts import GroupTier
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.model.orm import Base
from note_cue.model.schemas import GroupRule, GroupsConfig, ProfileConfig

FIXTURE_DIR = Path(__file__).parent / "fixtures"
SELF_ID = 800000001
CLASS_GROUP = 900000001
NOTICE_GROUP = 900000002
IGNORED_GROUP = 900000003


@pytest.fixture
async def session_factory(tmp_path: Path):
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield create_session_factory(engine)
    await engine.dispose()


@pytest.fixture
def sample_events() -> list[dict[str, Any]]:
    lines = (FIXTURE_DIR / "sample_events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


@pytest.fixture
def sample_notices() -> dict[str, list[dict[str, Any]]]:
    return json.loads((FIXTURE_DIR / "sample_notices.json").read_text(encoding="utf-8"))


@pytest.fixture
def profile() -> ProfileConfig:
    return ProfileConfig(
        identity=["计算机学院 2023 级", "软件工程 3 班"],
        interests=["班会", "考试", "竞赛"],
        ignore_topics=["二手交易", "抽奖"],
        alert_keywords=["奖学金"],
    )


@pytest.fixture
def groups_config() -> GroupsConfig:
    return GroupsConfig(
        default_tier=GroupTier.NOTICE_ONLY,
        groups=[
            GroupRule(group_id=CLASS_GROUP, tier=GroupTier.FULL, note="班级群"),
            GroupRule(group_id=NOTICE_GROUP, tier=GroupTier.NOTICE_ONLY, note="年级通知群"),
            GroupRule(group_id=IGNORED_GROUP, tier=GroupTier.IGNORE, note="二手交易群"),
        ],
    )


@pytest.fixture
def stamp_now():
    """把样例事件的 time 改写为指定秒级时间戳。"""

    def _stamp(events: list[dict[str, Any]], seconds: int) -> list[dict[str, Any]]:
        return [{**event, "time": seconds} for event in events]

    return _stamp


