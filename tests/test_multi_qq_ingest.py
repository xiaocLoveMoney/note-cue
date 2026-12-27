"""一个账号几个 QQ 的采集：同群去重与来源、「@我」、各自补漏、公告分工、换号时的归属、落库锁。

对应 ``CONTRACT-P2-multi-qq.md`` 的「采集、归属与去重」与「归属的边界」。全部用进程内假 OneBot。
"""

import asyncio
import gc
from typing import Any

import pytest
from sqlalchemy import func, select

from note_cue.clock import now_millis
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.onebot_consts import HISTORY_FETCH_COUNT, ActionName
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import group_dao, item_dao, qq_slot_dao, raw_message_dao, user_qq_dao
from note_cue.dao.errors import DAOError
from note_cue.dao.user_qq_dao import GroupMember
from note_cue.manager.onebot_client import OneBotError
from note_cue.model.orm import GroupInfo, NoticeItem, RawMessage
from note_cue.service.announcement_duty import assigned_groups
from note_cue.service.ingest_locks import IngestLocks
from note_cue.service.ingest_service import IngestService
from note_cue.service.profile_service import ProfileService
from note_cue.service.sync_service import DuplicateQqError, SyncService
from tests.fakes import DEFAULT_JUDGEMENT, RuleCompleter
from tests.test_ingest_hardening import FakeOneBot, _history, _message

QQ_1, QQ_2, QQ_3 = 800000001, 800000002, 800000003
GROUP_A, GROUP_B = 900000001, 900000002
WINDOW_MILLIS = 120_000
RETCODE_FAILED = 1400
STEP_SECONDS = 0.02


class NoticeOneBot(FakeOneBot):
    """会返回公告的假 OneBot；``failing_actions`` 里的动作按失败回应。"""

    def __init__(self, history: dict[int, list[dict[str, Any]]], self_id: int) -> None:
        super().__init__(history, login_info={"user_id": self_id})
        self.notices: dict[int, list[dict[str, Any]]] = {}
        self.fails_paging = False

    async def call(self, action: ActionName | str, params: dict[str, Any] | None = None) -> Any:
        result = await super().call(action, params)
        if action == ActionName.GET_GROUP_NOTICE:
            return self.notices.get((params or {})["group_id"], [])
        is_paging = action == ActionName.GET_GROUP_MSG_HISTORY and "message_seq" in (params or {})
        if self.fails_paging and is_paging:
            raise OneBotError(str(action), RETCODE_FAILED, "timeout")
        return result

    def notice_calls(self) -> list[int]:
        return [params["group_id"] for action, params in self.calls if action == ActionName.GET_GROUP_NOTICE]


class Account:
    """一个账号与它的几个 QQ：各自的接入、同步服务与假 OneBot，共用一份锁，与运行时工厂的装配一致。"""

    def __init__(self, context, user, window_millis: int = 0) -> None:
        self.context, self.user = context, user
        self._locks = IngestLocks()
        self._window_millis = window_millis
        self.syncs: dict[int, SyncService] = {}
        self.ingests: dict[int, IngestService] = {}
        self.clients: dict[int, NoticeOneBot] = {}

    def is_slot_online(self, slot_id: int) -> bool:
        return slot_id in self.syncs and self.syncs[slot_id].is_connected

    async def login(self, slot_id: int, self_id: int, history: dict[int, list[dict[str, Any]]]) -> NoticeOneBot:
        """槽位连上并登录；``history`` 的键就是这个 QQ 所在的群。重复调用等同断线重连。"""
        if slot_id not in self.syncs:
            factory = self.context.session_factory
            ingest = IngestService(
                factory, self.user.id, ProfileService(factory), self._window_millis, slot_id=slot_id, locks=self._locks
            )
            self.ingests[slot_id], self.syncs[slot_id] = ingest, SyncService(ingest)
            self.syncs[slot_id].is_slot_online = self.is_slot_online
        self.clients[slot_id] = client = NoticeOneBot(history, self_id)
        await self.syncs[slot_id].on_connected(client)
        return client

    async def logout(self, slot_id: int) -> None:
        user_qqs = self.context.user_qqs
        user_qq_id = await user_qqs.bound_account_id(slot_id, self.user.id)
        assert user_qq_id is not None and await user_qqs.unbind_slot(slot_id, self.user.id, user_qq_id)

    async def set_tier(self, group_id: int, tier: GroupTier) -> None:
        async with self.context.session_factory() as session:
            await group_dao.insert_if_absent(
                session, self.user.id, group_id, name="", note="", tier=tier, now=now_millis()
            )
            group = await group_dao.get_group(session, self.user.id, group_id)
            group.tier = tier
            await session.commit()

    async def rows(self) -> dict[str, RawMessage]:
        async with self.context.session_factory() as session:
            rows = await session.scalars(select(RawMessage).where(RawMessage.user_id == self.user.id))
            return {row.message_id: row for row in rows}

    async def sources(self) -> dict[str, tuple[int, ...]]:
        """消息 id → 来源 QQ 的账号内编号。"""
        rows = await self.rows()
        async with self.context.session_factory() as session:
            sources = await raw_message_dao.map_sources(session, self.user.id, [row.id for row in rows.values()])
        return {message_id: sources.get(row.id, ()) for message_id, row in rows.items()}

    async def cursor(self, seq: int, group_id: int = GROUP_A) -> int:
        async with self.context.session_factory() as session:
            account = await user_qq_dao.get_by_seq(session, self.user.id, seq)
            return await user_qq_dao.get_last_message_seq(session, account.id, group_id)


