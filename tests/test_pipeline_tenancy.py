"""流水线按用户隔离的验收测试（多用户第一期，P 会话）。

覆盖：两个用户各自的消息只生成各自的事务与推送；一个用户没配模型 key 或费用熔断不影响另一个；
同一去重键在两个用户下互不冲突；调度遍历中一个用户抛异常不影响下一个；
配了代理的用户的模型与 Bark 请求只经代理发出，代理不通时失败且没有直连请求；QQ 私聊只发给 owner。
"""

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.notify_consts import NotifyKind
from note_cue.manager import llm_client as llm_client_module
from note_cue.manager.egress import EgressPolicy, EgressProfile, UserHttpClients
from note_cue.manager.llm_client import JsonCompleter, LlmConfig, LlmNotConfiguredError, UserLlmClients
from note_cue.manager.notifier import BarkConfig, BarkNotifier, NotifyError, NotifyMessage, QQPrivateNotifier
from note_cue.model.orm import NoticeItem, NotificationLog, RawMessage
from note_cue.scheduler import for_each_active_user
from note_cue.service.classify_service import (
    FAILURE_BUDGET_EXCEEDED,
    FAILURE_EGRESS_DENIED,
    FAILURE_NOT_CONFIGURED,
    FAILURE_REQUEST,
)
from note_cue.service.ingest_service import IngestService
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from note_cue.service.profile_service import ProfileService
from tests.fakes import DEFAULT_JUDGEMENT, ScriptedCompleter, TestUser
from tests.pipeline_support import TZ, make_classify, make_ingest
from tests.test_classify_service import _candidate
from tests.test_follow_up import SECOND, SELF_ID, SENDER, _event
from tests.test_notify_service import RecordingNotifier, _item

VALID = json.dumps(DEFAULT_JUDGEMENT, ensure_ascii=False)
NOTICE_TEXT = "明天上午九点期末考试，地点A101"
PUBLIC_IP = "93.184.216.34"
PRIVATE_IP = "10.0.0.8"
LLM_BASE_URL = "https://llm.example.com/v1"
BARK_SERVER = "https://bark.example.com"
PROXY_URL = "socks5://proxy.example.com:1080"
LLM_MODEL = "fake-model"
TOKEN_BYTES = 16
SDK_NO_RETRIES = 0
TINY_BUDGET = "0.0001"
ZERO_BUDGET = Decimal("0")
DEFAULT_BUDGET = Decimal("1")
QQ_RECIPIENT = 800000009
CHAT_COMPLETION = {
    "id": "fake",
    "object": "chat.completion",
    "created": 0,
    "model": LLM_MODEL,
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": VALID}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


async def _active_user(make_user) -> TestUser:
    return await make_user(role=Role.USER, status=UserStatus.ACTIVE)


def _pipeline(session_factory, completer, notifiers=()) -> Pipeline:
    notify = NotifyService(session_factory, list(notifiers), TZ)
    return Pipeline(
        session_factory, make_classify(session_factory, completer), ItemService(session_factory, TZ), notify, 0
    )


async def _ingest_notice(ingest: IngestService, message_id: int, text: str) -> None:
    ingest.self_id = SELF_ID
    event = _event(message_id, SENDER, now_millis() - 600 * SECOND, text, is_at_me=True)
    assert await ingest.ingest_event(event) is not None


# ---------- 两个用户各自的消息只生成各自的事务与推送 ----------


async def test_each_user_gets_only_own_items_and_pushes(
    session_factory, owner_user, make_user, profile, groups_config
) -> None:
    other = await _active_user(make_user)
    owner_ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config)
    other_ingest = await make_ingest(session_factory, other.id, profile, groups_config)
    # 同一个群号、同一个消息 id：两个用户的 QQ 都在这个群里，各自落一份
    await _ingest_notice(owner_ingest, 1, NOTICE_TEXT)
    await _ingest_notice(other_ingest, 1, NOTICE_TEXT)

    notifier = RecordingNotifier()
    pipeline = _pipeline(session_factory, ScriptedCompleter([VALID]), [notifier])
    owner_stats = await pipeline.run_once(owner_user.id)
    assert owner_stats.created == 1 and owner_stats.messages == 1
    async with session_factory() as session:
        other_pending = list(
            await session.scalars(select(RawMessage).where(RawMessage.user_id == other.id, RawMessage.is_processed))
        )
    assert other_pending == []  # 跑 owner 的流水线不会碰别人的消息

    other_stats = await pipeline.run_once(other.id)
    assert other_stats.created == 1 and other_stats.merged == 0  # 不会并到 owner 的同措辞事务上
    async with session_factory() as session:
        items = list(await session.scalars(select(NoticeItem).order_by(NoticeItem.id)))
        logs = list(await session.scalars(select(NotificationLog).order_by(NotificationLog.id)))
    assert [item.user_id for item in items] == [owner_user.id, other.id]
    assert {log.user_id for log in logs} == {owner_user.id, other.id}
    assert [message.user_id for message in notifier.messages] == [owner_user.id, other.id]
    assert [message.item_id for message in notifier.messages] == [item.id for item in items]


