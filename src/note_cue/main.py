"""主程序：迁移数据库，启动 OneBot 监听、定时任务与 Web 看板。

运行：``python -m note_cue.main``。所有配置来自环境变量 / .env，见 .env.example。
"""

import asyncio
import contextlib
import logging

import uvicorn

from note_cue.api.app import create_app
from note_cue.app_context import AppContext, MissingConfigError, build_context
from note_cue.config import Settings
from note_cue.dao.migration import upgrade_to_head
from note_cue.manager.onebot_client import OneBotClient
from note_cue.scheduler import build_scheduler

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
NOISY_LOGGERS = ("httpx", "apscheduler.executors.default")


async def _serve_web(context: AppContext) -> None:
    try:
        app = create_app(context)
    except MissingConfigError as e:
        logger.error("web dashboard disabled: %s", e)
        await asyncio.Event().wait()
        return
    settings = context.settings
    config = uvicorn.Config(app, host=settings.web_host, port=settings.web_port, log_level="info", access_log=False)
    logger.info("dashboard listening on http://%s:%d", settings.web_host, settings.web_port)
    await uvicorn.Server(config).serve()


async def run(settings: Settings) -> None:
    """运行直到 Web 服务退出（Ctrl+C / SIGTERM）。

    Raises:
        MissingConfigError: 未配置 DEEPSEEK_API_KEY。
        ConfigFileError: 画像或群分级文件格式错误。
    """
    await upgrade_to_head(settings.database_url)
    context = build_context(settings)
    await context.ingest.apply_config_rules()
    client = OneBotClient(settings.onebot_ws_url, settings.onebot_token.get_secret_value())
    scheduler = build_scheduler(context)
    scheduler.start()
    listener = asyncio.create_task(client.run(context.ingest.ingest_event, context.sync.on_connected))
    try:
        await _serve_web(context)
    finally:
        await client.stop()
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener
        scheduler.shutdown(wait=False)
        await context.close()
        logger.info("note-cue stopped")


def main() -> None:
    """命令行入口。"""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        asyncio.run(run(Settings()))
    except KeyboardInterrupt:
        logger.info("interrupted")


if __name__ == "__main__":
    main()
