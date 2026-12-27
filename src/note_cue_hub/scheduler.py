"""管理后台的定时任务：同步发布页、推进灰度。只在单个进程里运行。"""

import logging
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.release_consts import RELEASE_SYNC_MINUTES, ROLLOUT_TICK_MINUTES

SYNC_RELEASES_JOB = "sync_releases"
ADVANCE_ROLLOUT_JOB = "advance_rollout"
JOB_DEFAULTS = {"max_instances": 1, "coalesce": True}
EXECUTOR_LOGGER_NAME = "apscheduler.executors.default"
"""每次执行任务都会记两条 INFO；推进灰度每分钟一次，只留警告与错误。"""


def build_scheduler(context: HubContext) -> AsyncIOScheduler:
    """创建（未启动的）调度器。启动后立即同步一次发布页，不用等第一个间隔。"""
    logging.getLogger(EXECUTOR_LOGGER_NAME).setLevel(logging.WARNING)
    tz = context.settings.tz
    scheduler = AsyncIOScheduler(timezone=tz, job_defaults=JOB_DEFAULTS)
    scheduler.add_job(
        context.releases.sync,
        IntervalTrigger(minutes=RELEASE_SYNC_MINUTES),
        id=SYNC_RELEASES_JOB,
        next_run_time=datetime.now(tz),
        misfire_grace_time=None,
    )
    scheduler.add_job(context.releases.advance, IntervalTrigger(minutes=ROLLOUT_TICK_MINUTES), id=ADVANCE_ROLLOUT_JOB)
    return scheduler