@pytest.fixture
async def account(slot_env, make_slot_user) -> Account:
    """占着 1、2 号槽位的账号，还没登录。"""
    context = await slot_env(3).open_context()
    user = await make_slot_user(context, 1)
    await make_slot_user(context, 2, user=user)
    return Account(context, user, WINDOW_MILLIS)


def _event(seq: int, body: str = "周五交材料", *, at: int | None = None, group_id: int = GROUP_A, **extra: Any):
    segments = [{"type": "at", "data": {"qq": str(at)}}] if at is not None else []
    segments.append({"type": "text", "data": {"text": body}})
    return _message(seq, now_millis() // MILLIS_PER_SECOND, body, group_id=group_id, segments=segments, **extra)


# ---------------------------------------------------------------- 去重与来源


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
async def test_shared_group_stores_one_row_with_both_sources(account, order) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    event = _event(1)
    stored = [await account.ingests[slot_id].ingest_event(event) for slot_id in order]
    assert stored[0] is not None and stored[1] is None
    assert await account.sources() == {"1": (1, 2)}


async def test_simultaneous_arrivals_store_one_row(account) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    events = [_event(seq) for seq in range(1, 11)]

    async def deliver(slot_id: int) -> int:
        return sum([await account.ingests[slot_id].ingest_event(event) is not None for event in events])

    assert sum(await asyncio.gather(deliver(1), deliver(2))) == len(events)
    assert await account.sources() == {str(seq): (1, 2) for seq in range(1, 11)}


@pytest.mark.parametrize("is_live_first", [True, False])
async def test_live_and_history_of_two_qqs_meet_in_one_row(account, is_live_first) -> None:
    """一个 QQ 实时收到、另一个从历史里拉到同一条，两种次序都只有一行。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    event = _event(1)
    if is_live_first:
        await account.ingests[1].ingest_event(event)
        await account.login(2, QQ_2, {GROUP_A: [event]})
    else:
        await account.login(2, QQ_2, {GROUP_A: [event]})
        await account.ingests[1].ingest_event(event)
    assert await account.sources() == {"1": (1, 2)}


@pytest.mark.parametrize("seq", [None, 0])
async def test_message_without_seq_is_still_deduplicated(account, seq) -> None:
    """去重只看 ``message_id``：序号缺失或为 0 时照样合并，不同的消息也不会被并到一起。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    for message_id in (1, 2):
        event = {**_event(message_id), "message_seq": seq}
        for ingest in account.ingests.values():
            await ingest.ingest_event(event)
    assert await account.sources() == {"1": (1, 2), "2": (1, 2)}
    assert await account.cursor(1) == 0


async def test_each_group_belongs_to_its_own_qq(account) -> None:
    """只有 QQ 1 在甲群、只有 QQ 2 在乙群。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_B: []})
    await account.ingests[1].ingest_event(_event(1))
    await account.ingests[2].ingest_event(_event(2, group_id=GROUP_B))
    assert await account.sources() == {"1": (1,), "2": (2,)}


async def test_offline_or_suspended_qq_still_counts_as_member(account) -> None:
    """QQ 2 掉线、槽位暂停后，同群的 QQ 1 收到的仍归两个。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    client = await account.login(2, QQ_2, {GROUP_A: []})
    client.is_connected = False
    await account.ingests[1].ingest_event(_event(1))
    await account.context.slots.suspend(2)
    await account.ingests[1].ingest_event(_event(2))
    assert await account.sources() == {"1": (1, 2), "2": (1, 2)}


async def test_leaving_keeps_old_sources_and_drops_new_ones(account) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    client = await account.login(2, QQ_2, {GROUP_A: [], GROUP_B: []})
    await account.ingests[1].ingest_event(_event(1))
    client.history = {GROUP_B: []}
    await account.syncs[2].refresh_groups()
    await account.ingests[1].ingest_event(_event(2))
    assert await account.sources() == {"1": (1, 2), "2": (1,)}


async def test_joining_later_does_not_claim_earlier_messages(account) -> None:
    """后来进群的 QQ 不补进群前的；别的 QQ 重新拉到旧消息时也不会替它补上。"""
    history = _history(2, start_seq=1, group_id=GROUP_A)
    await account.login(1, QQ_1, {GROUP_A: history})
    client = await account.login(2, QQ_2, {GROUP_B: []})
    client.history = {GROUP_A: [], GROUP_B: []}
    await account.syncs[2].refresh_groups()
    await account.login(1, QQ_1, {GROUP_A: history})
    await account.ingests[1].ingest_event(_event(3))
    assert await account.sources() == {"1": (1,), "2": (1,), "3": (1, 2)}


@pytest.mark.parametrize("leave", ["logout", "switch"])
async def test_retired_qq_keeps_history_only(account, leave) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    await account.ingests[1].ingest_event(_event(1))
    if leave == "logout":
        await account.logout(2)
        expected = (1,)
    else:
        await account.login(2, QQ_3, {GROUP_A: []})
        expected = (1, 3)
    await account.ingests[1].ingest_event(_event(2))
    assert await account.sources() == {"1": (1, 2), "2": expected}


async def test_two_users_in_one_group_stay_apart(account, make_slot_user) -> None:
    """另一个用户的 QQ 也在同一个群：各存各的，来源不出账号。"""
    stranger = Account(account.context, await make_slot_user(account.context, 3))
    await account.login(1, QQ_1, {GROUP_A: []})
    await stranger.login(3, QQ_2, {GROUP_A: []})
    event = _event(1, at=QQ_2)
    await account.ingests[1].ingest_event(event)
    await stranger.ingests[3].ingest_event(event)
    assert await account.sources() == await stranger.sources() == {"1": (1,)}
    # 别人的号被 @，不算 @我
    assert not (await account.rows())["1"].is_at_me and (await stranger.rows())["1"].is_at_me


async def test_same_notice_in_two_groups_becomes_one_item_of_both(slot_env, make_slot_user) -> None:
    """QQ 1 在甲群、QQ 2 在乙群收到同文通知：合并成一条事项，来源是两个 QQ。"""
    completer = RuleCompleter({"奖学金": {**DEFAULT_JUDGEMENT, "title": "补交成绩单"}})
    context = await slot_env(2).open_context(completer=completer, settings_overrides={"aggregate_window_seconds": 0})
    account = Account(context, await make_slot_user(context, 1))
    await make_slot_user(context, 2, user=account.user)
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_B: []})
    body = "奖学金申请材料还缺成绩单，请尽快交到学院办公室302"
    all_members = [{"type": "at", "data": {"qq": "all"}}, {"type": "text", "data": {"text": body}}]
    now_seconds = now_millis() // MILLIS_PER_SECOND
    for slot_id, group_id in ((1, GROUP_A), (2, GROUP_B)):
        message = _message(slot_id, now_seconds, body, group_id=group_id, segments=all_members)
        await account.ingests[slot_id].ingest_event(message)
    await context.pipeline.run_once(account.user.id)
    async with context.session_factory() as session:
        item_ids = list(await session.scalars(select(NoticeItem.id).where(NoticeItem.user_id == account.user.id)))
        assert len(item_ids) == 1
        assert await item_dao.map_item_qq_seqs(session, account.user.id, item_ids) == {item_ids[0]: (1, 2)}