async def test_unbound_ingest_drops_events(session_factory) -> None:
    ingest = IngestService(session_factory, None, ProfileService(session_factory))
    ingest.self_id = SELF_ID
    event = _event(1, SENDER, now_millis(), NOTICE_TEXT, is_at_me=True)
    assert await ingest.ingest_event(event) is None
    assert ingest.retry_backlog == 0


# ---------- 一个用户没配模型 key 或费用熔断，不影响另一个 ----------


@dataclass
class PerUserCompleters:
    """按用户给出不同假客户端的工厂；没登记的用户得到「没配 key」。"""

    completers: dict[int, JsonCompleter] = field(default_factory=dict)

    def for_user(self, user_id: int) -> JsonCompleter:
        return self.completers.get(user_id) or ScriptedCompleter([LlmNotConfiguredError("no key")])


async def test_missing_key_only_affects_that_user(session_factory, owner_user, make_user) -> None:
    other = await _active_user(make_user)
    configured = ScriptedCompleter([VALID])
    service = make_classify(session_factory, PerUserCompleters({owner_user.id: configured}))
    assert (await service.classify(other.id, _candidate())).failure_reason == FAILURE_NOT_CONFIGURED
    outcome = await service.classify(owner_user.id, _candidate())
    assert outcome.judgement is not None and len(configured.calls) == 1


async def test_budget_breaker_is_per_user(session_factory, owner_user, make_user) -> None:
    other = await _active_user(make_user)
    completer = ScriptedCompleter([VALID])
    budgets = {owner_user.id: Decimal(TINY_BUDGET), other.id: DEFAULT_BUDGET}

    async def budget(user_id: int) -> Decimal:
        return budgets[user_id]

    service = make_classify(session_factory, completer, budget)
    assert (await service.classify(owner_user.id, _candidate())).judgement is not None
    # owner 的当日费用到顶，熔断只挡 owner
    assert (await service.classify(owner_user.id, _candidate())).failure_reason == FAILURE_BUDGET_EXCEEDED
    assert (await service.classify(other.id, _candidate())).judgement is not None
    budgets[other.id] = ZERO_BUDGET
    assert (await service.classify(other.id, _candidate())).failure_reason == FAILURE_BUDGET_EXCEEDED
    assert len(completer.calls) == 2


# ---------- 同一去重键在两个用户下互不冲突 ----------


async def test_same_dedup_key_for_two_users(session_factory, owner_user, make_user) -> None:
    other = await _active_user(make_user)
    await _item(session_factory, user_id=owner_user.id)
    await _item(session_factory, user_id=other.id)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    # 每日摘要的去重键是「digest:日期:渠道」，两个用户完全相同
    assert await service.send_digest(owner_user.id) == 1
    assert await service.send_digest(other.id) == 1
    assert await service.send_digest(owner_user.id) == 0
    async with session_factory() as session:
        logs = list(await session.scalars(select(NotificationLog).order_by(NotificationLog.id)))
    assert len({log.dedup_key for log in logs}) == 1
    assert [log.user_id for log in logs] == [owner_user.id, other.id]
    assert [message.user_id for message in notifier.messages] == [owner_user.id, other.id]


async def test_user_cannot_push_or_retry_others_items(session_factory, owner_user, make_user) -> None:
    other = await _active_user(make_user)
    item_id = await _item(session_factory, user_id=owner_user.id)
    notifier = RecordingNotifier()
    service = NotifyService(session_factory, [notifier], TZ)
    assert await service.notify_item(other.id, item_id, NotifyKind.IMMEDIATE) == 0
    assert await service.send_reminders(other.id) == 0
    assert await service.retry_failed(other.id) == 0
    assert notifier.messages == []
    assert await ItemService(session_factory, TZ).expire_items(other.id) == 0


