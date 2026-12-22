"""定时任务：流水线、公告轮询、开始前提醒、推送重试、过期扫描、每日摘要。

按用户的任务用 ``for_each_active_user`` 包一层，逐个 active 用户执行；单个用户抛异常只记日志，不影响下一个。
公告轮询第一期只跑 owner 的 ``SyncService``。
"""

import logging
from collections.abc import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from note_cue.app_context import AppContext
from note_cue.consts.notify_consts import (
    DIGEST_MISFIRE_GRACE_SECONDS,
    EXPIRE_SCAN_MINUTES,
    NOTICE_POLL_MINUTES,
    NOTIFY_RETRY_MINUTES,
    PIPELINE_INTERVAL_SECONDS,
    REMINDER_SCAN_MINUTES,
)
from note_cue.dao import user_dao

logger = logging.getLogger(__name__)

JOB_DEFAULTS = {"max_instances": 1, "coalesce": True}
UserJob = Callable[[int], Awaitable[object]]
"""按用户执行的任务：``user_id -> awaitable``。"""


def for_each_active_user(context: AppContext, func: UserJob) -> Callable[[], Awaitable[None]]:
    """把按用户的任务包成调度器任务：每次触发时逐个 active 用户执行。

    Args:
        context: 应用上下文（取会话工厂）。
        func: 按用户执行的任务，如 ``context.pipeline.run_once``。

    Returns:
        无参的协程函数，交给 APScheduler。
    """
    name = getattr(func, "__qualname__", repr(func))

    async def run() -> None:
        async with context.session_factory() as session:
            user_ids = await user_dao.list_active_user_ids(session)
        for user_id in user_ids:
            try:
                await func(user_id)
            except Exception:
                # 一个用户的失败不能拖垮其他用户：记下堆栈后继续下一个
                logger.exception("scheduled job failed, job=%s, user_id=%s", name, user_id)

    return run


def build_scheduler(context: AppContext) -> AsyncIOScheduler:
    """创建（未启动的）调度器。"""
    tz = context.settings.tz
    scheduler = AsyncIOScheduler(timezone=tz, job_defaults=JOB_DEFAULTS)

    def add_user_job(func: UserJob, trigger: IntervalTrigger | CronTrigger, job_id: str, **options: int) -> None:
        scheduler.add_job(for_each_active_user(context, func), trigger, id=job_id, **options)

    add_user_job(context.pipeline.run_once, IntervalTrigger(seconds=PIPELINE_INTERVAL_SECONDS), "pipeline")
    scheduler.add_job(
        context.sync.poll_announcements, IntervalTrigger(minutes=NOTICE_POLL_MINUTES), id="poll_announcements"
    )
    add_user_job(context.notify.send_reminders, IntervalTrigger(minutes=REMINDER_SCAN_MINUTES), "reminders")
    add_user_job(context.notify.retry_failed, IntervalTrigger(minutes=NOTIFY_RETRY_MINUTES), "notify_retry")
    add_user_job(context.items.expire_items, IntervalTrigger(minutes=EXPIRE_SCAN_MINUTES), "expire")
    # 摘要一天只触发一次：到点时进程正在重启或事件循环被占住，默认 1 秒的宽限会让当天整份摘要都不发
    add_user_job(
        context.notify.send_digest,
        CronTrigger(hour=context.settings.digest_hour, timezone=tz),
        "digest",
        misfire_grace_time=DIGEST_MISFIRE_GRACE_SECONDS,
    )
    return scheduler
