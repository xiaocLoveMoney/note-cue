"""给节点更新程序用的槽位数量：在前台容器里运行，往标准输出写一行 JSON，只有数量，没有 QQ 号等内容。

运行：``python -m note_cue.tools.node_status``，输出 ``{"slots_total": 3, "slots_used": 1}``（不含 0 号槽位）。
失败时标准输出为空、退出码 1。
"""

import asyncio
import json
import logging
import sys

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from note_cue.config import Settings
from note_cue.consts.slot_consts import LEGACY_SLOT_ID
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.dao.errors import DAOError

logger = logging.getLogger(__name__)

EXIT_FAILED = 1


async def count_slots(database_url: str) -> dict[str, int]:
    """槽位总数与已被占用的个数，都不含 0 号。

    Args:
        database_url: 数据库地址。

    Raises:
        DAOError: 读库失败。
    """
    engine = create_engine(database_url)
    try:
        async with create_session_factory(engine)() as session:
            slots = [slot for slot in await qq_slot_dao.list_slots(session) if slot.id != LEGACY_SLOT_ID]
    finally:
        await engine.dispose()
    return {"slots_total": len(slots), "slots_used": sum(slot.user_id is not None for slot in slots)}


def main() -> int:
    """命令行入口，返回退出码。"""
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        counts = asyncio.run(count_slots(Settings().database_url))
    except (ValidationError, DAOError, SQLAlchemyError, OSError) as e:
        # 异常内容可能带配置的取值，只记类型
        logger.error("cannot count slots: %s", type(e).__name__)
        return EXIT_FAILED
    sys.stdout.write(json.dumps(counts) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