# ---------- 调度遍历：一个用户抛异常不影响下一个 ----------


async def test_scheduler_continues_after_user_failure(session_factory, owner_user, make_user, caplog) -> None:
    other = await _active_user(make_user)
    await make_user(role=Role.USER, status=UserStatus.DISABLED)
    visited: list[int] = []

    async def job(user_id: int) -> None:
        visited.append(user_id)
        if user_id == owner_user.id:
            raise RuntimeError("boom")

    await for_each_active_user(SimpleNamespace(session_factory=session_factory), job)()
    assert visited == [owner_user.id, other.id]  # 停用账号不跑；owner 出错后照常跑下一个
    assert "scheduled job failed" in caplog.text


async def test_pipeline_run_for_one_user_failing_keeps_other_running(
    session_factory, owner_user, make_user, profile, groups_config
) -> None:
    other = await _active_user(make_user)
    await _ingest_notice(await make_ingest(session_factory, other.id, profile, groups_config), 1, NOTICE_TEXT)

    class FailingForOwner(PerUserCompleters):
        def for_user(self, user_id: int) -> JsonCompleter:
            if user_id == owner_user.id:
                raise RuntimeError("factory crashed")
            return ScriptedCompleter([VALID])

    await _ingest_notice(await make_ingest(session_factory, owner_user.id, profile, groups_config), 1, NOTICE_TEXT)
    pipeline = _pipeline(session_factory, FailingForOwner())
    await for_each_active_user(SimpleNamespace(session_factory=session_factory), pipeline.run_once)()
    async with session_factory() as session:
        items = list(await session.scalars(select(NoticeItem)))
    assert [item.user_id for item in items] == [other.id]


# ---------- 出口代理：配了代理只经代理发出，代理不通不回落直连 ----------


@dataclass
class EgressRecorder:
    """假传输层工厂：记录每个请求是否经代理；``is_proxy_down`` 时经代理的请求一律连不上。"""

    is_proxy_down: bool = False
    requests: list[tuple[bool, str]] = field(default_factory=list)

    def __call__(self, proxy: httpx.Proxy | None) -> httpx.AsyncBaseTransport:
        is_proxied = proxy is not None

        def handler(request: httpx.Request) -> httpx.Response:
            if is_proxied and self.is_proxy_down:
                raise httpx.ConnectError("proxy unreachable", request=request)
            self.requests.append((is_proxied, request.url.host))
            if request.url.host == httpx.URL(BARK_SERVER).host:
                return httpx.Response(200, json={"code": 200})
            return httpx.Response(200, json=CHAT_COMPLETION)

        return httpx.MockTransport(handler)


@dataclass
class EgressWorld:
    """一套按用户的出口：代理设置、受信用户、HTTP 客户端、模型客户端与 Bark 渠道。"""

    recorder: EgressRecorder
    http_clients: UserHttpClients
    llm: UserLlmClients
    bark: BarkNotifier
    proxies: dict[int, str]


def _egress_world(trusted_ids: set[int], proxies: dict[int, str], resolve_to: Callable[[str], str]) -> EgressWorld:
    async def resolver(host: str, _port: int) -> list[str]:
        return [resolve_to(host)]

    async def profile(user_id: int) -> EgressProfile:
        return EgressProfile(proxies.get(user_id, ""), user_id in trusted_ids)

    async def is_trusted(user_id: int) -> bool:
        return user_id in trusted_ids

    async def llm_config(_user_id: int) -> LlmConfig:
        return LlmConfig(secrets.token_urlsafe(TOKEN_BYTES), LLM_BASE_URL, LLM_MODEL)

    async def bark_config(_user_id: int) -> BarkConfig:
        return BarkConfig(BARK_SERVER, secrets.token_urlsafe(TOKEN_BYTES))

    recorder = EgressRecorder()
    policy = EgressPolicy(resolver=resolver)
    http_clients = UserHttpClients(profile, policy, transport_factory=recorder)
    llm = UserLlmClients(llm_config, http_clients.for_user, policy, is_trusted)
    bark = BarkNotifier(bark_config, http_clients.for_user, policy, is_trusted)
    return EgressWorld(recorder, http_clients, llm, bark, proxies)


def _public(_host: str) -> str:
    return PUBLIC_IP


@pytest.fixture
def no_sdk_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """代理不通时 SDK 不要退避重试，测试不必等。"""
    monkeypatch.setattr(llm_client_module, "SDK_MAX_RETRIES", SDK_NO_RETRIES)


