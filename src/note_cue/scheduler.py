"""定时任务：流水线、公告轮询、开始前提醒、过期扫描、每日摘要。"""

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from note_cue.app_context import AppContext
from note_cue.consts.notify_consts import (
    EXPIRE_SCAN_MINUTES,
    NOTICE_POLL_MINUTES,
    NOTIFY_RETRY_MINUTES,
    PIPELINE_INTERVAL_SECONDS,
    REMINDER_SCAN_MINUTES,
)

JOB_DEFAULTS = {"max_instances": 1, "coalesce": True}


def build_scheduler(context: AppContext) -> AsyncIOScheduler:
    """创建（未启动的）调度器。任务异常由 APScheduler 记录堆栈，不影响后续调度。"""
    tz = context.settings.tz
    scheduler = AsyncIOScheduler(timezone=tz, job_defaults=JOB_DEFAULTS)
    scheduler.add_job(context.pipeline.run_once, IntervalTrigger(seconds=PIPELINE_INTERVAL_SECONDS), id="pipeline")
    scheduler.add_job(
        context.sync.poll_announcements, IntervalTrigger(minutes=NOTICE_POLL_MINUTES), id="poll_announcements"
    )
    scheduler.add_job(context.notify.send_reminders, IntervalTrigger(minutes=REMINDER_SCAN_MINUTES), id="reminders")
    scheduler.add_job(context.notify.retry_failed, IntervalTrigger(minutes=NOTIFY_RETRY_MINUTES), id="notify_retry")
    scheduler.add_job(context.items.expire_items, IntervalTrigger(minutes=EXPIRE_SCAN_MINUTES), id="expire")
    scheduler.add_job(
        context.notify.send_digest, CronTrigger(hour=context.settings.digest_hour, timezone=tz), id="digest"
    )
    return scheduler
