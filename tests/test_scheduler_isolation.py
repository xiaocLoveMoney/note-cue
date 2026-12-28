"""调度的隔离：并发上限、单个用户的时限、卡住的用户不拖住后面的轮次、任务登记，以及进程退出时的收尾。"""

import asyncio
import json
import logging
import os
import secrets
import signal
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from note_cue import main as main_module
from note_cue.clock import now_millis
from note_cue.consts.notify_consts import DIGEST_MISFIRE_GRACE_SECONDS, NotifyChannel
from note_cue.consts.slot_consts import TENANT_JOB_CONCURRENCY
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.manager.llm_client import LlmCompletion
from note_cue.scheduler import PIPELINE_MAX_INSTANCES, build_scheduler, for_each_active_user
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from tests.fakes import DEFAULT_JUDGEMENT, ScriptedCompleter
from tests.onebot_process import LOOPBACK, free_loopback_port
from tests.pipeline_support import TZ, make_classify, make_ingest
from tests.test_notify_service import RecordingNotifier

REPO_ROOT = Path(__file__).parents[1]
STEP_SECONDS = 0.02
SHORT_TIMEOUT_SECONDS = 0.2
WAIT_SECONDS = 30
SECRET_BYTES = 24
SCHOLARSHIP_MESSAGE_ID = 1005
"""样例里 @ 本人的那条，必定进入判断。"""


async def _user_ids(make_user, count: int) -> list[int]:
    return [(await make_user(username=f"user{index}")).id for index in range(count)]


async def test_concurrency_cap(session_factory, make_user) -> None:
    """R-3：同时执行的用户数正好用满上限、不超过。"""
    user_ids = await _user_ids(make_user, TENANT_JOB_CONCURRENCY * 2 + 1)
    running, peak, done = 0, 0, []

    async def job(user_id: int) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(STEP_SECONDS)
        running -= 1
        done.append(user_id)

    await for_each_active_user(SimpleNamespace(session_factory=session_factory), job)()
    assert peak == TENANT_JOB_CONCURRENCY and sorted(done) == user_ids


async def test_stuck_user_times_out_alone(session_factory, make_user, caplog) -> None:
    """R-3：一个用户卡住时到时限被取消，其他用户（包括排在后面的）照常完成。"""
    stuck, *others = await _user_ids(make_user, TENANT_JOB_CONCURRENCY * 2)
    done, cancelled = [], []

    async def job(user_id: int) -> None:
        if user_id == stuck:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(user_id)
                raise
        done.append(user_id)

    run = for_each_active_user(
        SimpleNamespace(session_factory=session_factory), job, timeout_seconds=SHORT_TIMEOUT_SECONDS
    )
    with caplog.at_level(logging.ERROR):
        await run()
    assert sorted(done) == others and cancelled == [stuck]
    assert f"user_id={stuck}" in caplog.text and "timed out" in caplog.text


async def test_inner_timeout_error_is_a_plain_failure(session_factory, make_user, caplog) -> None:
    """任务自己抛的 TimeoutError（如请求超时）不能误报成到了总时限。"""
    await _user_ids(make_user, 1)

    async def job(_user_id: int) -> None:
        raise TimeoutError("request timed out")

    await for_each_active_user(SimpleNamespace(session_factory=session_factory), job)()
    assert "scheduled job failed" in caplog.text and "job timed out" not in caplog.text


async def test_next_round_skips_only_the_stuck_user(session_factory, make_user) -> None:
    """上一轮还卡着时，下一轮照常为其他用户执行，不重复进入卡住的用户。"""
    stuck, *others = await _user_ids(make_user, 3)
    release = asyncio.Event()
    calls: list[int] = []

    async def job(user_id: int) -> None:
        calls.append(user_id)
        if user_id == stuck:
            await release.wait()

    run = for_each_active_user(SimpleNamespace(session_factory=session_factory), job)
    first = asyncio.create_task(run())
    async with asyncio.timeout(WAIT_SECONDS):
        while len(calls) < 3:
            await asyncio.sleep(STEP_SECONDS)
        await run()
        assert calls.count(stuck) == 1 and all(calls.count(user_id) == 2 for user_id in others)
        release.set()
        await first
        await run()
    assert calls.count(stuck) == 2


USER_JOBS = {
    "pipeline": ("pipeline", "run_once"),
    "reminders": ("notify", "send_reminders"),
    "notify_retry": ("notify", "retry_failed"),
    "expire": ("items", "expire_items"),
    "message_retention": ("quotas", "purge_expired_messages"),
    "digest": ("notify", "send_digest"),
    "study_sync": ("study_sync", "sync_due"),
}
"""全部按用户的任务：任务 id 到（``AppContext`` 的服务，方法）。新增按用户的任务时在这里补一行。"""


