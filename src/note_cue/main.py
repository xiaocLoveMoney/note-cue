"""主程序：迁移数据库，同步槽位清单，启动各用户的 QQ 运行时、定时任务与 Web 看板。

运行：``python -m note_cue.main``。启动配置来自环境变量 / .env（见 .env.example）；
模型、邮件、Bark 等参数也可以在看板「设置」页修改，修改后立即生效。
"""

import asyncio
import logging
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import uvicorn

from note_cue.api.app import create_app
from note_cue.app_context import AppContext, MissingConfigError, build_context
from note_cue.config import Settings
from note_cue.consts.slot_consts import NODE_SLOT_LIMIT
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.dao.migration import upgrade_to_head
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.manager.secret_box import SecretBox
from note_cue.manager.slot_manifest import ManifestError, SlotSpec, legacy_slot_spec, load_manifest
from note_cue.scheduler import build_scheduler
from note_cue.service.bootstrap_service import BootstrapService

logger = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
NOISY_LOGGERS = ("httpx", "apscheduler.executors.default")


EXIT_SIGNALS = (signal.SIGINT, signal.SIGTERM)
WEB_SHUTDOWN_TIMEOUT_SECONDS = 5
"""退出时等未完成的请求的上限，给运行时收尾留出时间（compose 的 ``stop_grace_period`` 是 30 秒）。"""


@contextmanager
def _exit_event() -> Iterator[asyncio.Event]:
    """期间收到 SIGINT / SIGTERM 只置位返回的事件，不直接终止进程，保证 ``run`` 的收尾走完。

    uvicorn 退出后会把它收到的信号重新触发一次：没有这里的处理器时，SIGTERM 会当场结束进程，
    SIGINT 会取消主任务，两种情况下 ``context.close()`` 都执行不完。
    """
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in EXIT_SIGNALS:
        loop.add_signal_handler(number, event.set)
    try:
        yield event
    finally:
        for number in EXIT_SIGNALS:
            loop.remove_signal_handler(number)


async def _serve_web(context: AppContext, exit_event: asyncio.Event) -> None:
    """提供看板服务，直到收到退出信号；看板缺少必需配置时只跑采集，同样等到退出信号。"""
    try:
        app = create_app(context)
    except MissingConfigError as e:
        logger.error("web dashboard disabled: %s", e)
        await exit_event.wait()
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
        timeout_graceful_shutdown=WEB_SHUTDOWN_TIMEOUT_SECONDS,
        proxy_headers=False,
    )
    server = uvicorn.Server(config)

    async def stop_on_exit() -> None:
        # uvicorn 开始接管信号之前就到了的退出信号，它自己看不到
        await exit_event.wait()
        server.should_exit = True

    watcher = asyncio.create_task(stop_on_exit(), name="web-exit-watcher")
    logger.info("dashboard listening on http://%s:%d", settings.web_host, settings.web_port)
    try:
        await server.serve()
    finally:
        watcher.cancel()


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


def load_slot_specs(settings: Settings) -> list[SlotSpec]:
    """0 号槽位加清单里的全部槽位；``SLOT_MANIFEST_PATH`` 为空时只有 0 号。

    Raises:
        ManifestError: 配置了清单而文件不存在或不合法，或节点模式下超过 ``NODE_SLOT_LIMIT`` 个。
    """
    specs = [legacy_slot_spec(settings)]
    if settings.slot_manifest_path:
        specs += load_manifest(
            Path(settings.slot_manifest_path),
            data_root=settings.slot_data_root,
            egress_root=settings.egress_data_root,
            max_slots=NODE_SLOT_LIMIT if settings.node_mode else None,
        )
    elif settings.node_mode:
        logger.warning("node mode without a slot manifest: no slot can be opened until SLOT_MANIFEST_PATH is set")
    return specs


async def run(settings: Settings) -> None:
    """运行直到 Web 服务退出（Ctrl+C / SIGTERM）。

    Raises:
        ConfigFileError: 画像或群分级文件格式错误。
        ManifestError: 槽位清单不存在或不合法。
    """
    with _exit_event() as exit_event:
        await _run(settings, exit_event)


async def _run(settings: Settings, exit_event: asyncio.Event) -> None:
    await upgrade_to_head(settings.database_url)
    operator_id = await bootstrap(settings)
    context = build_context(settings, operator_id=operator_id)
    try:
        await context.slots.sync_manifest(load_slot_specs(settings))
        # 先把不该运行的实例停掉，不等运行时全部建好
        context.slots.start_background_converge()
        await context.tenants.start_all()
        context.slots.start_background_sync()
        scheduler = build_scheduler(context)
        scheduler.start()
        try:
            await _serve_web(context, exit_event)
        finally:
            scheduler.shutdown(wait=False)
    except ManifestError as e:
        logger.error("slot manifest is invalid, refusing to start: %s", e)
        raise
    finally:
        # 依次停用户运行时、槽位后台任务，再关网关与数据库（见 build_context 里 closers 的顺序）
        await context.close()
        logger.info("note-cue stopped")


def main() -> None:
    """命令行入口。"""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    asyncio.run(run(Settings()))


if __name__ == "__main__":
    main()
