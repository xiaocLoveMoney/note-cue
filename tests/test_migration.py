"""Alembic 迁移与 ORM 模型保持一致。"""

from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from note_cue.dao.database import create_engine
from note_cue.dao.migration import upgrade_to_head
from note_cue.model.orm import Base

PROJECT_ROOT = Path(__file__).parent.parent


async def test_upgrade_matches_models(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'migrated.db'}"
    await upgrade_to_head(url, PROJECT_ROOT / "alembic.ini")
    engine = create_engine(url)
    async with engine.connect() as connection:
        diff = await connection.run_sync(
            lambda sync_conn: compare_metadata(MigrationContext.configure(sync_conn), Base.metadata)
        )
    await engine.dispose()
    assert diff == []
