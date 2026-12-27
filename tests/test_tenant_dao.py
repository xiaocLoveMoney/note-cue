"""租户隔离：每个按用户的 DAO 只读写本用户的数据，拿别人的 id 查不到、改不动；账号类 DAO 的条件更新一次性生效。

两个普通用户 alice / bob，在同一个群号、同一个消息号上各写一份数据，互相不可见。
"""

import secrets
from dataclasses import dataclass

import pytest

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuthTokenPurpose, Role, UserStatus
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import ItemCategory, ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult
from note_cue.dao import (
    admin_stats_dao,
    auth_token_dao,
    feedback_dao,
    group_dao,
    invite_dao,
    item_dao,
    llm_usage_dao,
    notification_dao,
    profile_dao,
    raw_message_dao,
    user_dao,
    user_qq_dao,
    user_setting_dao,
)
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import new_token, token_digest
from note_cue.model.orm import AuthToken, Feedback, InviteCode, LlmUsage, NoticeItem, NotificationLog
from note_cue.model.schemas import ProfileConfig
from tests.conftest import MakeUser
from tests.fakes import TEST_SECRET_BYTES, TestUser

GROUP_ID = 900000001
MESSAGE_ID = "42"
SENDER_ID = 700000001
DAY = "2026-12-21"
DEDUP_KEY = "immediate:1:0:bark"
SETTING_KEY = "mail_to"
ITEM_TITLE = "班会通知"
MESSAGE_SEQ = 10
LOWER_MESSAGE_SEQ = 3
NOTICE_AT = 1000
COST_MICRO_USD = 1234
EXPORT_LIMIT = 100
PAGE_SIZE = 20
MAX_ATTEMPTS = 3
ONE_HOUR_MILLIS = 3_600_000
FINGERPRINT = "f" * 16


@dataclass(slots=True)
class Tenants:
    alice: TestUser
    bob: TestUser


@pytest.fixture
async def tenants(make_user: MakeUser) -> Tenants:
    return Tenants(await make_user(username="alice"), await make_user(username="bob"))


def _message_values(now: int) -> dict:
    return {
        "group_id": GROUP_ID,
        "message_id": MESSAGE_ID,
        "sender_id": SENDER_ID,
        "sender_name": "",
        "sent_at": now,
        "segments": [],
        "plain_text": "原文",
        "prefilter_result": PrefilterResult.DIRECT,
        "gmt_create": now,
        "gmt_modified": now,
    }


def _item(user_id: int, now: int) -> NoticeItem:
    return NoticeItem(
        user_id=user_id,
        title=ITEM_TITLE,
        summary="周五开班会",
        category=ItemCategory.MEETING,
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=FINGERPRINT,
        group_id=GROUP_ID,
        confidence=1.0,
        gmt_create=now,
        gmt_modified=now,
    )


async def test_group_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        kwargs = {"name": "班群", "note": "", "tier": GroupTier.FULL, "now": now}
        assert await group_dao.insert_if_absent(session, alice, GROUP_ID, **kwargs)
        assert not await group_dao.insert_if_absent(session, alice, GROUP_ID, **kwargs)
        # 同一个群号，另一个用户可以有自己的一份
        assert await group_dao.insert_if_absent(session, bob, GROUP_ID, **kwargs)
        assert await group_dao.update_tier(session, bob, GROUP_ID, GroupTier.NOTICE_ONLY, now)
        await session.commit()
    async with session_factory() as session:
        alice_group = await group_dao.get_group(session, alice, GROUP_ID)
        assert alice_group is not None and alice_group.tier == GroupTier.FULL
        assert len(await group_dao.list_groups(session, alice)) == 1
        stranger = await group_dao.get_group(session, bob + alice + 1, GROUP_ID)
        assert stranger is None


