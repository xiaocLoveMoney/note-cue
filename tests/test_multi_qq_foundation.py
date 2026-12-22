"""多 QQ 地基：占槽位与位置、QQ 档案与登录绑定、消息来源、按 QQ 筛选事务、按槽位的运行时登记处。"""

import asyncio
import secrets
from collections.abc import Sequence

import pytest
from sqlalchemy import func, select, update

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.qq_consts import MAX_QQ_FILTER_VALUES, MAX_QQ_LABEL_LENGTH
from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS, SlotReleaseReason, SlotState
from note_cue.dao import item_dao, qq_slot_dao, raw_message_dao, user_qq_dao
from note_cue.dao.item_dao import ALL_QQ, ItemQuery, ItemSortField, QqFilter
from note_cue.manager.onebot_client import OneBotConnectionError
from note_cue.model.orm import NoticeItem, QqSlot, RawMessage, RawMessageQq
from note_cue.service.errors import InvalidInputError
from note_cue.service.ingest_service import IngestService
from note_cue.service.profile_service import ProfileService
from note_cue.service.sync_service import DuplicateQqError, SyncService
from note_cue.service.tenant_runtime import NoRuntimeError, Presence, SlotSelectionRequiredError
from note_cue.service.user_qq_service import QqNotFoundError, UserQqService, bind_on_login
from tests.fakes_llbot import runtime_of
from tests.test_ingest_hardening import FakeOneBot, _history

FIRST_QQ, SECOND_QQ, THIRD_QQ = 800000001, 800000002, 800000003
GROUP_A, GROUP_B = 900000001, 900000002
FINGERPRINT_BYTES = 8
SHORT_JOB_SECONDS = 0.02
MISSING_SEQ = 77


class AlwaysOffline:
    def is_slot_online(self, slot_id: int) -> bool:
        return False


async def _claim(session_factory, slot_id: int, user_id: int, limit: int) -> bool:
    async with session_factory() as session:
        is_claimed = await qq_slot_dao.claim_free(session, slot_id, user_id, now_millis(), limit=limit)
        await session.commit()
        return is_claimed


async def _ordinals(session_factory, user_id: int) -> dict[int, int | None]:
    async with session_factory() as session:
        return {slot.id: slot.ordinal for slot in await qq_slot_dao.list_by_user(session, user_id)}


# ---------------------------------------------------------------- 占槽位与位置


async def test_claims_take_the_lowest_vacant_ordinal(slot_env, make_user) -> None:
    context = await slot_env(5).open_context()
    factory = context.session_factory
    user = await make_user()
    assert [await _claim(factory, slot_id, user.id, MAX_ACCOUNT_SLOTS) for slot_id in (4, 1, 3, 2)] == [
        True,
        True,
        True,
        False,
    ]
    assert await _ordinals(factory, user.id) == {4: 1, 1: 2, 3: 3}

    async with factory() as session:
        assert await qq_slot_dao.count_occupied(session) == 3
        # 位置 2 回收之后空出来，下一个补上
        await session.execute(update(QqSlot).where(QqSlot.id == 1).values(state=SlotState.RECLAIMING))
        assert await qq_slot_dao.reset_after_reclaim(session, 1, now_millis())
        await session.commit()
    assert await _claim(factory, 5, user.id, MAX_ACCOUNT_SLOTS)
    assert await _ordinals(factory, user.id) == {4: 1, 5: 2, 3: 3}
    async with factory() as session:
        slot = await qq_slot_dao.get_by_ordinal(session, user.id, 2)
        assert slot is not None and slot.id == 5
        assert await qq_slot_dao.get_by_ordinal(session, user.id + 1, 2) is None


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_concurrent_claims_never_exceed_the_limit(slot_env, make_user, limit: int) -> None:
    context = await slot_env(6).open_context()
    user, other = await make_user(), await make_user()
    results = await asyncio.gather(
        *(_claim(context.session_factory, slot_id, user.id, limit) for slot_id in range(1, 6)),
        _claim(context.session_factory, 6, other.id, limit),
    )
    owned = await _ordinals(context.session_factory, user.id)
    # 位置相同的并发请求由唯一约束挡下，当作没占到；不报错，也不会多占
    assert results[-1] and 1 <= len(owned) <= limit and sum(results[:-1]) == len(owned)
    assert sorted(owned.values()) == list(range(1, len(owned) + 1))