# ---------------------------------------------------------------- @我


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
async def test_mention_of_any_own_qq_counts(account, order) -> None:
    await account.set_tier(GROUP_A, GroupTier.NOTICE_ONLY)
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    for slot_id in order:
        await account.ingests[slot_id].ingest_event(_event(1, at=QQ_2))
    row = (await account.rows())["1"]
    assert row.is_at_me and row.prefilter_result == PrefilterResult.DIRECT


async def test_mention_counts_while_that_qq_is_offline(account) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    (await account.login(2, QQ_2, {GROUP_A: []})).is_connected = False
    await account.ingests[1].ingest_event(_event(1, at=QQ_2))
    assert (await account.rows())["1"].is_at_me


async def test_mention_is_recovered_when_that_qq_logs_in_later(account) -> None:
    """QQ 2 第一次登录之前，@它的消息已由 QQ 1 落库并丢弃；它补漏时改记为「@我」，前情一并带上。"""
    await account.set_tier(GROUP_A, GroupTier.NOTICE_ONLY)
    await account.login(1, QQ_1, {GROUP_A: []})
    lead_in, mention = _event(1, "明天下午三点 A301 开会"), _event(2, "记得来", at=QQ_2)
    for event in (lead_in, mention):
        await account.ingests[1].ingest_event(event)
    assert {row.prefilter_result for row in (await account.rows()).values()} == {PrefilterResult.DROPPED_TIER}

    await account.login(2, QQ_2, {GROUP_A: [lead_in, mention]})
    rows = await account.rows()
    assert rows["2"].is_at_me and rows["2"].prefilter_result == PrefilterResult.DIRECT
    assert rows["1"].prefilter_result == PrefilterResult.LEAD_IN and not rows["1"].is_at_me