async def test_proxy_user_requests_only_go_through_proxy(session_factory, make_user, no_sdk_retries) -> None:
    proxied, direct = await _active_user(make_user), await _active_user(make_user)
    world = _egress_world(set(), {proxied.id: PROXY_URL}, _public)
    service = make_classify(session_factory, world.llm)
    try:
        assert (await service.classify(proxied.id, _candidate())).judgement is not None
        assert await world.bark.send(NotifyMessage("t", "b", NotifyKind.TEST, proxied.id)) is True
        assert world.recorder.requests == [(True, httpx.URL(LLM_BASE_URL).host), (True, httpx.URL(BARK_SERVER).host)]

        # 没配代理的用户直连，不受影响
        world.recorder.requests.clear()
        assert (await service.classify(direct.id, _candidate())).judgement is not None
        assert await world.bark.send(NotifyMessage("t", "b", NotifyKind.TEST, direct.id)) is True
        assert [is_proxied for is_proxied, _ in world.recorder.requests] == [False, False]
    finally:
        await world.http_clients.aclose()


async def test_proxy_down_fails_without_direct_fallback(session_factory, make_user, no_sdk_retries) -> None:
    proxied, direct = await _active_user(make_user), await _active_user(make_user)
    world = _egress_world(set(), {proxied.id: PROXY_URL}, _public)
    world.recorder.is_proxy_down = True
    service = make_classify(session_factory, world.llm)
    try:
        outcome = await service.classify(proxied.id, _candidate())
        assert outcome.failure_reason == FAILURE_REQUEST and outcome.is_transient
        with pytest.raises(NotifyError):
            await world.bark.send(NotifyMessage("t", "b", NotifyKind.TEST, proxied.id))
        assert world.recorder.requests == []  # 一条直连请求都没有发出

        assert (await service.classify(direct.id, _candidate())).judgement is not None
        assert [is_proxied for is_proxied, _ in world.recorder.requests] == [False]
    finally:
        await world.http_clients.aclose()


async def test_private_llm_or_bark_address_is_refused_for_non_owner(
    session_factory, owner_user, make_user, no_sdk_retries
) -> None:
    other = await _active_user(make_user)
    world = _egress_world({owner_user.id}, {}, lambda _host: PRIVATE_IP)
    service = make_classify(session_factory, world.llm)
    try:
        outcome = await service.classify(other.id, _candidate())
        assert outcome.failure_reason == FAILURE_EGRESS_DENIED and not outcome.is_transient
        with pytest.raises(NotifyError):
            await world.bark.send(NotifyMessage("t", "b", NotifyKind.TEST, other.id))
        assert world.recorder.requests == []
        # owner 自部署时模型、Bark 常在局域网，不受内网限制
        assert (await service.classify(owner_user.id, _candidate())).judgement is not None
        assert await world.bark.send(NotifyMessage("t", "b", NotifyKind.TEST, owner_user.id)) is True
    finally:
        await world.http_clients.aclose()


async def test_proxy_change_switches_client(session_factory, make_user, no_sdk_retries) -> None:
    user = await _active_user(make_user)
    world = _egress_world(set(), {}, _public)
    service = make_classify(session_factory, world.llm)
    try:
        assert (await service.classify(user.id, _candidate())).judgement is not None
        world.proxies[user.id] = PROXY_URL
        assert (await service.classify(user.id, _candidate())).judgement is not None
        assert [is_proxied for is_proxied, _ in world.recorder.requests] == [False, True]
    finally:
        await world.http_clients.aclose()


# ---------- QQ 私聊第一期只发给 owner ----------


async def test_qq_private_push_only_for_owner() -> None:
    sent: list[tuple[int, str]] = []

    async def send(qq: int, text: str) -> None:
        sent.append((qq, text))

    owner_id, other_id = 1, 2
    notifier = QQPrivateNotifier(send, QQ_RECIPIENT, owner_id)
    assert await notifier.send(NotifyMessage("t", "b", NotifyKind.TEST, other_id)) is False
    assert await notifier.send(NotifyMessage("t", "b", NotifyKind.TEST, owner_id)) is True
    assert sent == [(QQ_RECIPIENT, "t\nb")]
    assert (
        await QQPrivateNotifier(send, QQ_RECIPIENT, None).send(NotifyMessage("t", "b", NotifyKind.TEST, owner_id))
        is False
    )