async def test_node_mode_can_release_slot_zero(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    owner = await make_slot_user(context, 0)
    async with context.session_factory() as session:
        assert await qq_slot_dao.unbind_legacy_slot(session, now_millis())
        assert not await qq_slot_dao.unbind_legacy_slot(session, now_millis())
        await session.commit()
        slot = await qq_slot_dao.get_slot(session, 0)
        assert (slot.state, slot.user_id, slot.ordinal) == (SlotState.DISABLED, None, None)
        assert await qq_slot_dao.list_by_user(session, owner.id) == []


# ---------------------------------------------------------------- 档案与绑定


async def _bind(session_factory, user_id: int, slot_id: int, self_id: int):
    async with session_factory() as session:
        binding = await bind_on_login(session, user_id, slot_id, self_id, now_millis())
        await session.commit()
        return binding


async def test_first_login_fills_the_unnamed_account(session_factory, make_user) -> None:
    user = await make_user()
    now = now_millis()
    async with session_factory() as session:
        unnamed = await user_qq_dao.ensure_account(session, user.id, None, now)
        assert (unnamed.seq, unnamed.self_id) == (1, None)
        named = await user_qq_dao.ensure_account(session, user.id, FIRST_QQ, now)
        assert (named.id, named.seq, named.self_id) == (unnamed.id, 1, FIRST_QQ)
        second = await user_qq_dao.ensure_account(session, user.id, SECOND_QQ, now)
        assert second.seq == 2
        assert (await user_qq_dao.ensure_account(session, user.id, FIRST_QQ, now)).id == named.id
        await session.commit()


async def test_concurrent_logins_get_distinct_numbers(session_factory, make_user) -> None:
    user = await make_user()

    async def login(self_id: int) -> int:
        async with session_factory() as session:
            account = await user_qq_dao.ensure_account(session, user.id, self_id, now_millis())
            await session.commit()
            return account.seq

    assert sorted(await asyncio.gather(*map(login, (FIRST_QQ, SECOND_QQ, THIRD_QQ)))) == [1, 2, 3]


async def test_switching_qq_keeps_the_old_history(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    factory = context.session_factory
    user = await make_slot_user(context, 1)
    first = await _bind(factory, user.id, 1, FIRST_QQ)
    async with factory() as session:
        await user_qq_dao.replace_joined_groups(session, first.user_qq_id, [GROUP_A, GROUP_B], now_millis())
        await user_qq_dao.advance_cursor(
            session, first.user_qq_id, GROUP_A, message_seq=9, notice_at=0, now=now_millis()
        )
        await session.commit()
        assert await user_qq_dao.list_group_member_ids(session, user.id, GROUP_A) == [first.user_qq_id]

    second = await _bind(factory, user.id, 1, SECOND_QQ)
    assert second.user_qq_id != first.user_qq_id and second.duplicate_ordinal is None
    async with factory() as session:
        assert await user_qq_dao.map_group_seqs(session, user.id) == {}
        assert await user_qq_dao.list_group_member_ids(session, user.id, GROUP_A) == []
        # 换回来时接着原来的进度
        assert await user_qq_dao.get_last_message_seq(session, first.user_qq_id, GROUP_A) == 9
    accounts = await context.user_qqs.list_accounts(user.id)
    assert [(view.seq, view.ordinal, view.is_retired) for view in accounts] == [(1, None, True), (2, 1, False)]
    assert (await _bind(factory, user.id, 1, FIRST_QQ)).user_qq_id == first.user_qq_id


async def test_same_qq_in_two_slots_is_not_bound_twice(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    factory = context.session_factory
    user = await make_slot_user(context, 1)
    await make_slot_user(context, 2, user=user)
    first = await _bind(factory, user.id, 1, FIRST_QQ)
    await _bind(factory, user.id, 2, SECOND_QQ)
    duplicate = await _bind(factory, user.id, 2, FIRST_QQ)
    assert (duplicate.user_qq_id, duplicate.duplicate_ordinal) == (first.user_qq_id, 1)
    async with factory() as session:
        slots = {slot.id: slot.user_qq_id for slot in await qq_slot_dao.list_by_user(session, user.id)}
    assert slots == {1: first.user_qq_id, 2: None}

    # 在位置 1 退出之后，位置 2 重试就能绑上
    assert await context.user_qqs.unbind_slot(1, user.id, first.user_qq_id)
    assert (await _bind(factory, user.id, 2, FIRST_QQ)).duplicate_ordinal is None


async def test_same_qq_may_belong_to_two_users(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    alice, bob = await make_slot_user(context, 1), await make_slot_user(context, 2)
    mine = await _bind(context.session_factory, alice.id, 1, FIRST_QQ)
    other = await _bind(context.session_factory, bob.id, 2, FIRST_QQ)
    assert other.duplicate_ordinal is None and other.user_qq_id != mine.user_qq_id


# ---------------------------------------------------------------- 采集


async def test_two_qqs_share_one_row_and_keep_their_own_progress(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    factory = context.session_factory
    user = await make_slot_user(context, 1)
    await make_slot_user(context, 2, user=user)
    history = {GROUP_A: _history(3, group_id=GROUP_A)}
    services = [IngestService(factory, user.id, ProfileService(factory), slot_id=slot_id) for slot_id in (1, 2)]
    # 第二个 QQ 只补到前两条
    logins = ((services[0], FIRST_QQ, history), (services[1], SECOND_QQ, {GROUP_A: history[GROUP_A][:2]}))
    for service, self_id, messages in logins:
        await SyncService(service).on_connected(FakeOneBot(messages, login_info={"user_id": self_id}))

    async with factory() as session:
        rows = list(await session.scalars(select(RawMessage).order_by(RawMessage.message_seq)))
        sources = await raw_message_dao.map_sources(session, user.id, [row.id for row in rows])
        accounts = await user_qq_dao.list_accounts(session, user.id)
        progress = [await user_qq_dao.get_last_message_seq(session, account.id, GROUP_A) for account in accounts]
        assert await user_qq_dao.map_group_seqs(session, user.id) == {GROUP_A: (1, 2)}
    assert [sources[row.id] for row in rows] == [(1, 2), (1, 2), (1,)]
    assert progress == [history[GROUP_A][2]["message_seq"], history[GROUP_A][1]["message_seq"]]


async def test_duplicate_login_is_not_ingested(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    factory = context.session_factory
    user = await make_slot_user(context, 1)
    await make_slot_user(context, 2, user=user)
    await _bind(factory, user.id, 1, FIRST_QQ)
    ingest = IngestService(factory, user.id, ProfileService(factory), slot_id=2)
    ingest.self_id = SECOND_QQ
    sync = SyncService(ingest)
    client = FakeOneBot({GROUP_A: _history(2, group_id=GROUP_A)}, login_info={"user_id": FIRST_QQ})
    with pytest.raises(DuplicateQqError):
        await sync.on_connected(client)
    assert sync.duplicate_ordinal == 1 and not sync.is_connected
    # 期间到达的消息不落库，也不会记到原来那个号名下
    assert await ingest.ingest_event(_history(1, group_id=GROUP_A)[0]) is None
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(RawMessage)) == 0

    # 换成别的号之后恢复正常，重复期间暂缓的消息不算到新号头上
    client.login_info, client.history = {"user_id": THIRD_QQ}, {GROUP_A: []}
    await sync.on_connected(client)
    assert sync.duplicate_ordinal is None and sync.is_connected
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(RawMessage)) == 0


async def test_refresh_groups_updates_membership(slot_env, make_slot_user) -> None:
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1)
    sync = SyncService(
        IngestService(context.session_factory, user.id, ProfileService(context.session_factory), slot_id=1)
    )
    assert await sync.refresh_groups() == 0
    client = FakeOneBot({GROUP_A: [], GROUP_B: []}, login_info={"user_id": FIRST_QQ})
    await sync.on_connected(client)
    client.history = {GROUP_B: []}
    assert await sync.refresh_groups() == 1
    async with context.session_factory() as session:
        assert await user_qq_dao.map_group_seqs(session, user.id) == {GROUP_B: (1,)}


# ---------------------------------------------------------------- 按 QQ 筛选


async def _add_message(session, user_id: int, message_id: str, group_id: int, user_qq_ids: Sequence[int]) -> int:
    now = now_millis()
    raw_id = await raw_message_dao.insert_ignore_duplicate(
        session,
        user_id,
        {
            "group_id": group_id,
            "message_id": message_id,
            "message_seq": None,
            "sender_id": 1,
            "sender_name": "",
            "sent_at": now,
            "segments": [],
            "plain_text": "",
            "reply_to_message_id": None,
            "is_at_me": False,
            "is_at_all": False,
            "is_announcement": False,
            "prefilter_result": PrefilterResult.CANDIDATE,
            "is_processed": True,
            "gmt_create": now,
            "gmt_modified": now,
        },
    )
    await raw_message_dao.add_sources(session, user_id, raw_id, user_qq_ids)
    return raw_id


async def _add_item(session, user_id: int, title: str, raw_ids: Sequence[int], group_id: int = GROUP_A) -> int:
    now = now_millis()
    item = NoticeItem(
        user_id=user_id,
        title=title,
        category="meeting",
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=group_id,
        gmt_create=now,
        gmt_modified=now,
    )
    await item_dao.insert_item(session, item)
    await session.flush()
    await item_dao.add_sources(session, user_id, item.id, raw_ids, now)
    return item.id


@pytest.fixture
async def shared_board(session_factory, make_user):
    """QQ 1 与 QQ 2 各有一条自己的事务；「合并」由两个 QQ 在两个群里的两条消息合成，其中一条两边都收到。"""
    user, stranger = await make_user(), await make_user()
    now = now_millis()
    async with session_factory() as session:
        first = (await user_qq_dao.ensure_account(session, user.id, FIRST_QQ, now)).id
        second = (await user_qq_dao.ensure_account(session, user.id, SECOND_QQ, now)).id
        foreign = (await user_qq_dao.ensure_account(session, stranger.id, FIRST_QQ, now)).id
        only_first = await _add_message(session, user.id, "1", GROUP_A, [first])
        only_second = await _add_message(session, user.id, "2", GROUP_B, [second])
        both = await _add_message(session, user.id, "3", GROUP_A, [first, second])
        items = {
            "一": await _add_item(session, user.id, "一", [only_first]),
            "二": await _add_item(session, user.id, "二", [only_second], GROUP_B),
            "合并": await _add_item(session, user.id, "合并", [both, only_second, only_first]),
        }
        await session.commit()
    return user, stranger, (first, second, foreign), items


async def test_item_filter_never_repeats_or_leaks(session_factory, shared_board) -> None:
    user, stranger, (first, second, foreign), items = shared_board
    expected = {
        ALL_QQ: {"一", "二", "合并"},
        QqFilter((first,)): {"一", "合并"},
        QqFilter((second,)): {"二", "合并"},
        QqFilter((first, second)): {"一", "二", "合并"},
        QqFilter((foreign,)): set(),
    }
    async with session_factory() as session:
        for qq, titles in expected.items():
            query = ItemQuery(statuses=(), sort=next(iter(ItemSortField)), page=1, page_size=20, qq=qq)
            rows, total = await item_dao.list_page(session, user.id, query)
            assert sorted(row.title for row in rows) == sorted(titles) and total == len(titles)
            assert await item_dao.count_active(session, user.id, qq=qq) == len(titles)
            assert len(await item_dao.list_active(session, user.id, 20, qq=qq)) == len(titles)
            assert sum((await item_dao.count_by_status(session, user.id, qq=qq)).values()) == len(titles)
            assert sum((await item_dao.count_by_group(session, user.id, qq=qq)).values()) == len(titles)
            found, found_total = await item_dao.search_page(session, user.id, "合并", 1, 20, qq=qq)
            assert len(found) == found_total == len(titles & {"合并"})
            ids, _ = await item_dao.list_filtered_ids(session, user.id, query, 20)
            assert sorted(ids) == sorted(items[title] for title in titles)
        # 别人拿到本用户的档案 id 也查不出东西
        assert await item_dao.count_active(session, stranger.id, qq=QqFilter((first, second))) == 0


async def test_item_sources_for_display(session_factory, shared_board) -> None:
    user, stranger, (first, second, _), items = shared_board
    ids = list(items.values())
    async with session_factory() as session:
        seqs = await item_dao.map_item_qq_seqs(session, user.id, ids)
        assert seqs == {items["一"]: (1,), items["二"]: (2,), items["合并"]: (1, 2)}
        assert await item_dao.map_item_qq_seqs(session, stranger.id, ids) == {}
        assert await item_dao.count_by_qq(session, user.id, statuses=[ItemStatus.PENDING]) == {1: 2, 2: 2}
        assert await item_dao.map_item_groups(session, user.id, ids, ALL_QQ) == {}
        groups = await item_dao.map_item_groups(session, user.id, ids, QqFilter((second,)))
        assert groups == {items["二"]: GROUP_B, items["合并"]: GROUP_B}
        assert await item_dao.map_item_groups(session, stranger.id, ids, QqFilter((first,))) == {}


async def test_sources_only_accept_own_accounts(session_factory, shared_board) -> None:
    user, stranger, (first, _, foreign), _ = shared_board
    async with session_factory() as session:
        raw_id = (await raw_message_dao.get_by_message_id(session, user.id, GROUP_B, "2")).id
        assert await raw_message_dao.add_sources(session, user.id, raw_id, [foreign]) == 0
        assert await raw_message_dao.add_sources(session, stranger.id, raw_id, [foreign]) == 0
        assert await raw_message_dao.add_sources(session, user.id, raw_id, [first, first]) == 1
        assert await raw_message_dao.add_sources(session, user.id, raw_id, [first]) == 0
        assert await session.scalar(select(func.count()).select_from(RawMessageQq)) == 5


async def test_filter_values_are_checked(session_factory, shared_board) -> None:
    user, stranger, (first, second, _), _ = shared_board
    service = UserQqService(session_factory, AlwaysOffline())
    assert await service.resolve_filter(user.id, []) == ALL_QQ
    assert await service.resolve_filter(user.id, [2, 1, 2]) == QqFilter((first, second))
    for owner_id, seqs in ((user.id, [1, MISSING_SEQ]), (stranger.id, [2])):
        with pytest.raises(QqNotFoundError):
            await service.resolve_filter(owner_id, seqs)
    for seqs in ([0], [1] * (MAX_QQ_FILTER_VALUES + 1)):
        with pytest.raises(InvalidInputError):
            await service.resolve_filter(user.id, seqs)


async def test_rename(session_factory, shared_board) -> None:
    user, stranger, _, _ = shared_board
    service = UserQqService(session_factory, AlwaysOffline())
    await service.rename(user.id, 1, "  学习号 ")
    first, second = await service.list_accounts(user.id)
    assert (first.name, second.name) == ("学习号", "QQ 2")
    assert str(FIRST_QQ) not in first.masked_id and first.masked_id.endswith(str(FIRST_QQ)[-2:])
    await service.rename(user.id, 1, " ")
    assert (await service.list_accounts(user.id))[0].name == "QQ 1"
    for label in ("换\n行", "长" * (MAX_QQ_LABEL_LENGTH + 1)):
        with pytest.raises(InvalidInputError):
            await service.rename(user.id, 1, label)
    with pytest.raises(QqNotFoundError):
        await service.rename(stranger.id, 2, "别人的")


# ---------------------------------------------------------------- 登记处


async def test_registry_is_keyed_by_slot(slot_env, make_slot_user) -> None:
    context = await slot_env(3).open_context()
    tenants = context.tenants
    user = await make_slot_user(context, 3, start=True)
    await make_slot_user(context, 1, user=user, start=True)
    other = await make_slot_user(context, 2, start=True)
    assert [(runtime.slot_id, runtime.ordinal) for runtime in tenants.for_user(user.id)] == [(3, 1), (1, 2)]
    assert tenants.require(user.id, 2).slot_id == 1 and tenants.require(other.id).slot_id == 2
    with pytest.raises(SlotSelectionRequiredError):
        tenants.require(user.id)
    for owner_id, ordinal in ((user.id, 3), (other.id, 2)):
        with pytest.raises(NoRuntimeError):
            tenants.require(owner_id, ordinal)
    assert tenants.presence(user.id) == Presence(online=0, total=2) and not tenants.is_online(user.id)

    await tenants.stop(3)
    assert tenants.require(user.id).slot_id == 1 and tenants.get(3) is None
    await tenants.start(3)
    await tenants.stop_user(user.id)
    assert tenants.for_user(user.id) == () and runtime_of(context, other.id) is not None


async def test_stop_user_catches_runtimes_still_starting(slot_env, make_slot_user, monkeypatch) -> None:
    context = await slot_env(1).open_context()
    user = await make_slot_user(context, 1)
    factory = context.tenants._factory  # noqa: SLF001 -- 让启动停在半路
    build, entered, gate = factory.build, asyncio.Event(), asyncio.Event()

    async def slow_build(user_id: int, slot_id: int):
        entered.set()
        await gate.wait()
        return await build(user_id, slot_id)

    monkeypatch.setattr(factory, "build", slow_build)
    starting = asyncio.create_task(context.tenants.start(1))
    await entered.wait()
    stopping = asyncio.create_task(context.tenants.stop_user(user.id))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(starting, stopping)
    assert context.tenants.get(1) is None


async def test_jobs_run_one_at_a_time_per_user(slot_env, make_slot_user) -> None:
    context = await slot_env(4).open_context()
    user = await make_slot_user(context, 1, start=True)
    for slot_id in (2, 3):
        await make_slot_user(context, slot_id, user=user, start=True)
    other = await make_slot_user(context, 4, start=True)
    running: list[int] = []
    seen: list[int] = []
    has_overlapped = False

    async def job(runtime) -> None:
        nonlocal has_overlapped
        assert running.count(runtime.user_id) == 0
        running.append(runtime.user_id)
        has_overlapped = has_overlapped or len(running) > 1
        await asyncio.sleep(SHORT_JOB_SECONDS)
        running.remove(runtime.user_id)
        seen.append(runtime.slot_id)

    await context.tenants.for_each_running(job, job_name="probe")
    assert sorted(seen) == [1, 2, 3, 4] and [slot_id for slot_id in seen if slot_id != 4] == [1, 2, 3]
    assert has_overlapped and other.id != user.id


async def test_private_message_uses_the_first_online_qq(slot_env, make_slot_user) -> None:
    context = await slot_env(2).open_context()
    user = await make_slot_user(context, 1, start=True)
    await make_slot_user(context, 2, user=user, start=True)
    send = context.tenants.send_private_message
    with pytest.raises(OneBotConnectionError):
        await send(user.id, THIRD_QQ, "提醒")
    clients = {}
    for runtime in context.tenants.for_user(user.id):
        clients[runtime.ordinal] = runtime.sync._client = FakeOneBot({})  # noqa: SLF001 -- 当作已连上
    await send(user.id, THIRD_QQ, "提醒")
    assert len(clients[1].calls) == 1 and clients[2].calls == []
    clients[1].is_connected = False
    await send(user.id, THIRD_QQ, "提醒")
    assert len(clients[1].calls) == 1 and len(clients[2].calls) == 1


async def test_views_list_every_slot(slot_env, make_slot_user, make_user) -> None:
    context = await slot_env(2).open_context(is_hosted_open=False)
    user, newcomer = await make_slot_user(context, 2), await make_user()
    await make_slot_user(context, 1, user=user)
    views = await context.slots.views_for_user(user.id)
    assert [(view.ordinal, view.slot_id) for view in views.slots] == [(1, 2), (2, 1)]
    assert views.limit == 1 and not views.can_request
    assert (await context.slots.view_for_user(user.id, 2)).slot_id == 1
    assert not (await context.slots.view_for_user(newcomer.id, 1)).has_slot
    metas = await context.slots.slot_metas([user.id, newcomer.id])
    assert [meta.slot_id for meta in metas[user.id]] == [2, 1] and metas[newcomer.id] == ()

    assert not (await context.slots.views_for_user(newcomer.id)).can_request
    await context.system_settings.set_hosted_slots_enabled(True)
    assert (await context.slots.views_for_user(newcomer.id)).can_request


async def test_disabling_and_deleting_cover_every_slot(slot_env, make_slot_user) -> None:
    context = await slot_env(2, has_egress=False).open_context()
    user = await make_slot_user(context, 1, start=True)
    await make_slot_user(context, 2, user=user, start=True)
    await context.slots.on_user_disabled(user.id)
    async with context.session_factory() as session:
        states = [slot.state for slot in await qq_slot_dao.list_by_user(session, user.id)]
    assert states == [SlotState.SUSPENDED] * 2 and context.tenants.for_user(user.id) == ()

    await context.slots.release_for_user(user.id, reason=SlotReleaseReason.USER_DELETED)
    async with context.session_factory() as session:
        states = [slot.state for slot in await qq_slot_dao.list_slots(session) if slot.id in (1, 2)]
    assert states == [SlotState.RECLAIMING] * 2
