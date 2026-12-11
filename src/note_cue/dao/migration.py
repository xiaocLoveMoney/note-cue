"""在程序内执行 Alembic 迁移。"""

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config

ALEMBIC_INI_PATH = Path("alembic.ini")
HEAD_REVISION = "head"


def _upgrade(database_url: str, ini_path: Path) -> None:
    config = Config(str(ini_path))
    config.attributes["database_url"] = database_url
    config.attributes["configure_logger"] = False
    command.upgrade(config, HEAD_REVISION)


async def upgrade_to_head(database_url: str, ini_path: Path = ALEMBIC_INI_PATH) -> None:
    """把数据库迁移到最新版本。Alembic 的 env.py 内部会 ``asyncio.run``，因此放到独立线程执行。

    Raises:
        alembic.util.exc.CommandError: 迁移脚本错误。
    """
    await asyncio.to_thread(_upgrade, database_url, ini_path)