@pytest.mark.parametrize("changed", [{"message_seq": 9}, {"user_id": 1000009}, {"time": 1_700_000_000}, {}])
async def test_mention_needs_the_same_message(account, changed) -> None:
    """编号相同但序号、发送者或时间不同的不是同一条：原来那条不改记为「@我」。时间只在序号缺失时比较。"""
    await account.set_tier(GROUP_A, GroupTier.NOTICE_ONLY)
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    event = _event(1, "随便聊聊")
    await account.ingests[1].ingest_event(event)
    forged = {**_event(1, at=QQ_2), "time": event["time"], "message_seq": None, **changed}
    if "user_id" in changed:
        forged["sender"] = {**event["sender"], "user_id": changed["user_id"]}
    await account.ingests[2].ingest_event(forged)
    row = (await account.rows())["1"]
    assert row.is_at_me is (not changed) and row.plain_text == "随便聊聊"


async def test_disowned_qq_is_no_longer_me(account) -> None:
    """停用的号标为「不再是我的号」之后，@ 它不算「@我」；改回来，或重新登录，又算。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    user_qqs, user_id = account.context.user_qqs, account.user.id
    assert not await user_qqs.set_disowned(user_id, 2, True)
    await account.logout(2)
    expected = {}
    for seq, is_disowned in enumerate((False, True, False, True), start=1):
        assert await user_qqs.set_disowned(user_id, 2, is_disowned)
        await account.ingests[1].ingest_event(_event(seq, at=QQ_2))
        expected[str(seq)] = not is_disowned
    await account.login(2, QQ_2, {GROUP_A: []})
    assert not (await user_qqs.list_accounts(user_id))[1].is_disowned
    await account.ingests[1].ingest_event(_event(5, at=QQ_2))
    assert {key: row.is_at_me for key, row in (await account.rows()).items()} == expected | {"5": True}


async def test_unbind_leaves_the_next_holder_alone(account, make_slot_user) -> None:
    """退出登录等 LLBot 时槽位换了人，或已换登别的号：不动现在的绑定。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    user_qqs = account.context.user_qqs
    old_id = await user_qqs.bound_account_id(1, account.user.id)
    assert await user_qqs.bound_account_id(1, account.user.id + 1) is None
    await account.login(1, QQ_3, {GROUP_A: []})
    assert not await user_qqs.unbind_slot(1, account.user.id, old_id)
    new_id = await user_qqs.bound_account_id(1, account.user.id)
    assert new_id not in (None, old_id)
    assert not await user_qqs.unbind_slot(1, account.user.id + 1, new_id)
    await account.ingests[1].ingest_event(_event(1))
    assert await account.sources() == {"1": (2,)}


