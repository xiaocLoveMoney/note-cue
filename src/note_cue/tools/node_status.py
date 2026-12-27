"""给节点更新程序用的状态：在前台容器里运行，往标准输出写一行 JSON，只有数量，没有 QQ 号等内容。

运行：``python -m note_cue.tools.node_status``，输出 ``{"slots_total": 3, "slots_used": 1}``（不含 0 号槽位）。
加 ``--with-health`` 时多一项 ``"is_healthy"``，更新程序就不用再另起一个进程。它必须由参数打开：更新过程中旧的更新程序
会短暂地对着新的前台，它遇到不认识的字段会丢掉整份回答。
失败时标准输出为空、退出码 1。
"""

import argparse
import asyncio
import json
import logging
import sys
import urllib.request
from collections.abc import Sequence
from http.client import HTTPException

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from note_cue.config import Settings
from note_cue.config_base import DEFAULT_WEB_HOST, DEFAULT_WEB_PORT
from note_cue.dao import qq_slot_dao
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.dao.errors import DAOError

logger = logging.getLogger(__name__)

EXIT_FAILED = 1
WITH_HEALTH_OPTION = "--with-health"
HEALTH_URL = f"http://{DEFAULT_WEB_HOST}:{DEFAULT_WEB_PORT}/healthz"
HEALTH_TIMEOUT_SECONDS = 5
HEALTHY_STATUS = "ok"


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
            total, used = await qq_slot_dao.count_managed(session)
    finally:
        await engine.dispose()
    return {"slots_total": total, "slots_used": used}


def is_site_healthy(url: str = HEALTH_URL) -> bool:
    """本容器里的网站是否在正常工作。"""
    try:
        with urllib.request.urlopen(url, timeout=HEALTH_TIMEOUT_SECONDS) as response:  # noqa: S310 -- 固定的本机地址
            document = json.load(response)
    except (OSError, HTTPException, ValueError) as e:
        logger.warning("site is not healthy: %s", type(e).__name__)
        return False
    return isinstance(document, dict) and document.get("status") == HEALTHY_STATUS


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码。

    Args:
        argv: 不含程序名的参数；空值表示取自 ``sys.argv``。
    """
    parser = argparse.ArgumentParser(description="输出槽位数量，供节点更新程序读取")
    parser.add_argument(WITH_HEALTH_OPTION, action="store_true", help="同时检查网站是否正常")
    arguments = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        status: dict[str, int | bool] = dict(asyncio.run(count_slots(Settings().database_url)))
    except (ValidationError, DAOError, SQLAlchemyError, OSError) as e:
        # 异常内容可能带配置的取值，只记类型
        logger.error("cannot count slots: %s", type(e).__name__)
        return EXIT_FAILED
    if arguments.with_health:
        status["is_healthy"] = is_site_healthy()
    sys.stdout.write(json.dumps(status) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