class OverlapProbe:
    """替换按用户的任务：记录每个用户同时在跑的个数；``stuck`` 用户一直等到放行。"""

    def __init__(self, stuck: int) -> None:
        self.stuck = stuck
        self.release = asyncio.Event()
        self.running: Counter[int] = Counter()
        self.peak: Counter[int] = Counter()
        self.calls: Counter[int] = Counter()

    async def __call__(self, user_id: int) -> None:
        self.calls[user_id] += 1
        self.running[user_id] += 1
        self.peak[user_id] = max(self.peak[user_id], self.running[user_id])
        try:
            await (self.release.wait() if user_id == self.stuck else asyncio.sleep(STEP_SECONDS))
        finally:
            self.running[user_id] -= 1


@pytest.mark.parametrize("job_id", USER_JOBS)
async def test_same_user_never_overlaps_in_any_job(web, make_user, monkeypatch, job_id: str) -> None:
    """登记的每个按用户的任务：多轮同时触发时，同一个用户至多一个实例在跑，其他用户照常执行后面的轮次。"""
    other = await make_user(username="other")
    probe = OverlapProbe(stuck=web.owner.id)
    service, method = USER_JOBS[job_id]
    monkeypatch.setattr(getattr(web.context, service), method, probe)
    run = build_scheduler(web.context).get_job(job_id).func
    async with asyncio.timeout(WAIT_SECONDS):
        rounds = [asyncio.create_task(run()) for _ in range(5)]
        while not probe.running[web.owner.id] or not probe.calls[other.id] or probe.running[other.id]:
            await asyncio.sleep(STEP_SECONDS)
        finished = probe.calls[other.id]
        for _ in range(3):
            await run()
        assert probe.calls[web.owner.id] == 1 and probe.calls[other.id] == finished + 3
        probe.release.set()
        await asyncio.gather(*rounds)
        await run()
    # 跑完之后恢复正常，不会一直被跳过
    assert probe.calls[web.owner.id] == 2
    assert probe.peak == {web.owner.id: 1, other.id: 1}


async def test_every_per_user_job_is_covered(web) -> None:
    """登记了新的按用户的任务而没有加进 ``USER_JOBS`` 时提醒补上。"""
    jobs = build_scheduler(web.context).get_jobs()
    per_user = {job.id for job in jobs if job.func.__qualname__.startswith(for_each_active_user.__qualname__)}
    assert per_user == USER_JOBS.keys()


async def test_timed_out_user_waits_for_cleanup(session_factory, make_user) -> None:
    """超时被取消的那次还在清理时，下一轮仍跳过该用户。"""
    (user_id,) = await _user_ids(make_user, 1)
    cleaning, cleaned = asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    async def job(target: int) -> None:
        calls.append(target)
        if len(calls) > 1:
            return
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await cleaned.wait()

    run = for_each_active_user(SimpleNamespace(session_factory=session_factory), job, timeout_seconds=STEP_SECONDS)
    async with asyncio.timeout(WAIT_SECONDS):
        first = asyncio.create_task(run())
        await cleaning.wait()
        await run()
        assert calls == [user_id]
        cleaned.set()
        await first
        await run()
    assert calls == [user_id, user_id]