async def test_processed_message_is_not_reopened(account) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    event = _event(1, at=QQ_2)
    raw_id = await account.ingests[1].ingest_event(event)
    async with account.context.session_factory() as session:
        await raw_message_dao.mark_processed(session, account.user.id, [raw_id], now_millis())
        await session.commit()
    await account.login(2, QQ_2, {GROUP_A: [event]})
    row = (await account.rows())["1"]
    assert row.is_processed and not row.is_at_me and await account.sources() == {"1": (1, 2)}


async def test_mark_at_me_is_limited_to_the_owner(account, make_user) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    raw_id = await account.ingests[1].ingest_event(_event(1))
    stranger = await make_user()
    async with account.context.session_factory() as session:
        for user_id, expected in ((stranger.id, False), (account.user.id, True), (account.user.id, False)):
            changed = await raw_message_dao.mark_at_me(session, user_id, raw_id, PrefilterResult.DIRECT, now_millis())
            assert changed is expected


# ---------------------------------------------------------------- 各自补漏


async def test_alternating_outages_leave_no_gap(account) -> None:
    """陷阱 3：QQ 1、QQ 2 先后掉线再恢复，各按自己的进度补齐，超过一页也不漏。"""
    history = _history(HISTORY_FETCH_COUNT * 4, start_seq=1, group_id=GROUP_A)
    quarter = HISTORY_FETCH_COUNT
    await account.login(1, QQ_1, {GROUP_A: history[:1]})
    await account.login(2, QQ_2, {GROUP_A: history[:1]})
    # QQ 1 掉线，QQ 2 收到一条很靠后的；随后 QQ 2 也掉线，期间谁都没收到
    await account.ingests[2].ingest_event(history[quarter])
    assert (await account.cursor(1), await account.cursor(2)) == (1, quarter + 1)

    await account.login(1, QQ_1, {GROUP_A: history[: quarter * 3]})
    assert set(await account.rows()) == {str(message["message_id"]) for message in history[: quarter * 3]}
    await account.login(2, QQ_2, {GROUP_A: history})
    assert set((await account.sources()).values()) == {(1, 2)}
    assert len(await account.rows()) == len(history)
    assert (await account.cursor(1), await account.cursor(2)) == (quarter * 3, len(history))


async def test_live_message_during_reconnect_does_not_hide_the_gap(account) -> None:
    """重连后、补漏之前先到的实时消息不能把游标推过缺口。"""
    history = _history(HISTORY_FETCH_COUNT * 3, start_seq=1, group_id=GROUP_A)
    await account.login(1, QQ_1, {GROUP_A: history[:1]})
    sync, ingest = account.syncs[1], account.ingests[1]
    client = NoticeOneBot({GROUP_A: history}, QQ_1)
    original = client.call

    async def call(action, params=None):
        if action == ActionName.GET_LOGIN_INFO:
            await ingest.ingest_event(history[-1])
        return await original(action, params)

    client.call = call
    await sync.on_connected(client)
    assert len(await account.rows()) == len(history)
    assert await account.cursor(1) == len(history)
    # 补完之后，实时消息照常推进
    await ingest.ingest_event(_event(len(history) + 1))
    assert await account.cursor(1) == len(history) + 1


@pytest.mark.parametrize("failure", ["paging", "database"])
async def test_failed_backfill_is_retried_on_next_connect(account, monkeypatch, failure) -> None:
    """补漏中途失败：游标留在原处，其间的实时消息也不推进它，下次连上补齐。"""
    history = _history(HISTORY_FETCH_COUNT * 3, start_seq=1, group_id=GROUP_A)
    await account.login(1, QQ_1, {GROUP_A: history[:1]})
    client = NoticeOneBot({GROUP_A: history[:-1]}, QQ_1)
    with monkeypatch.context() as patch:
        if failure == "paging":
            client.fails_paging = True
        else:

            async def broken(*_args: Any, **_kwargs: Any) -> int:
                raise DAOError("ingest_history failed")

            patch.setattr(account.ingests[1], "ingest_history", broken)
        await account.syncs[1].on_connected(client)
    await account.ingests[1].ingest_event(history[-1])
    assert await account.cursor(1) == 1 and len(await account.rows()) < len(history)
    await account.login(1, QQ_1, {GROUP_A: history})
    assert len(await account.rows()) == len(history) and await account.cursor(1) == len(history)


# ---------------------------------------------------------------- 公告


