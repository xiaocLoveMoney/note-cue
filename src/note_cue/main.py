"""主程序：迁移数据库，启动 OneBot 监听、定时任务与 Web 看板。

运行：``python -m note_cue.main``。启动配置来自环境变量 / .env（见 .env.example）；
模型、邮件、Bark 等参数也可以在看板「设置」页修改，修改后立即生效。
"""

import asyncio
import contextlib
import logging

import uvicorn

from note_cue.api.app import create_app
from note_cue.app_context import AppContext, MissingConfigError, build_context
from note_cue.config import Settings
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.dao.migration import upgrade_to_head
from note_cue.manager.onebot_client import OneBotClient
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.manager.secret_box import SecretBox
from note_cue.scheduler import build_scheduler
from note_cue.service.bootstrap_service import BootstrapService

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
    # 显式关掉 proxy_headers：uvicorn 默认开启，会按 forwarded_allow_ips（默认 127.0.0.1，可被环境变量
    # FORWARDED_ALLOW_IPS 改写）用 X-Forwarded-For 的值改写 request.client。X-Forwarded-For 可被客户端预先伪造，
    # 而且这样会与 api/client_ip.py 的受信代理判断互相打架；真实客户端 IP 统一由 CLIENT_IP_HEADER 决定。
    config = uvicorn.Config(
        app,
        host=settings.web_host,
        port=settings.web_port,
        log_level="info",
        access_log=False,
        proxy_headers=False,
    )
    logger.info("dashboard listening on http://%s:%d", settings.web_host, settings.web_port)
    await uvicorn.Server(config).serve()


async def bootstrap(settings: Settings) -> int | None:
    """迁移之后的启动初始化（幂等，见 ``BootstrapService``），用一个临时连接池执行。

    Returns:
        初始 owner（部署者本人）的用户 id；该账号已被删除时为 None。

    Raises:
        ConfigFileError: 画像或群分级文件格式错误。
    """
    engine = create_engine(settings.database_url)
    try:
        box = SecretBox(settings.session_secret.get_secret_value())
        service = BootstrapService(create_session_factory(engine), settings, box, PasswordHasher())
        return await service.run()
    finally:
        await engine.dispose()


async def run(settings: Settings) -> None:
    """运行直到 Web 服务退出（Ctrl+C / SIGTERM）。

    Raises:
        ConfigFileError: 画像或群分级文件格式错误。
    """
    await upgrade_to_head(settings.database_url)
    operator_id = await bootstrap(settings)
    context = build_context(settings, operator_id=operator_id)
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