async def test_overlapping_pipeline_rounds_push_once(
    session_factory, make_user, profile, groups_config, sample_events, stamp_now
) -> None:
    """真实流水线：多轮重叠时，每个用户的同一条消息只判断一次、只推送一次。"""
    users = await _user_ids(make_user, 2)
    (event,) = [event for event in sample_events if event["message_id"] == SCHOLARSHIP_MESSAGE_ID]
    for user_id in users:
        ingest = await make_ingest(session_factory, user_id, profile, groups_config)
        ingest.self_id = event["self_id"]
        assert await ingest.ingest_event(stamp_now([event], now_millis() // MILLIS_PER_SECOND)[0]) is not None

    class SlowCompleter(ScriptedCompleter):
        async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
            result = await super().complete_json(system_prompt, user_prompt)
            await asyncio.sleep(SHORT_TIMEOUT_SECONDS)
            return result

    completer = SlowCompleter([json.dumps(DEFAULT_JUDGEMENT, ensure_ascii=False)])
    notifier = RecordingNotifier(channel=NotifyChannel.EMAIL)
    pipeline = Pipeline(
        session_factory,
        make_classify(session_factory, completer),
        ItemService(session_factory, TZ),
        NotifyService(session_factory, [notifier], TZ),
        window_millis=0,
    )
    run = for_each_active_user(SimpleNamespace(session_factory=session_factory), pipeline.run_once)
    rounds = [asyncio.create_task(run())]
    for _ in range(4):
        await asyncio.sleep(STEP_SECONDS)
        rounds.append(asyncio.create_task(run()))
    await asyncio.gather(*rounds)
    await run()
    assert len(completer.calls) == len(users)
    assert sorted(message.user_id for message in notifier.messages) == users


async def test_announcement_polls_of_one_user_are_serialized(slot_env, make_slot_user, monkeypatch) -> None:
    """公告轮询：连上后的首次轮询与定时轮询撞在一起时排队执行。"""
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1, start=True)
    sync = context.tenants.require(user.id).sync
    running, peak, calls = 0, 0, 0

    async def poll() -> int:
        nonlocal running, peak, calls
        calls += 1
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(STEP_SECONDS)
        running -= 1
        return 0

    monkeypatch.setattr(sync, "_poll_announcements", poll)
    await asyncio.gather(sync.poll_announcements(), build_scheduler(context).get_job("poll_announcements").func())
    assert (calls, peak) == (2, 1)


async def test_group_lists_are_refreshed_for_every_running_qq(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    context = await slot_env(3).open_context()
    user = await make_slot_user(context, 1, start=True)
    await make_slot_user(context, 2, user=user, start=True)
    await make_slot_user(context, 3, start=True)
    refreshed = []

    def record(slot_id: int):
        async def refresh() -> int:
            if slot_id == 1:
                raise RuntimeError("unexpected")
            refreshed.append(slot_id)
            return 0

        return refresh

    for slot_id in (1, 2, 3):
        monkeypatch.setattr(context.tenants.get(slot_id).sync, "refresh_groups", record(slot_id))
    await build_scheduler(context).get_job("refresh_groups").func()
    # 一个失败，不影响同一个人的另一个 QQ，也不影响别人
    assert sorted(refreshed) == [2, 3] and "job=refresh_groups" in caplog.text


async def test_registered_jobs(web) -> None:
    scheduler = build_scheduler(web.context)
    # 任务的缺省选项在启动时才填上；暂停状态下不会真的触发
    scheduler.start(paused=True)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    scheduler.shutdown(wait=False)
    assert jobs.keys() == {
        "pipeline",
        "poll_announcements",
        "refresh_groups",
        "reminders",
        "notify_retry",
        "expire",
        "message_retention",
        "digest",
        "study_sync",
        "slot_queue",
        "slot_converge",
        "slot_reconcile",
        "slot_inactivity",
        "qq_presence",
        "refresh_statistics",
    }
    assert jobs["slot_inactivity"].misfire_grace_time == DIGEST_MISFIRE_GRACE_SECONDS
    assert jobs["slot_queue"].func == web.context.slots.process_queue
    assert jobs["slot_converge"].func == web.context.slots.converge_instances
    assert jobs["slot_reconcile"].func == web.context.slots.reconcile
    assert jobs["slot_inactivity"].func == web.context.slots.run_inactivity
    assert jobs["qq_presence"].func == web.context.tenants.record_presence
    # 只有流水线允许重叠；槽位任务同一时刻只跑一个
    assert {job.id for job in jobs.values() if job.max_instances > 1} == {"pipeline"}
    assert jobs["pipeline"].max_instances == PIPELINE_MAX_INSTANCES


# ---------- 进程退出 ----------


async def test_exit_signal_before_serving_stops_web(web, monkeypatch) -> None:
    """启动期间就到了的退出信号，uvicorn 自己看不到，也要让看板服务随即退出。"""
    port = free_loopback_port()
    monkeypatch.setattr(web.context.settings, "web_port", port)
    exit_event = asyncio.Event()
    exit_event.set()
    await asyncio.wait_for(main_module._serve_web(web.context, exit_event), WAIT_SECONDS)  # noqa: SLF001


async def _wait_healthy(url: str, process: asyncio.subprocess.Process) -> None:
    async with asyncio.timeout(WAIT_SECONDS), httpx.AsyncClient(trust_env=False) as client:
        while True:
            assert process.returncode is None, "note-cue exited early"
            try:
                if (await client.get(url)).status_code == httpx.codes.OK:
                    return
            except httpx.TransportError:
                await asyncio.sleep(SHORT_TIMEOUT_SECONDS)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
async def test_exit_signal_runs_full_cleanup(
    tmp_path: Path, allow_loopback_port: Callable[[int], None], number: signal.Signals
) -> None:
    """收到 SIGTERM（``docker stop``）或 SIGINT（Ctrl+C）时，``context.close()`` 要执行完，退出码为 0。"""
    port = free_loopback_port()
    allow_loopback_port(port)
    # 迁移脚本按工作目录找；在临时目录里放链接，避免读到仓库根的 .env、写到真实的 data/
    for name in ("alembic.ini", "migrations"):
        (tmp_path / name).symlink_to(REPO_ROOT / name)
    env = {
        "PATH": os.environ["PATH"],
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'main.db'}",
        "SESSION_SECRET": secrets.token_urlsafe(SECRET_BYTES),
        "DASHBOARD_PASSWORD": secrets.token_urlsafe(SECRET_BYTES),
        "CALENDAR_TOKEN": secrets.token_urlsafe(SECRET_BYTES),
        "WEB_PORT": str(port),
        "ONEBOT_WS_URL": f"ws://{LOOPBACK}:{free_loopback_port()}",
        "LLBOT_WEBUI_URL": f"http://{LOOPBACK}:{free_loopback_port()}",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "note_cue.main",
        cwd=tmp_path,
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    reading = asyncio.create_task(process.stderr.read())
    try:
        await _wait_healthy(f"http://{LOOPBACK}:{port}/healthz", process)
        process.send_signal(number)
        await asyncio.wait_for(process.wait(), WAIT_SECONDS)
    finally:
        if process.returncode is None:
            process.kill()
        log = (await reading).decode()
    assert process.returncode == 0, log
    assert "tenant runtime stopped" in log and "note-cue stopped" in log
    assert "Traceback" not in log