def test_duty_goes_to_the_first_online_member() -> None:
    members = {GROUP_A: (GroupMember(11, 2), GroupMember(12, 1)), GROUP_B: (GroupMember(12, 1),)}
    groups = [GROUP_B, GROUP_A]

    def assigned(slot_id: int, online: set[int]) -> list[int]:
        return assigned_groups(groups, members, slot_id, online.__contains__)

    assert (assigned(2, {1, 2}), assigned(1, {1, 2})) == ([GROUP_A], [GROUP_B])
    assert (assigned(2, {1}), assigned(1, {1})) == ([], groups)
    assert assigned_groups([GROUP_A], {}, 1, lambda _slot_id: True) == []


async def test_announcements_are_polled_by_one_qq_and_handed_over(account) -> None:
    first = await account.login(1, QQ_1, {GROUP_A: []})
    second = await account.login(2, QQ_2, {GROUP_A: [], GROUP_B: []})
    notice = {"notice_id": "n1", "publish_time": now_millis() // MILLIS_PER_SECOND, "message": {"text": "考试安排"}}
    first.notices = second.notices = {GROUP_A: [notice]}

    async def poll() -> tuple[list[int], list[int]]:
        for client in (first, second):
            client.calls.clear()
        for sync in account.syncs.values():
            await sync.poll_announcements()
        return first.notice_calls(), second.notice_calls()

    assert await poll() == ([GROUP_A], [GROUP_B])
    # 公告只由 QQ 1 拉到，来源仍是同群的两个
    assert list((await account.sources()).values()) == [(1, 2)]
    first.is_connected = False
    assert await poll() == ([], [GROUP_A, GROUP_B])
    first.is_connected = True
    assert await poll() == ([GROUP_A], [GROUP_B])
    assert len(await account.rows()) == 1


async def test_group_members_only_cover_own_occupied_slots(account, make_slot_user) -> None:
    stranger = Account(account.context, await make_slot_user(account.context, 3))
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: [], GROUP_B: []})
    await stranger.login(3, QQ_1, {GROUP_A: []})
    async with account.context.session_factory() as session:
        members = await user_qq_dao.map_group_members(session, account.user.id)
        for group_id, in_group in members.items():
            ids = await user_qq_dao.list_group_member_ids(session, account.user.id, group_id)
            assert [member.user_qq_id for member in in_group] == ids
    slots = {group_id: [member.slot_id for member in in_group] for group_id, in_group in members.items()}
    assert slots == {GROUP_A: [1, 2], GROUP_B: [2]}


