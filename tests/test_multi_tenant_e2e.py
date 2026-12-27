"""端到端，各接 OneBot 子进程：两个用户的数据互不混淆（R-1）、一方出故障不影响另一方（R-2）；一个用户的两个 QQ 同群。"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select

from note_cue import scheduler as scheduler_module
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind
from note_cue.dao import raw_message_dao, user_qq_dao
from note_cue.manager.llm_client import LlmCompletion
from note_cue.model.orm import NoticeItem, NotificationLog, RawMessage
from note_cue.scheduler import build_scheduler, for_each_active_user
from note_cue.service.ingest_service import IngestService
from note_cue.service.tenant_runtime import DefaultRuntimeFactory, TenantRuntime
from tests.conftest import CLASS_GROUP, NOTICE_GROUP
from tests.fakes import DEFAULT_JUDGEMENT, RuleCompleter, TestUser
from tests.fakes_llbot import runtime_of
from tests.onebot_process import MockProcess, mock_process
from tests.pipeline_support import seed_groups
from tests.test_notify_service import RecordingNotifier
from tests.test_tenant_runtime import listener_tasks, wait_until

SELF_ID_A = 800000101
SELF_ID_B = 800000102
TAG_A = "a"
TAG_B = "b"
TAGGED_ARGS = {
    TAG_A: ("--self-id", str(SELF_ID_A), "--tag", TAG_A),
    TAG_B: ("--self-id", str(SELF_ID_B), "--tag", TAG_B),
}
SLOW_INTERVAL_SECONDS = 0.3
"""逐条推送，留出「推到一半时另一方出故障」的时间。"""
STORED_MESSAGES = 12
"""每个进程入库的条数：样例 12 条，忽略群的 1 条不入库，加 1 条公告。"""
POLL_SECONDS = 0.05
WAIT_SECONDS = 30


def _rules() -> dict[str, dict[str, Any]]:
    rules = {}
    for tag in (TAG_A, TAG_B):
        # 更具体的在前：标记只加在文本开头，标题带上它才看得出事务来自谁的消息
        for keyword, title in (("奖学金", "补交成绩单"), ("程序设计竞赛", "竞赛报名"), ("开班会", "班会")):
            rules[f"[{tag}]", keyword] = {**DEFAULT_JUDGEMENT, "title": f"{tag}:{title}"}
    return rules


class TaggedCompleter(RuleCompleter):
    """按「标记 + 关键词」判断；``failing_tag`` 的消息抛预期之外的异常，模拟这个用户的流水线出错。"""

    def __init__(self) -> None:
        super().__init__({})
        self.pairs = _rules()
        self.failing_tag = ""

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        if self.failing_tag and f"[{self.failing_tag}]" in user_prompt:
            raise RuntimeError("pipeline exploded")
        tag = next(tag for tag in (TAG_A, TAG_B) if f"[{tag}]" in user_prompt)
        self.rules = {keyword: judgement for (mark, keyword), judgement in self.pairs.items() if mark == f"[{tag}]"}
        self.default = {**self.default, "title": f"{tag}:闲聊"}
        return await super().complete_json(system_prompt, user_prompt)


@dataclass(slots=True)
class Pair:
    """两个用户、各自的子进程，与装好它们的应用。"""

    context: Any
    a: TestUser
    b: TestUser
    mock_a: MockProcess
    mock_b: MockProcess
    notifier: RecordingNotifier
    completer: TaggedCompleter

    async def stored(self, user: TestUser) -> list[RawMessage]:
        async with self.context.session_factory() as session:
            return list(await session.scalars(select(RawMessage).where(RawMessage.user_id == user.id)))

    async def titles(self, user: TestUser) -> set[str]:
        async with self.context.session_factory() as session:
            return set(await session.scalars(select(NoticeItem.title).where(NoticeItem.user_id == user.id)))

    async def wait_stored(self, user: TestUser, count: int = STORED_MESSAGES) -> None:
        async with asyncio.timeout(WAIT_SECONDS):
            while len(await self.stored(user)) < count:
                await asyncio.sleep(POLL_SECONDS)

    async def wait_items(self, user: TestUser, title: str) -> None:
        async with asyncio.timeout(WAIT_SECONDS):
            while title not in await self.titles(user):
                await asyncio.sleep(POLL_SECONDS)


@pytest.fixture
async def make_pair(slot_env, make_slot_user, allow_loopback_port, groups_config) -> AsyncIterator[Any]:
    """``pair = await make_pair(interval=…)``：起好两个子进程、分好槽位，运行时还没启动。"""
    async with contextlib.AsyncExitStack() as stack:

        async def _make(interval: float = 0.0) -> Pair:
            mock_a, mock_b = await asyncio.gather(
                *(
                    stack.enter_async_context(mock_process(allow_loopback_port, *TAGGED_ARGS[tag], interval=interval))
                    for tag in (TAG_A, TAG_B)
                )
            )
            notifier, completer = RecordingNotifier(channel=NotifyChannel.EMAIL), TaggedCompleter()
            context = await slot_env(2, onebot_ws_urls={1: mock_a.url, 2: mock_b.url}).open_context(
                notifiers=[notifier], completer=completer, settings_overrides={"aggregate_window_seconds": 0}
            )
            a = await make_slot_user(context, 1, username="alice", onebot_token=mock_a.token)
            b = await make_slot_user(context, 2, username="bob", onebot_token=mock_b.token)
            for user in (a, b):
                await seed_groups(context.session_factory, user.id, groups_config)
            return Pair(context, a, b, mock_a, mock_b, notifier, completer)

        yield _make


def _assert_only_from(messages: list[RawMessage], tag: str, self_id: int) -> None:
    texts = [message.plain_text for message in messages if message.plain_text]
    assert texts and all(f"[{tag}]" in text for text in texts if any(mark in text for mark in ("[a]", "[b]")))
    # 普通消息的 id 是「标记-编号」，公告的 id 另有前缀
    assert all(f"{tag}-" in message.message_id for message in messages)
    mentioned = {
        segment["data"].get("qq")
        for message in messages
        for segment in message.segments
        if segment.get("type") == "at" and segment["data"].get("qq") != "all"
    }
    assert mentioned <= {str(self_id)}


async def test_two_users_never_mix(make_pair) -> None:
    """R-1：两套运行时各自连上，原始消息、事务、推送都只来自各自的进程。"""
    pair = await make_pair()
    context, a, b = pair.context, pair.a, pair.b
    tenants = context.tenants
    assert await tenants.start_all() == 2
    await asyncio.gather(pair.wait_stored(a), pair.wait_stored(b))
    assert tenants.online_user_ids() == {a.id, b.id} and tenants.is_online(a.id) and tenants.is_online(b.id)
    assert (tenants.require(a.id).ingest.self_id, tenants.require(b.id).ingest.self_id) == (SELF_ID_A, SELF_ID_B)

    await for_each_active_user(context, context.pipeline.run_once)()
    await for_each_active_user(context, context.notify.send_digest)()
    for user, tag, self_id in ((a, TAG_A, SELF_ID_A), (b, TAG_B, SELF_ID_B)):
        _assert_only_from(await pair.stored(user), tag, self_id)
        titles = await pair.titles(user)
        assert f"{tag}:补交成绩单" in titles and all(title.startswith(f"{tag}:") for title in titles)
        pushed = [message for message in pair.notifier.messages if message.user_id == user.id]
        assert {message.kind for message in pushed} >= {NotifyKind.IMMEDIATE, NotifyKind.DIGEST}
        other = TAG_B if tag == TAG_A else TAG_A
        assert all(f"{tag}:" in m.body or f"{tag}:" in m.title for m in pushed)
        assert not any(f"{other}:" in m.title + m.body + m.mail_body for m in pushed)
    async with context.session_factory() as session:
        rows = (await session.execute(select(NotificationLog.user_id, NotificationLog.dedup_key))).all()
    keys = {user.id: {key for user_id, key in rows if user_id == user.id} for user in (a, b)}
    # 每日摘要的去重键只含日期与渠道，两人相同，互不顶掉
    assert keys[a.id] & keys[b.id]

    await tenants.aclose()
    assert tenants.online_user_ids() == frozenset() and listener_tasks() == []


async def test_killed_process_does_not_affect_other_user(make_pair, allow_loopback_port) -> None:
    """R-2：A 的接入端被杀、反复重连期间，B 照常收消息、出事务；A 的接入端回来后自动连上。"""
    pair = await make_pair(interval=SLOW_INTERVAL_SECONDS)
    tenants = pair.context.tenants
    await tenants.start_all()
    await asyncio.gather(*(pair.wait_stored(user, 2) for user in (pair.a, pair.b)))
    await pair.mock_a.kill()
    assert len(await pair.stored(pair.b)) < STORED_MESSAGES
    await wait_until(lambda: not tenants.is_online(pair.a.id))
    await pair.wait_stored(pair.b)
    assert tenants.is_online(pair.b.id) and not tenants.is_online(pair.a.id)
    await for_each_active_user(pair.context, pair.context.pipeline.run_once)()
    assert "b:补交成绩单" in await pair.titles(pair.b)

    async with mock_process(allow_loopback_port, *TAGGED_ARGS[TAG_A], port=pair.mock_a.port, token=pair.mock_a.token):
        await wait_until(lambda: tenants.is_online(pair.a.id))
        await pair.wait_stored(pair.a)
        await tenants.stop_user(pair.a.id)
    _assert_only_from(await pair.stored(pair.a), TAG_A, SELF_ID_A)


async def test_ingest_and_pipeline_errors_stay_with_their_user(make_pair, monkeypatch, caplog) -> None:
    """R-2：A 落库抛异常、A 的流水线抛异常，B 不受影响，调度器继续跑。"""
    pair = await make_pair()
    original = IngestService._store_live

    async def store(self: IngestService, message: Any) -> Any:
        # 只放过一条，让 A 的流水线有东西可处理
        if self.user_id == pair.a.id and "1005" not in message.message_id:
            raise RuntimeError("ingest exploded")
        return await original(self, message)

    monkeypatch.setattr(IngestService, "_store_live", store)
    monkeypatch.setattr(scheduler_module, "PIPELINE_INTERVAL_SECONDS", 1)
    pair.completer.failing_tag = TAG_A
    scheduler = build_scheduler(pair.context)
    scheduler.start()
    try:
        await pair.context.tenants.start_all()
        await pair.wait_stored(pair.b)
        await pair.wait_items(pair.b, "b:补交成绩单")
        await wait_until(lambda: "pipeline exploded" in caplog.text and "ingest exploded" in caplog.text)
        assert scheduler.running and scheduler.get_job("pipeline") is not None
        assert pair.context.tenants.online_user_ids() == {pair.a.id, pair.b.id}
        # A 恢复后，积压的那条照常处理
        pair.completer.failing_tag = ""
        await pair.wait_items(pair.a, "a:补交成绩单")
        assert all(title.startswith("a:") for title in await pair.titles(pair.a))
        assert all(title.startswith("b:") for title in await pair.titles(pair.b))
    finally:
        scheduler.shutdown(wait=False)


async def test_one_failed_start_does_not_block_start_all(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    """R-2：A 的槽位网关返回 502 使 ``start`` 失败时，B 照常启动。"""
    env = slot_env(2)
    context = await env.open_context()
    a = await make_slot_user(context, 1, username="alice")
    b = await make_slot_user(context, 2, username="bob")
    env.llbot[1].failures[("GET", "/i/default/api/auth-token/status")] = (502, "bad gateway")
    original = DefaultRuntimeFactory.build

    async def build(self: DefaultRuntimeFactory, user_id: int, slot_id: int) -> TenantRuntime:
        runtime = await original(self, user_id, slot_id)
        # 缺省的建运行时不访问网关；这里加一次访问，让 502 真的发生在启动过程中
        await runtime.llbot.get_auth_token_status()
        return runtime

    monkeypatch.setattr(DefaultRuntimeFactory, "build", build)
    assert await context.tenants.start_all() == 1
    assert runtime_of(context, a.id) is None and runtime_of(context, b.id) is not None
    assert f"tenant runtime failed to start, user_id={a.id}" in caplog.text
    assert env.llbot[2].instances["default"].phase == LlbotInstancePhase.RUNNING


async def test_two_qqs_of_one_user_share_a_group(slot_env, make_slot_user, allow_loopback_port, groups_config) -> None:
    """同一个用户的两个 QQ 都在班级群，只有 QQ 2 在通知群：QQ 1 中途掉线期间由 QQ 2 收到，各条来源仍正确。"""
    shared = ("--mention-id", str(SELF_ID_B), "--group", str(CLASS_GROUP))
    args_1 = ("--self-id", str(SELF_ID_A), *shared)
    args_2 = ("--self-id", str(SELF_ID_B), *shared, "--group", str(NOTICE_GROUP))
    async with (
        mock_process(allow_loopback_port, *args_1, interval=SLOW_INTERVAL_SECONDS) as mock_1,
        mock_process(allow_loopback_port, *args_2, interval=SLOW_INTERVAL_SECONDS) as mock_2,
    ):
        context = await slot_env(2, onebot_ws_urls={1: mock_1.url, 2: mock_2.url}).open_context()
        user = await make_slot_user(context, 1, onebot_token=mock_1.token)
        await make_slot_user(context, 2, user=user, onebot_token=mock_2.token)
        await seed_groups(context.session_factory, user.id, groups_config)
        tenants = context.tenants
        assert await tenants.start_all() == 2
        await wait_until(lambda: tenants.presence(user.id).online == 2)
        await mock_1.kill()
        await wait_until(lambda: tenants.presence(user.id).online == 1)

        async def stored() -> list[RawMessage]:
            async with context.session_factory() as session:
                return list(await session.scalars(select(RawMessage).where(RawMessage.user_id == user.id)))

        async with asyncio.timeout(WAIT_SECONDS):
            while len(await stored()) < STORED_MESSAGES:
                await asyncio.sleep(POLL_SECONDS)
        rows = await stored()
        async with context.session_factory() as session:
            sources = await raw_message_dao.map_sources(session, user.id, [row.id for row in rows])
            seqs = {account.self_id: account.seq for account in await user_qq_dao.list_accounts(session, user.id)}
    both, only_second = tuple(sorted(seqs.values())), (seqs[SELF_ID_B],)
    assert len(rows) == STORED_MESSAGES
    assert {row.group_id for row in rows} == {CLASS_GROUP, NOTICE_GROUP}
    for row in rows:
        assert sources[row.id] == (both if row.group_id == CLASS_GROUP else only_second)
    assert any(row.is_at_me for row in rows)
