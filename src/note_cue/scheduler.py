"""定时任务：流水线、公告轮询、开始前提醒、推送重试、过期扫描、过期原始消息清理、每日摘要、学习平台作业同步、
数据库统计信息刷新，以及 QQ 槽位的维护。

按用户的任务用 ``for_each_active_user`` 包一层，各 active 用户并发执行，有并发上限，每个用户有总时限；
单个用户抛异常或超时只记日志，不影响其他用户。公告轮询与群列表刷新对每个运行中的 QQ 运行时各跑一次，约束相同。
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial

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
from note_cue.consts.quota_consts import RETENTION_CLEANUP_MINUTES
from note_cue.consts.slot_consts import (
    QQ_GROUP_REFRESH_MINUTES,
    QQ_PRESENCE_MINUTES,
    SLOT_CONVERGE_MINUTES,
    SLOT_INACTIVITY_HOUR,
    SLOT_QUEUE_MINUTES,
    SLOT_RECONCILE_MINUTES,
    TENANT_JOB_CONCURRENCY,
    TENANT_JOB_TIMEOUT_SECONDS,
)
from note_cue.consts.study_consts import SYNC_SCAN_MINUTES
from note_cue.dao import user_dao
from note_cue.dao.database import STATISTICS_REFRESH_HOURS, refresh_statistics
from note_cue.service.tenant_runtime import run_tenant_job

logger = logging.getLogger(__name__)

POLL_ANNOUNCEMENTS_JOB = "poll_announcements"
REFRESH_GROUPS_JOB = "refresh_groups"
REFRESH_STATISTICS_JOB = "refresh_statistics"
JOB_DEFAULTS = {"max_instances": 1, "coalesce": True}
PIPELINE_MAX_INSTANCES = TENANT_JOB_TIMEOUT_SECONDS // PIPELINE_INTERVAL_SECONDS + 1
"""流水线的间隔比单个用户的时限短得多：一个用户卡住时，允许后面的轮次照常为其他用户执行（卡住的用户会被跳过）。"""
UserJob = Callable[[int], Awaitable[object]]
"""按用户执行的任务：``user_id -> awaitable``。"""


def for_each_active_user(
    context: AppContext,
    func: UserJob,
    *,
    max_concurrency: int = TENANT_JOB_CONCURRENCY,
    timeout_seconds: float = TENANT_JOB_TIMEOUT_SECONDS,
) -> Callable[[], Awaitable[None]]:
    """把按用户的任务包成调度器任务：每次触发时为全部 active 用户并发执行。

    相邻两轮可以重叠，但重叠只发生在不同用户之间：上一轮还没跑完（或还在排队）的用户，这一轮跳过，所以同一个
    用户的同一个任务至多一个实例在跑，不会把同一批消息判断、推送两次。超时的用户要等被取消的那次真正退出
    （含清理）才算跑完。并发上限对重叠的各轮合计生效。

    Args:
        context: 应用上下文（取会话工厂）。
        func: 按用户执行的任务，如 ``context.pipeline.run_once``。
        max_concurrency: 同时执行的用户数上限。
        timeout_seconds: 单个用户的总时限，到时取消。

    Returns:
        无参的协程函数，交给 APScheduler。
    """
    name = getattr(func, "__qualname__", repr(func))
    semaphore = asyncio.Semaphore(max_concurrency)
    in_flight: set[int] = set()

    async def run_one(user_id: int) -> None:
        try:
            await run_tenant_job(
                partial(func, user_id),
                job_name=name,
                user_id=user_id,
                semaphore=semaphore,
                timeout_seconds=timeout_seconds,
            )
        finally:
            in_flight.discard(user_id)

    async def run() -> None:
        async with context.session_factory() as session:
            active_ids = await user_dao.list_active_user_ids(session)
        # 从判断到登记之间不能有 await，否则同时触发的两轮会都认为该用户空闲
        user_ids = [user_id for user_id in active_ids if user_id not in in_flight]
        in_flight.update(user_ids)
        await asyncio.gather(*(run_one(user_id) for user_id in user_ids))

    return run


def build_scheduler(context: AppContext) -> AsyncIOScheduler:
    """创建（未启动的）调度器。"""
    tz = context.settings.tz
    scheduler = AsyncIOScheduler(timezone=tz, job_defaults=JOB_DEFAULTS)

    def add_user_job(func: UserJob, trigger: IntervalTrigger | CronTrigger, job_id: str, **options: int) -> None:
        scheduler.add_job(for_each_active_user(context, func), trigger, id=job_id, **options)

    add_user_job(
        context.pipeline.run_once,
        IntervalTrigger(seconds=PIPELINE_INTERVAL_SECONDS),
        "pipeline",
        max_instances=PIPELINE_MAX_INSTANCES,
    )

    async def poll_announcements() -> None:
        await context.tenants.for_each_running(
            lambda runtime: runtime.sync.poll_announcements(), job_name=POLL_ANNOUNCEMENTS_JOB
        )

    scheduler.add_job(poll_announcements, IntervalTrigger(minutes=NOTICE_POLL_MINUTES), id=POLL_ANNOUNCEMENTS_JOB)

    async def refresh_groups() -> None:
        # 群列表平时在连上时刷新；长期不断线的靠这里发现退群与新进的群
        await context.tenants.for_each_running(
            lambda runtime: runtime.sync.refresh_groups(), job_name=REFRESH_GROUPS_JOB
        )

    scheduler.add_job(refresh_groups, IntervalTrigger(minutes=QQ_GROUP_REFRESH_MINUTES), id=REFRESH_GROUPS_JOB)
    add_user_job(context.notify.send_reminders, IntervalTrigger(minutes=REMINDER_SCAN_MINUTES), "reminders")
    add_user_job(context.notify.retry_failed, IntervalTrigger(minutes=NOTIFY_RETRY_MINUTES), "notify_retry")
    add_user_job(context.items.expire_items, IntervalTrigger(minutes=EXPIRE_SCAN_MINUTES), "expire")
    add_user_job(
        context.quotas.purge_expired_messages, IntervalTrigger(minutes=RETENTION_CLEANUP_MINUTES), "message_retention"
    )
    # 摘要一天只触发一次：到点时进程正在重启或事件循环被占住，默认 1 秒的宽限会让当天整份摘要都不发
    add_user_job(
        context.notify.send_digest,
        CronTrigger(hour=context.settings.digest_hour, timezone=tz),
        "digest",
        misfire_grace_time=DIGEST_MISFIRE_GRACE_SECONDS,
    )
    # 只是检查有没有到点的平台账号；每个账号多久同步一次由 next_sync_at 决定
    add_user_job(context.study_sync.sync_due, IntervalTrigger(minutes=SYNC_SCAN_MINUTES), "study_sync")
    _add_slot_jobs(scheduler, context)

    async def refresh_database_statistics() -> None:
        async with context.session_factory() as session:
            await refresh_statistics(session)

    # 启动（迁移刚做完）时先跑一次，之后每天一次；不限迟到时间，启动再慢也不会跳过这一次
    scheduler.add_job(
        refresh_database_statistics,
        IntervalTrigger(hours=STATISTICS_REFRESH_HOURS),
        id=REFRESH_STATISTICS_JOB,
        next_run_time=datetime.now(tz),
        misfire_grace_time=None,
    )
    return scheduler


def _add_slot_jobs(scheduler: AsyncIOScheduler, context: AppContext) -> None:
    """QQ 槽位的维护任务：分配排队的、续跑中断的流程、记录在线时间、每天检查一次不活跃的。"""
    scheduler.add_job(context.slots.process_queue, IntervalTrigger(minutes=SLOT_QUEUE_MINUTES), id="slot_queue")
    scheduler.add_job(context.slots.reconcile, IntervalTrigger(minutes=SLOT_RECONCILE_MINUTES), id="slot_reconcile")
    scheduler.add_job(
        context.slots.converge_instances, IntervalTrigger(minutes=SLOT_CONVERGE_MINUTES), id="slot_converge"
    )
    scheduler.add_job(context.tenants.record_presence, IntervalTrigger(minutes=QQ_PRESENCE_MINUTES), id="qq_presence")
    scheduler.add_job(
        context.slots.run_inactivity,
        CronTrigger(hour=SLOT_INACTIVITY_HOUR, timezone=context.settings.tz),
        id="slot_inactivity",
        misfire_grace_time=DIGEST_MISFIRE_GRACE_SECONDS,
    )
