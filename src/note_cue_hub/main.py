"""管理后台主程序：迁移数据库、初始化 owner、启动网页。

运行：``python -m note_cue_hub.main``。配置来自环境变量与 ``.env.hub``，数据库地址是 ``HUB_DATABASE_URL``。
"""

import asyncio
import logging
import sys
from pathlib import Path

import uvicorn

from note_cue.api.web_app import validate_core_secrets
from note_cue.clock import now_millis
from note_cue.config_base import MissingConfigError
from note_cue.dao.migration import upgrade_to_head
from note_cue.service.owner_bootstrap import OwnerBootstrap
from note_cue_hub.api.app import create_app
from note_cue_hub.app_context import HubContext, build_context
from note_cue_hub.config import HubSettings
from note_cue_hub.scheduler import build_scheduler

logger = logging.getLogger(__name__)

HUB_ALEMBIC_INI_PATH = Path("alembic_hub.ini")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
WEB_SHUTDOWN_TIMEOUT_SECONDS = 5
EXIT_CONFIG_ERROR = 1


async def prepare_database(context: HubContext, ini_path: Path = HUB_ALEMBIC_INI_PATH) -> None:
    """迁移到最新版本，再做 owner 账号的启动初始化；可以重复执行。

    Args:
        context: 应用容器。
        ini_path: 迁移配置文件。

    Raises:
        alembic.util.exc.CommandError: 迁移脚本错误。
        DAOError: 读写库失败。
    """
    await upgrade_to_head(context.settings.database_url, ini_path)
    async with context.session_factory() as session:
        await OwnerBootstrap(context.settings, context.password_hasher).run(session, now_millis())
        await session.commit()


async def run(settings: HubSettings) -> None:
    """运行直到收到退出信号。

    Raises:
        MissingConfigError: 会话密钥未配置或过短；此时还没有动数据库。
    """
    validate_core_secrets(settings)
    context = build_context(settings)
    try:
        await prepare_database(context)
        # proxy_headers 显式关掉：真实客户端 IP 统一由 CLIENT_IP_HEADER 决定（见 note_cue/api/client_ip.py），
        # 不能让 uvicorn 按可伪造的 X-Forwarded-For 改写来源
        config = uvicorn.Config(
            create_app(context),
            host=settings.web_host,
            port=settings.web_port,
            log_level="info",
            access_log=False,
            timeout_graceful_shutdown=WEB_SHUTDOWN_TIMEOUT_SECONDS,
            proxy_headers=False,
        )
        logger.info("hub listening on http://%s:%d", settings.web_host, settings.web_port)
        scheduler = build_scheduler(context)
        scheduler.start()
        try:
            await uvicorn.Server(config).serve()
        finally:
            scheduler.shutdown(wait=False)
    finally:
        # 正常退出时应用的 lifespan 已经关过一次，重复关闭没有副作用；启动阶段出错时靠这里
        await context.close()


def main() -> None:
    """命令行入口；配置不全时记录原因并以非零状态退出。"""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    try:
        asyncio.run(run(HubSettings()))
    except MissingConfigError as e:
        logger.error("hub refused to start: %s", e)
        sys.exit(EXIT_CONFIG_ERROR)


if __name__ == "__main__":
    main()