async def test_registry_wires_locks_and_presence(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    user = await make_slot_user(context, 1, start=True)
    await make_slot_user(context, 2, user=user, start=True)
    first, second = context.tenants.for_user(user.id)
    assert first.ingest._locks is second.ingest._locks  # noqa: SLF001 -- 只有共用同一份，两个 QQ 之间才互斥
    assert first.sync.is_slot_online(1) is False


# ---------------------------------------------------------------- 换号


async def test_events_of_a_new_qq_wait_for_login(account) -> None:
    """换号重连后、拿到登录信息之前到达的事件，不记到旧号名下。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    ingest = account.ingests[1]
    assert await ingest.ingest_event(_event(1, self_id=QQ_2)) is None
    # 旧号迟到的一条照常落库，不会把新号的一起带出来
    assert await ingest.ingest_event(_event(2, self_id=QQ_1)) is not None
    assert await account.sources() == {"2": (1,)}
    await account.login(1, QQ_2, {GROUP_A: []})
    assert await account.sources() == {"1": (2,), "2": (1,)}


async def test_retry_keeps_the_original_source(account, monkeypatch) -> None:
    """落库失败的消息在换号之后才重试成功，仍记到收到它的那个号名下。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    ingest = account.ingests[1]

    async def broken(*_args: Any) -> None:
        raise DAOError("insert_ignore_duplicate failed")

    with monkeypatch.context() as patch:
        patch.setattr(raw_message_dao, "insert_ignore_duplicate", broken)
        await ingest.ingest_event(_event(1))
    await account.login(1, QQ_2, {GROUP_B: []})
    assert await ingest.retry_failed() == 1
    await ingest.close()
    assert await account.sources() == {"1": (1,)}


async def test_refresh_notices_a_switch_without_reconnect(account) -> None:
    client = await account.login(1, QQ_1, {GROUP_A: []})
    client.login_info = {"user_id": QQ_2}
    await account.ingests[1].ingest_event(_event(1, self_id=QQ_2))
    assert await account.syncs[1].refresh_groups() == 1
    assert account.ingests[1].self_id == QQ_2 and account.syncs[1].is_connected
    assert await account.sources() == {"1": (2,)}


async def test_refresh_detects_a_duplicate_and_recovers(account) -> None:
    await account.login(1, QQ_1, {GROUP_A: []})
    client = await account.login(2, QQ_2, {GROUP_A: []})
    client.login_info = {"user_id": QQ_1}
    with pytest.raises(DuplicateQqError):
        await account.syncs[2].refresh_groups()
    assert not account.syncs[2].is_connected and account.syncs[2].duplicate_ordinal == 1
    await account.logout(1)
    assert await account.syncs[2].refresh_groups() == 1
    assert account.syncs[2].is_connected and account.syncs[2].duplicate_ordinal is None


# ---------------------------------------------------------------- 锁


async def test_locks_are_shared_per_key_and_released() -> None:
    locks = IngestLocks()
    held = locks.for_group(1, GROUP_A)
    assert locks.for_group(1, GROUP_A) is held
    others = [locks.for_group(1, GROUP_B), locks.for_group(2, GROUP_A), locks.for_account(1), locks.for_account(2)]
    assert len({id(lock) for lock in (held, *others)}) == 5
    del held, others
    gc.collect()
    assert len(locks._locks) == 0  # noqa: SLF001 -- 不用的锁要能回收，否则随群数无限增长


async def test_forward_fetch_does_not_hold_the_group_lock(account) -> None:
    """QQ 1 取合并转发时卡住，QQ 2 仍能往同一个群落库。"""
    await account.login(1, QQ_1, {GROUP_A: []})
    await account.login(2, QQ_2, {GROUP_A: []})
    entered, gate = asyncio.Event(), asyncio.Event()

    async def slow(_forward_id: str) -> list[dict[str, Any]]:
        entered.set()
        await gate.wait()
        return [{"content": "年级大会"}]

    account.ingests[1].forward_resolver = slow
    forward = _event(1)
    forward["message"] = [{"type": "forward", "data": {"id": "res-1"}}]
    pending = asyncio.create_task(account.ingests[1].ingest_event(forward))
    await entered.wait()
    async with asyncio.timeout(5):
        assert await account.ingests[2].ingest_event(_event(2)) is not None
    gate.set()
    assert await pending is not None


async def test_store_waits_for_the_other_qq_in_the_same_group(account, monkeypatch) -> None:
    """同群的两次落库不重叠，不同群的可以同时进行。"""
    await account.login(1, QQ_1, {GROUP_A: [], GROUP_B: []})
    await account.login(2, QQ_2, {GROUP_A: [], GROUP_B: []})
    running: list[int] = []
    overlaps: set[tuple[int, int]] = set()

    async def store(_self: IngestService, _session, prepared, *_args: Any) -> None:
        overlaps.update((group_id, prepared.group_id) for group_id in running)
        running.append(prepared.group_id)
        await asyncio.sleep(STEP_SECONDS)
        running.remove(prepared.group_id)

    async def no_cursor(*_args: Any, **_kwargs: Any) -> None:
        """SQLite 同时只能有一个写事务，这里只看锁。"""

    monkeypatch.setattr(IngestService, "_store_prepared", store)
    monkeypatch.setattr(IngestService, "_advance_cursor", no_cursor)
    await asyncio.gather(*(ingest.ingest_event(_event(1)) for ingest in account.ingests.values()))
    assert overlaps == set()
    first, second = account.ingests.values()
    await asyncio.gather(first.ingest_event(_event(2)), second.ingest_event(_event(3, group_id=GROUP_B)))
    assert overlaps == {(GROUP_A, GROUP_B)} or overlaps == {(GROUP_B, GROUP_A)}


async def test_concurrent_logins_with_the_same_groups(account) -> None:
    """两个 QQ 同时连上、群列表次序相反：群档案不重复，也不会在数据库里互锁。"""
    groups = [GROUP_A + offset for offset in range(20)]
    await asyncio.gather(
        account.login(1, QQ_1, {group_id: [] for group_id in groups}),
        account.login(2, QQ_2, {group_id: [] for group_id in reversed(groups)}),
    )
    async with account.context.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(GroupInfo)) == len(groups)
        assert set((await user_qq_dao.map_group_seqs(session, account.user.id)).values()) == {(1, 2)}
        assert len(await qq_slot_dao.list_by_user(session, account.user.id)) == 2