async def test_sync_cursor_dao_isolated_and_monotonic(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        alice_qq = (await user_qq_dao.ensure_account(session, alice, None, now)).id
        bob_qq = (await user_qq_dao.ensure_account(session, bob, None, now)).id
        await user_qq_dao.advance_cursor(
            session, alice_qq, GROUP_ID, message_seq=MESSAGE_SEQ, notice_at=NOTICE_AT, now=now
        )
        await user_qq_dao.advance_cursor(
            session, alice_qq, GROUP_ID, message_seq=LOWER_MESSAGE_SEQ, notice_at=0, now=now
        )
        await session.commit()
    async with session_factory() as session:
        assert await user_qq_dao.get_last_message_seq(session, alice_qq, GROUP_ID) == MESSAGE_SEQ
        assert await user_qq_dao.get_last_message_seq(session, bob_qq, GROUP_ID) == 0
        assert await user_qq_dao.get_group_state(session, bob_qq, GROUP_ID) is None
        cursor = await user_qq_dao.get_group_state(session, alice_qq, GROUP_ID)
        assert cursor is not None and cursor.last_notice_at == NOTICE_AT


async def test_raw_message_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        alice_id = await raw_message_dao.insert_ignore_duplicate(session, alice, _message_values(now))
        assert await raw_message_dao.insert_ignore_duplicate(session, alice, _message_values(now)) is None
        # 同群同消息号，另一个用户（各自的 QQ 号都在群里）各存一份
        bob_id = await raw_message_dao.insert_ignore_duplicate(session, bob, _message_values(now))
        assert alice_id is not None and bob_id is not None and alice_id != bob_id
        # bob 拿 alice 的消息 id 标记已处理：不生效
        await raw_message_dao.mark_processed(session, bob, [alice_id], now)
        await session.commit()
    async with session_factory() as session:
        alice_row = await raw_message_dao.get_by_message_id(session, alice, GROUP_ID, MESSAGE_ID)
        assert alice_row is not None and alice_row.id == alice_id and not alice_row.is_processed
        assert await raw_message_dao.count_messages(session, alice) == 1
        pending = await raw_message_dao.list_pending(session, alice, now + 1, PAGE_SIZE)
        assert [row.id for row in pending] == [alice_id]


async def test_item_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        item = await item_dao.insert_item(session, _item(alice, now))
        alice_message = await raw_message_dao.insert_ignore_duplicate(session, alice, _message_values(now))
        bob_message = await raw_message_dao.insert_ignore_duplicate(session, bob, _message_values(now))
        assert alice_message is not None and bob_message is not None
        # bob 不能给 alice 的事务挂来源；alice 挂 bob 的消息会被忽略
        assert await item_dao.add_sources(session, bob, item.id, [bob_message], now) == 0
        assert await item_dao.add_sources(session, alice, item.id, [bob_message, alice_message], now) == 1
        assert not await item_dao.mark_relevance(session, bob, item.id, is_relevant=False, now=now)
        await session.commit()
        item_id = item.id
    async with session_factory() as session:
        assert await item_dao.get_item(session, bob, item_id) is None
        loaded = await item_dao.get_item_with_sources(session, alice, item_id)
        assert loaded is not None and loaded.status == ItemStatus.PENDING
        assert await item_dao.count_by_status(session, bob) == {}
        assert (await item_dao.search_page(session, bob, ITEM_TITLE, 1, PAGE_SIZE))[1] == 0
        assert (await item_dao.search_page(session, alice, ITEM_TITLE, 1, PAGE_SIZE))[1] == 1
        assert await item_dao.list_all_for_export(session, bob, EXPORT_LIMIT) == []
        assert [row.id for row in await item_dao.list_all_for_export(session, alice, EXPORT_LIMIT)] == [item_id]


async def test_search_page_treats_wildcards_literally(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    async with session_factory() as session:
        await item_dao.insert_item(session, _item(tenants.alice.id, now))
        await session.commit()
    async with session_factory() as session:
        assert (await item_dao.search_page(session, tenants.alice.id, "%", 1, PAGE_SIZE))[1] == 0
        assert (await item_dao.search_page(session, tenants.alice.id, "_", 1, PAGE_SIZE))[1] == 0


async def test_feedback_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        item = await item_dao.insert_item(session, _item(alice, now))
        feedback = Feedback(user_id=alice, item_id=item.id, verdict="relevant", source_text="", expected={})
        feedback.gmt_create = now
        await feedback_dao.insert_feedback(session, feedback)
        await session.commit()
        item_id = item.id
    async with session_factory() as session:
        assert len(await feedback_dao.list_recent(session, alice, PAGE_SIZE)) == 1
        assert await feedback_dao.list_recent(session, bob, PAGE_SIZE) == []
        assert await feedback_dao.list_for_item(session, bob, item_id) == []
        assert set(await feedback_dao.list_item_ids_with_feedback(session, bob, [item_id])) == set()


async def test_llm_usage_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        usage = LlmUsage(user_id=alice, day=DAY, model="m", cost_micro_usd=COST_MICRO_USD, gmt_create=now)
        await llm_usage_dao.insert_usage(session, usage)
        await session.commit()
    async with session_factory() as session:
        assert (await llm_usage_dao.summarize_day(session, alice, DAY)).cost_micro_usd == COST_MICRO_USD
        assert (await llm_usage_dao.summarize_day(session, bob, DAY)).cost_micro_usd == 0


async def test_notification_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        alice_item = await item_dao.insert_item(session, _item(alice, now))
        bob_item = await item_dao.insert_item(session, _item(bob, now))
        for user_id, item_id in ((alice, alice_item.id), (bob, bob_item.id)):
            log = NotificationLog(user_id=user_id, dedup_key=DEDUP_KEY, item_id=item_id, channel=NotifyChannel.BARK)
            log.kind = NotifyKind.IMMEDIATE
            log.gmt_create = now
            await notification_dao.enqueue(session, log)
        await session.commit()
        alice_item_id = alice_item.id
    async with session_factory() as session:
        queued = await notification_dao.list_queued_for_item(session, alice, alice_item_id)
        assert len(queued) == 1
        assert await notification_dao.list_queued_for_item(session, bob, alice_item_id) == []
        # bob 拿 alice 的记录 id 写结果：不生效
        await notification_dao.finish(session, bob, queued[0].id, NotifyResult.SENT, "", now)
        await session.commit()
    async with session_factory() as session:
        assert not await notification_dao.exists_sent(session, alice, DEDUP_KEY)
        await notification_dao.finish(session, alice, queued[0].id, NotifyResult.SENT, "", now)
        await session.commit()
        assert await notification_dao.exists_sent(session, alice, DEDUP_KEY)
        assert not await notification_dao.exists_sent(session, bob, DEDUP_KEY)


async def test_user_setting_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        await user_setting_dao.upsert_value(session, alice, SETTING_KEY, "a@example.com", now)
        await user_setting_dao.upsert_value(session, alice, SETTING_KEY, "b@example.com", now)
        await session.commit()
    async with session_factory() as session:
        assert await user_setting_dao.get_value(session, alice, SETTING_KEY) == "b@example.com"
        assert await user_setting_dao.get_value(session, bob, SETTING_KEY) is None
        assert await user_setting_dao.list_values(session, bob) == {}
        await user_setting_dao.delete_values(session, bob, [SETTING_KEY])
        await session.commit()
        assert await user_setting_dao.get_value(session, alice, SETTING_KEY) == "b@example.com"


async def test_profile_dao_isolated(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    profile = ProfileConfig(identity=["软件工程 3 班"], interests=["班会"])
    async with session_factory() as session:
        assert await profile_dao.insert_if_absent(session, alice, profile, now)
        assert not await profile_dao.insert_if_absent(session, alice, ProfileConfig(), now)
        await session.commit()
    async with session_factory() as session:
        row = await profile_dao.get_profile(session, alice)
        assert row is not None and row.interests == ["班会"]
        assert await profile_dao.get_profile(session, bob) is None


async def test_admin_stats_dao_counts_per_user(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    alice, bob = tenants.alice.id, tenants.bob.id
    async with session_factory() as session:
        await item_dao.insert_item(session, _item(alice, now))
        await item_dao.insert_item(session, _item(alice, now))
        await raw_message_dao.insert_ignore_duplicate(session, bob, _message_values(now))
        await session.commit()
    async with session_factory() as session:
        items = await admin_stats_dao.count_items_by_user(session, [alice, bob])
        messages = await admin_stats_dao.count_messages_by_user(session, [alice, bob])
        assert items.get(alice) == 2 and items.get(bob, 0) == 0
        assert messages.get(bob) == 1 and messages.get(alice, 0) == 0


# ---------- 账号类 DAO：条件更新 ----------


async def test_user_dao_status_changes_skip_owner(
    session_factory: SessionFactory, owner_user: TestUser, tenants: Tenants
) -> None:
    now = now_millis()
    async with session_factory() as session:
        disable = {"from_statuses": (UserStatus.ACTIVE,), "to_status": UserStatus.DISABLED, "now": now}
        assert not await user_dao.change_status(session, owner_user.id, **disable)
        assert await user_dao.change_status(session, tenants.alice.id, **disable)
        # 已经不是 active，第二次不生效
        assert not await user_dao.change_status(session, tenants.alice.id, **disable)
        await session.commit()
    async with session_factory() as session:
        alice = await user_dao.get_user(session, tenants.alice.id)
        assert alice is not None and alice.status == UserStatus.DISABLED and alice.session_version > 1
        found = await user_dao.get_by_identifier(session, tenants.bob.email.upper())
        assert found is not None and found.id == tenants.bob.id
        assert (await user_dao.get_by_identifier(session, "BOB")) is not None
        owner = await user_dao.get_owner(session)
        assert owner is not None and owner.role == Role.OWNER


async def test_invite_consume_is_bounded(session_factory: SessionFactory, owner_user: TestUser) -> None:
    now = now_millis()
    plain = new_token(TEST_SECRET_BYTES)
    expired = new_token(TEST_SECRET_BYTES)
    async with session_factory() as session:
        for code, expires_at in ((plain, now + ONE_HOUR_MILLIS), (expired, now - 1)):
            invite = InviteCode(code_hash=token_digest(code), note="", max_uses=1, created_by=owner_user.id)
            invite.expires_at = expires_at
            invite.gmt_create = now
            invite.gmt_modified = now
            await invite_dao.insert_invite(session, invite)
        await session.commit()
    async with session_factory() as session:
        consumed = await invite_dao.consume(session, token_digest(plain), now)
        assert consumed is not None and consumed.used_count == 1
        assert await invite_dao.consume(session, token_digest(plain), now) is None
        assert await invite_dao.consume(session, token_digest(expired), now) is None
        assert await invite_dao.consume(session, token_digest(secrets.token_hex(8)), now) is None


async def test_auth_token_is_single_use(session_factory: SessionFactory, tenants: Tenants) -> None:
    now = now_millis()
    plain = new_token(TEST_SECRET_BYTES)
    digest = token_digest(plain)
    async with session_factory() as session:
        token = AuthToken(user_id=tenants.alice.id, purpose=AuthTokenPurpose.PASSWORD_RESET, token_hash=digest)
        token.expires_at = now + ONE_HOUR_MILLIS
        token.gmt_create = now
        await auth_token_dao.insert_token(session, token)
        await session.commit()
    async with session_factory() as session:
        # 用途不符不能用
        assert await auth_token_dao.consume(session, digest, AuthTokenPurpose.ADMIN_RESET, now) is None
        assert await auth_token_dao.consume(session, digest, AuthTokenPurpose.PASSWORD_RESET, now) == tenants.alice.id
        assert await auth_token_dao.consume(session, digest, AuthTokenPurpose.PASSWORD_RESET, now) is None
        assert await auth_token_dao.get_valid(session, digest, AuthTokenPurpose.PASSWORD_RESET, now) is None
