"""配额：关注的群数上限、原始消息保留天数、默认值与按用户覆盖、权限与审计。"""

import asyncio
import re

import httpx
import pytest
from fastapi.routing import iter_route_contexts
from sqlalchemy import select

from note_cue.api.app import create_app
from note_cue.api.settings_routes import router as settings_router
from note_cue.clock import now_millis
from note_cue.consts import quota_consts, slot_consts
from note_cue.consts.auth_consts import AuditAction, Role
from note_cue.consts.group_consts import DEFAULT_GROUP_TIER, GroupTier
from note_cue.consts.item_consts import ItemCategory, ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.quota_consts import (
    HOSTED_DEFAULT_SLOT_LIMIT,
    MAX_GROUP_LIMIT,
    MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS,
    QUOTA_UNLIMITED,
    QuotaKey,
)
from note_cue.consts.setting_consts import SystemSettingKey, UserSettingKey
from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.dao import app_setting_dao, group_dao, item_dao, user_qq_dao, user_setting_dao
from note_cue.model.orm import AuditLog, ItemSource, NoticeItem, RawMessage
from note_cue.scheduler import build_scheduler
from note_cue.service import quota_service
from note_cue.service.errors import InvalidInputError
from note_cue.service.ingest_service import IngestService
from note_cue.service.profile_service import ProfileService
from note_cue.service.quota_service import GroupLimitReachedError, QuotaOverride, QuotaService, QuotaValues, load_quota
from note_cue.service.user_admin_service import AdminForbiddenError, AdminTargetNotFoundError
from tests.conftest import SELF_ID, TEST_BASE_URL
from tests.fakes import login_as
from tests.web_support import isolate_rate_limiters

HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
FIRST_GROUP = 700000001
SENDER_ID = 800000099
LIMIT = 2
RETENTION_DAYS = 30
MISSING_USER_ID = 999_999


def group_entries(count: int, start: int = FIRST_GROUP) -> list[dict]:
    return [{"group_id": start + index, "group_name": f"群{index}"} for index in range(count)]


def message(group_id: int, message_id: str, sent_at: int, seq: int = 1) -> dict:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": group_id,
        "message_id": message_id,
        "message_seq": seq,
        "user_id": SENDER_ID,
        "time": sent_at // MILLIS_PER_SECOND,
        "message": [
            {"type": "at", "data": {"qq": "all"}},
            {"type": "text", "data": {"text": "明天下午三点开会"}},
        ],
    }


def notice(notice_id: str, sent_at: int) -> dict:
    return {"notice_id": notice_id, "publish_time": sent_at // MILLIS_PER_SECOND, "message": {"text": "放假通知"}}


def make_service(session_factory, user_id: int) -> IngestService:
    service = IngestService(session_factory, user_id, ProfileService(session_factory))
    service.self_id = SELF_ID
    return service


async def set_default(session_factory, key: QuotaKey, value: int | str) -> None:
    async with session_factory() as session:
        await app_setting_dao.upsert_value(session, key, str(value), now_millis())
        await session.commit()


async def set_override(session_factory, user_id: int, key: QuotaKey, value: int | str) -> None:
    async with session_factory() as session:
        await user_setting_dao.upsert_value(session, user_id, key, str(value), now_millis())
        await session.commit()


async def tiers(session_factory, user_id: int) -> dict[int, str]:
    async with session_factory() as session:
        return {group.group_id: group.tier for group in await group_dao.list_groups(session, user_id)}


async def add_message(session_factory, user_id: int, message_id: str, sent_at: int) -> int:
    now = now_millis()
    async with session_factory() as session:
        row = RawMessage(
            user_id=user_id,
            group_id=FIRST_GROUP,
            message_id=message_id,
            sender_id=SENDER_ID,
            sent_at=sent_at,
            segments=[],
            plain_text="内容",
            prefilter_result=PrefilterResult.CANDIDATE,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(row)
        await session.commit()
        return row.id


async def message_ids(session_factory, user_id: int) -> set[str]:
    async with session_factory() as session:
        return set(await session.scalars(select(RawMessage.message_id).where(RawMessage.user_id == user_id)))


async def add_item(session_factory, user_id: int, raw_id: int) -> int:
    now = now_millis()
    async with session_factory() as session:
        item = NoticeItem(
            user_id=user_id,
            title="班会",
            category=ItemCategory.MEETING,
            urgency=Urgency.DIGEST,
            status=ItemStatus.PENDING,
            fingerprint="f",
            group_id=FIRST_GROUP,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(item)
        await session.flush()
        await item_dao.add_sources(session, user_id, item.id, [raw_id], now)
        await session.commit()
        return item.id


async def audit_logs(session_factory, action: AuditAction) -> list[AuditLog]:
    async with session_factory() as session:
        return list(await session.scalars(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)))


async def effective(session_factory, user_id: int) -> QuotaValues:
    async with session_factory() as session:
        return await load_quota(session, user_id)


def web_client(web) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app(web.context))
    return httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL)


# ---------------------------------------------------------------- 生效值


async def test_unlimited_until_configured_and_override_wins(session_factory, make_user) -> None:
    alice, bob = await make_user(), await make_user()
    assert await effective(session_factory, alice.id) == QuotaValues(QUOTA_UNLIMITED, QUOTA_UNLIMITED)
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, 10)
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    await set_override(session_factory, alice.id, QuotaKey.GROUP_LIMIT, 3)
    await set_override(session_factory, alice.id, QuotaKey.RETENTION_DAYS, QUOTA_UNLIMITED)
    # 覆盖值 0 是「不限制」，不是「没有覆盖」
    assert await effective(session_factory, alice.id) == QuotaValues(3, QUOTA_UNLIMITED)
    assert await effective(session_factory, bob.id) == QuotaValues(10, RETENTION_DAYS)


@pytest.mark.parametrize("stored", ["abc", "-1", "", str(MAX_RETENTION_DAYS + 1), str(MIN_RETENTION_DAYS - 1)])
async def test_invalid_stored_value_is_ignored(session_factory, make_user, stored) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, stored)
    assert (await effective(session_factory, user.id)).retention_days == QUOTA_UNLIMITED


# ---------------------------------------------------------------- 群数上限


async def test_sync_ignores_new_groups_over_limit(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, LIMIT)
    service = make_service(session_factory, user.id)
    assert await service.sync_groups(group_entries(LIMIT)) == LIMIT
    assert set((await tiers(session_factory, user.id)).values()) == {DEFAULT_GROUP_TIER}

    await service.sync_groups(group_entries(LIMIT + 2))
    result = await tiers(session_factory, user.id)
    assert [result[FIRST_GROUP + index] for index in range(LIMIT + 2)] == [DEFAULT_GROUP_TIER] * LIMIT + [
        GroupTier.IGNORE
    ] * 2
    assert await service.list_active_group_ids() == [FIRST_GROUP, FIRST_GROUP + 1]


async def test_first_sync_keeps_leading_groups(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, LIMIT)
    service = make_service(session_factory, user.id)
    await service.sync_groups(group_entries(LIMIT + 3))
    assert await service.list_active_group_ids() == [FIRST_GROUP, FIRST_GROUP + 1]
    async with session_factory() as session:
        ignored = await group_dao.get_group(session, user.id, FIRST_GROUP + LIMIT)
    assert ignored.name == f"群{LIMIT}"


async def test_messages_from_group_over_limit_are_not_stored(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, 1)
    service = make_service(session_factory, user.id)
    now = now_millis()
    assert await service.ingest_event(message(FIRST_GROUP, "a", now)) is not None
    assert await service.ingest_event(message(FIRST_GROUP + 1, "b", now)) is None
    # 同一批里第二条也要认得刚改成的「忽略」
    history = [message(FIRST_GROUP + 2, "c", now, 1), message(FIRST_GROUP + 2, "d", now, 2)]
    assert await service.ingest_history(FIRST_GROUP + 2, history) == 0
    assert await service.ingest_announcements(FIRST_GROUP + 3, [notice("n", now)]) == 0
    # 已有的群照常
    assert await service.ingest_event(message(FIRST_GROUP, "e", now)) is not None
    assert await message_ids(session_factory, user.id) == {"a", "e"}


async def test_existing_groups_survive_lower_limit(session_factory, make_user) -> None:
    user = await make_user()
    service = make_service(session_factory, user.id)
    await service.sync_groups(group_entries(4))
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, 1)
    await service.sync_groups(group_entries(5))
    assert len(await service.list_active_group_ids()) == 4


async def test_limit_counts_only_own_groups(session_factory, make_user) -> None:
    alice, bob = await make_user(), await make_user()
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, LIMIT)
    await make_service(session_factory, alice.id).sync_groups(group_entries(LIMIT))
    service = make_service(session_factory, bob.id)
    await service.sync_groups(group_entries(LIMIT))
    assert len(await service.list_active_group_ids()) == LIMIT


async def test_concurrent_new_groups_do_not_exceed_limit(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.GROUP_LIMIT, LIMIT)
    services = [make_service(session_factory, user.id) for _ in range(5)]
    now = now_millis()
    await asyncio.gather(
        *(service.ingest_event(message(FIRST_GROUP + index, "m", now)) for index, service in enumerate(services))
    )
    assert len(await services[0].list_active_group_ids()) == LIMIT


async def test_follow_again_is_rejected_at_limit(web) -> None:
    factory, dashboard, user_id = web.context.session_factory, web.context.dashboard, web.owner.id
    await set_default(factory, QuotaKey.GROUP_LIMIT, LIMIT)
    await make_service(factory, user_id).sync_groups(group_entries(LIMIT + 1))
    extra = FIRST_GROUP + LIMIT
    with pytest.raises(GroupLimitReachedError):
        await dashboard.update_group_tier(user_id, extra, GroupTier.FULL)
    assert (await tiers(factory, user_id))[extra] == GroupTier.IGNORE
    # 已关注的群换分级不受限；腾出一个名额后可以关注
    await dashboard.update_group_tier(user_id, FIRST_GROUP, GroupTier.FULL)
    await dashboard.update_group_tier(user_id, FIRST_GROUP, GroupTier.IGNORE)
    await dashboard.update_group_tier(user_id, extra, GroupTier.FULL)
    assert (await tiers(factory, user_id))[extra] == GroupTier.FULL


async def test_bulk_follow_over_limit_changes_nothing(web) -> None:
    """两种批量设置都受群数上限约束：超出时整批不保存，不会只改一部分。"""
    factory, user_id = web.context.session_factory, web.owner.id
    await set_default(factory, QuotaKey.GROUP_LIMIT, LIMIT)
    await make_service(factory, user_id).sync_groups(group_entries(LIMIT + 2))
    before = await tiers(factory, user_id)
    extra = [str(FIRST_GROUP + LIMIT), str(FIRST_GROUP + LIMIT + 1)]
    follow = {"csrf_token": web.csrf, "target_tier": GroupTier.FULL.value}
    requests = [
        ("/groups/bulk", {**follow, "group_ids": [str(FIRST_GROUP), *extra]}),
        ("/groups/bulk/filtered", follow),
        ("/groups/bulk/filtered", {**follow, "filter_tier": GroupTier.IGNORE.value}),
    ]
    for path, form in requests:
        response = await web.client.post(path, data=form)
        assert response.status_code == HTTP_SEE_OTHER
        assert "notice=limit_reached" in response.headers["location"]
        assert "没有保存" in (await web.client.get(response.headers["location"])).text
        assert await tiers(factory, user_id) == before

    # 只在两种关注之间切换、或改为「忽略」不受限，即使上限已被调到当前关注数以下
    await set_default(factory, QuotaKey.GROUP_LIMIT, 1)
    followed = {**follow, "filter_tier": GroupTier.NOTICE_ONLY.value}
    assert "notice=updated" in (await web.client.post("/groups/bulk/filtered", data=followed)).headers["location"]
    ignore = {**follow, "target_tier": GroupTier.IGNORE.value}
    assert "notice=updated" in (await web.client.post("/groups/bulk/filtered", data=ignore)).headers["location"]
    # 腾出名额后，刚好不超过上限的批量可以保存
    await set_default(factory, QuotaKey.GROUP_LIMIT, len(extra))
    response = await web.client.post("/groups/bulk", data={**follow, "group_ids": extra})
    assert "notice=updated" in response.headers["location"]


async def test_group_page_explains_limit(web) -> None:
    factory = web.context.session_factory
    page = (await web.client.get("/groups")).text
    assert "上限" not in page
    await set_default(factory, QuotaKey.GROUP_LIMIT, LIMIT)
    await set_default(factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    await make_service(factory, web.owner.id).sync_groups(group_entries(LIMIT + 1))
    page = (await web.client.get("/groups")).text
    assert f"已关注 {LIMIT} 个群，上限 {LIMIT} 个" in page
    assert "新出现的群会自动设为「忽略」" in page
    assert f"原始消息保留 {RETENTION_DAYS} 天" in page

    form = {"csrf_token": web.csrf, "tier": GroupTier.FULL.value}
    response = await web.client.post(f"/groups/{FIRST_GROUP + LIMIT}/tier", data=form)
    assert response.status_code == HTTP_SEE_OTHER
    assert "没有保存" in (await web.client.get(response.headers["location"])).text


# ---------------------------------------------------------------- 保留天数


async def test_purge_deletes_only_own_expired_messages(session_factory, make_user) -> None:
    alice, bob = await make_user(), await make_user()
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    cutoff = now_millis() - RETENTION_DAYS * MILLIS_PER_DAY
    for user in (alice, bob):
        await add_message(session_factory, user.id, "old", cutoff - MILLIS_PER_MINUTE)
        await add_message(session_factory, user.id, "edge", cutoff + MILLIS_PER_MINUTE)
        await add_message(session_factory, user.id, "new", now_millis())
        await add_message(session_factory, user.id, "no-time", quota_consts.UNKNOWN_SENT_AT)
    assert await QuotaService(session_factory).purge_expired_messages(alice.id) == 1
    assert await message_ids(session_factory, alice.id) == {"edge", "new", "no-time"}
    assert await message_ids(session_factory, bob.id) == {"old", "edge", "new", "no-time"}


async def test_purge_does_nothing_when_unlimited(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, MIN_RETENTION_DAYS)
    await set_override(session_factory, user.id, QuotaKey.RETENTION_DAYS, QUOTA_UNLIMITED)
    await add_message(session_factory, user.id, "old", 1)
    assert await QuotaService(session_factory).purge_expired_messages(user.id) == 0
    assert await message_ids(session_factory, user.id) == {"old"}


async def test_purge_keeps_item_and_its_sources(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    raw_id = await add_message(session_factory, user.id, "source", 1)
    await add_message(session_factory, user.id, "chat", 1)
    item_id = await add_item(session_factory, user.id, raw_id)
    assert await QuotaService(session_factory).purge_expired_messages(user.id) == 1
    assert await message_ids(session_factory, user.id) == {"source"}
    async with session_factory() as session:
        assert await item_dao.get_item(session, user.id, item_id) is not None
        assert list(await session.scalars(select(ItemSource.raw_message_id))) == [raw_id]


async def test_purge_runs_in_bounded_batches(session_factory, make_user, monkeypatch) -> None:
    monkeypatch.setattr(quota_service, "RETENTION_BATCH_SIZE", 2)
    monkeypatch.setattr(quota_service, "RETENTION_MAX_BATCHES", 2)
    batches: list[int] = []
    original = quota_service.quota_dao.delete_expired_messages

    async def record(*args) -> int:
        batches.append(await original(*args))
        return batches[-1]

    monkeypatch.setattr(quota_service.quota_dao, "delete_expired_messages", record)
    user = await make_user()
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    for index in range(5):
        await add_message(session_factory, user.id, f"old-{index}", 1)
    service = QuotaService(session_factory)
    assert await service.purge_expired_messages(user.id) == 4
    assert await service.purge_expired_messages(user.id) == 1
    assert batches == [2, 2, 1]


async def test_expired_content_is_not_stored_again(session_factory, make_user) -> None:
    user = await make_user()
    service = make_service(session_factory, user.id)
    old = now_millis() - (RETENTION_DAYS + 1) * MILLIS_PER_DAY
    history = [message(FIRST_GROUP, "old", old, 5), message(FIRST_GROUP, "new", now_millis(), 4)]
    notices = [notice("old", old), notice("new", now_millis())]
    await service.ingest_history(FIRST_GROUP, history)
    await service.ingest_announcements(FIRST_GROUP, notices)
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    assert await QuotaService(session_factory).purge_expired_messages(user.id) == 2

    assert await service.ingest_history(FIRST_GROUP, history) == 0
    assert await service.ingest_announcements(FIRST_GROUP, notices) == 0
    assert await message_ids(session_factory, user.id) == {"new", "notice:new"}


async def test_cursor_advances_past_expired_history(session_factory, make_user) -> None:
    user = await make_user()
    await set_default(session_factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    service = make_service(session_factory, user.id)
    old = now_millis() - (RETENTION_DAYS + 1) * MILLIS_PER_DAY
    assert await service.ingest_history(FIRST_GROUP, [message(FIRST_GROUP, "old", old, 9)]) == 0
    async with session_factory() as session:
        (account,) = await user_qq_dao.list_accounts(session, user.id)
        assert (await user_qq_dao.get_group_state(session, account.id, FIRST_GROUP)).last_message_seq == 9


async def test_scheduler_purges_every_active_user(web, make_user) -> None:
    factory = web.context.session_factory
    alice, bob = await make_user(), await make_user()
    await set_default(factory, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    for user in (alice, bob):
        await add_message(factory, user.id, "old", 1)
    job = build_scheduler(web.context).get_job("message_retention")
    await job.func()
    assert await message_ids(factory, alice.id) == await message_ids(factory, bob.id) == set()


# ---------------------------------------------------------------- 管理端


async def test_admin_updates_defaults_with_audit(web, make_user) -> None:
    factory, service = web.context.session_factory, web.context.quota_admin
    admin, user = await make_user(role=Role.ADMIN), await make_user()
    await service.update_defaults(admin, QuotaValues(MAX_GROUP_LIMIT, MIN_RETENTION_DAYS))
    assert await effective(factory, user.id) == QuotaValues(MAX_GROUP_LIMIT, MIN_RETENTION_DAYS)
    (log,) = await audit_logs(factory, AuditAction.SYSTEM_SETTINGS_UPDATE)
    assert log.actor_id == admin.id
    assert log.detail == {
        "section": "quota",
        "group_limit_from": QUOTA_UNLIMITED,
        "group_limit_to": MAX_GROUP_LIMIT,
        "retention_days_from": QUOTA_UNLIMITED,
        "retention_days_to": MIN_RETENTION_DAYS,
        "slot_limit_from": None,
        "slot_limit_to": None,
    }


async def test_override_set_and_cleared_with_audit(web, make_user) -> None:
    factory, service = web.context.session_factory, web.context.quota_admin
    admin, user = await make_user(role=Role.ADMIN), await make_user()
    await service.update_user_quota(admin, user.id, QuotaOverride(5, None))
    assert (await effective(factory, user.id)).group_limit == 5
    await service.update_user_quota(admin, user.id, QuotaOverride(None, RETENTION_DAYS))
    assert await effective(factory, user.id) == QuotaValues(QUOTA_UNLIMITED, RETENTION_DAYS)
    logs = await audit_logs(factory, AuditAction.USER_QUOTA_UPDATE)
    assert [(log.actor_id, log.target_user_id) for log in logs] == [(admin.id, user.id)] * 2
    assert (logs[1].detail["group_limit_from"], logs[1].detail["group_limit_to"]) == (5, None)


@pytest.mark.parametrize(
    "override",
    [
        QuotaOverride(MAX_GROUP_LIMIT + 1, None),
        QuotaOverride(-1, None),
        QuotaOverride(None, MIN_RETENTION_DAYS - 1),
        QuotaOverride(None, MAX_RETENTION_DAYS + 1),
        QuotaOverride(None, None, QUOTA_UNLIMITED),
        QuotaOverride(None, None, MAX_ACCOUNT_SLOTS + 1),
    ],
)
async def test_out_of_range_is_rejected(web, make_user, override) -> None:
    user = await make_user()
    with pytest.raises(InvalidInputError):
        await web.context.quota_admin.update_user_quota(web.owner, user.id, override)
    assert await audit_logs(web.context.session_factory, AuditAction.USER_QUOTA_UPDATE) == []


async def test_rank_rules(web, make_user) -> None:
    service = web.context.quota_admin
    admin, other_admin = await make_user(role=Role.ADMIN), await make_user(role=Role.ADMIN)
    staff, user = await make_user(role=Role.STAFF), await make_user()
    denied = [(admin, web.owner), (admin, other_admin), (admin, admin), (staff, user), (user, user)]
    for actor, target in denied:
        with pytest.raises(AdminForbiddenError):
            await service.update_user_quota(actor, target.id, QuotaOverride(1, None))
    for actor in (staff, user):
        with pytest.raises(AdminForbiddenError):
            await service.update_defaults(actor, QuotaValues(1, QUOTA_UNLIMITED))
    with pytest.raises(AdminTargetNotFoundError):
        await service.update_user_quota(admin, MISSING_USER_ID, QuotaOverride(1, None))
    assert await audit_logs(web.context.session_factory, AuditAction.USER_QUOTA_UPDATE) == []
    # 没有人的等级高于 owner，只有他自己能改
    await service.update_user_quota(web.owner, web.owner.id, QuotaOverride(1, None))
    await service.update_user_quota(web.owner, admin.id, QuotaOverride(1, None))


async def test_admin_pages_save_and_validate(web, make_user) -> None:
    factory, user = web.context.session_factory, await make_user()
    form = {"csrf_token": web.csrf, "group_limit": "12", "retention_days": str(RETENTION_DAYS)}
    response = await web.client.post("/admin/system/quota", data=form)
    assert response.headers["location"].endswith("notice=saved")
    page = (await web.client.get("/admin/system")).text
    assert 'value="12"' in page and "填 0 表示不限制" in page

    path = f"/admin/users/{user.id}"
    response = await web.client.post(f"{path}/quota", data={**form, "group_limit": "3", "retention_days": ""})
    assert response.headers["location"].endswith("notice=saved")
    assert await effective(factory, user.id) == QuotaValues(3, RETENTION_DAYS)
    page = (await web.client.get(path)).text
    assert "单独设置配额" in page and "修改配额" in page

    for bad in ("abc", "-1", "1.5", str(MAX_GROUP_LIMIT + 1)):
        for target in ("/admin/system", path):
            response = await web.client.post(f"{target}/quota", data={**form, "group_limit": bad})
            assert response.headers["location"].endswith("notice=invalid"), bad
    response = await web.client.post("/admin/system/quota", data={**form, "group_limit": ""})
    assert response.headers["location"].endswith("notice=invalid")
    assert await effective(factory, user.id) == QuotaValues(3, RETENTION_DAYS)
    missing = await web.client.post(f"/admin/users/{MISSING_USER_ID}/quota", data=form)
    assert missing.status_code == HTTP_NOT_FOUND
    forged = {**form, "csrf_token": "forged"}
    for target in ("/admin/system", path):
        assert (await web.client.post(f"{target}/quota", data=forged)).status_code == HTTP_FORBIDDEN


async def test_admin_cannot_change_owner_over_http(web, make_user) -> None:
    admin = await make_user(role=Role.ADMIN)
    async with web_client(web) as client:
        csrf = await login_as(client, admin)
        page = await client.get(f"/admin/users/{web.owner.id}")
        assert page.status_code == HTTP_OK and "单独设置配额" not in page.text
        form = {"csrf_token": csrf, "group_limit": "1", "retention_days": ""}
        response = await client.post(f"/admin/users/{web.owner.id}/quota", data=form)
    assert response.status_code == HTTP_FORBIDDEN
    assert (await effective(web.context.session_factory, web.owner.id)).group_limit == QUOTA_UNLIMITED


async def test_staff_does_not_see_quota_card(web, make_user) -> None:
    staff, user = await make_user(role=Role.STAFF), await make_user()
    async with web_client(web) as client:
        await login_as(client, staff)
        page = await client.get(f"/admin/users/{user.id}")
    assert page.status_code == HTTP_OK and "关注的群数上限" not in page.text


# ---------------------------------------------------------------- 可接入的 QQ 数量


@pytest.fixture
def open_cap(monkeypatch) -> None:
    """放开多 QQ 的总闸；交付时它仍是 1。"""
    monkeypatch.setattr(slot_consts, "ACCOUNT_SLOT_LIMIT_CAP", MAX_ACCOUNT_SLOTS)


async def slot_limit(service: QuotaService, session_factory, user_id: int) -> int:
    async with session_factory() as session:
        return await service.load_slot_limit(session, user_id)


async def test_slot_limit_override_beats_default_beats_mode(web, make_user, open_cap) -> None:
    factory, admin_service = web.context.session_factory, web.context.quota_admin
    hosted, node = QuotaService(factory), QuotaService(factory, is_node_mode=True)
    alice, bob = await make_user(), await make_user()
    assert await slot_limit(hosted, factory, alice.id) == HOSTED_DEFAULT_SLOT_LIMIT == 1
    assert await slot_limit(node, factory, alice.id) == MAX_ACCOUNT_SLOTS

    await admin_service.update_defaults(web.owner, QuotaValues(QUOTA_UNLIMITED, QUOTA_UNLIMITED, 2))
    await admin_service.update_user_quota(web.owner, alice.id, QuotaOverride(slot_limit=3))
    for service in (hosted, node):
        assert await slot_limit(service, factory, alice.id) == 3
        assert await slot_limit(service, factory, bob.id) == 2
    # 覆盖与默认都清空之后回到按部署模式；清空不记「值不合法」
    await admin_service.update_user_quota(web.owner, alice.id, QuotaOverride())
    await admin_service.update_defaults(web.owner, QuotaValues(QUOTA_UNLIMITED, QUOTA_UNLIMITED))
    assert await slot_limit(hosted, factory, alice.id) == HOSTED_DEFAULT_SLOT_LIMIT
    assert await slot_limit(node, factory, alice.id) == MAX_ACCOUNT_SLOTS
    logs = await audit_logs(factory, AuditAction.USER_QUOTA_UPDATE)
    assert [(log.detail["slot_limit_from"], log.detail["slot_limit_to"]) for log in logs] == [(None, 3), (3, None)]


async def test_slot_limit_default_rejects_zero_and_overflow(web) -> None:
    for value in (QUOTA_UNLIMITED, MAX_ACCOUNT_SLOTS + 1):
        with pytest.raises(InvalidInputError):
            await web.context.quota_admin.update_defaults(web.owner, QuotaValues(QUOTA_UNLIMITED, 0, value))
    assert await audit_logs(web.context.session_factory, AuditAction.SYSTEM_SETTINGS_UPDATE) == []


async def test_slot_limit_is_capped_until_released(web, make_user, monkeypatch) -> None:
    factory, user = web.context.session_factory, await make_user()
    monkeypatch.setattr(slot_consts, "ACCOUNT_SLOT_LIMIT_CAP", 1)
    await set_override(factory, user.id, QuotaKey.SLOT_LIMIT, MAX_ACCOUNT_SLOTS)
    view = await web.context.quota_admin.get_user_quota(web.owner, user.id)
    assert (view.override.slot_limit, view.slot_limit) == (MAX_ACCOUNT_SLOTS, 1)


async def test_slot_limit_forms(web, make_user, open_cap) -> None:
    factory, user = web.context.session_factory, await make_user()
    form = {"csrf_token": web.csrf, "group_limit": "0", "retention_days": "0"}
    user_path = f"/admin/users/{user.id}"
    for path in ("/admin/system", user_path):
        for bad in ("0", "4", "-1", "abc"):
            response = await web.client.post(f"{path}/quota", data={**form, "slot_limit": bad})
            assert response.headers["location"].endswith("notice=invalid"), (path, bad)
    assert await slot_limit(web.context.quotas, factory, user.id) == 1
    system = (await web.client.get("/admin/system")).text
    assert re.search(r'name="slot_limit" type="number" min="1" max="3" value="" placeholder="1"', system)

    response = await web.client.post("/admin/system/quota", data={**form, "slot_limit": "2"})
    assert response.headers["location"].endswith("notice=saved")
    assert 'max="3" value="2" placeholder="1"' in (await web.client.get("/admin/system")).text
    assert 'max="3" value="" placeholder="默认：2"' in (await web.client.get(user_path)).text
    response = await web.client.post(f"{user_path}/quota", data={**form, "slot_limit": "3"})
    assert response.headers["location"].endswith("notice=saved")
    assert await slot_limit(web.context.quotas, factory, user.id) == 3
    page = (await web.client.get(user_path)).text
    assert re.search(r'可接入的 QQ 数量</dt><dd class="numeric">3 <span class="muted">单独设置', page)


# ---------------------------------------------------------------- 普通用户改不了


def test_quota_keys_are_not_user_settings() -> None:
    quota_keys = {key.value for key in QuotaKey}
    assert quota_keys.isdisjoint(key.value for key in UserSettingKey)
    assert quota_keys.isdisjoint(key.value for key in SystemSettingKey)


async def test_user_cannot_write_quota_by_any_form(web, make_user, monkeypatch) -> None:
    """直接 POST 管理端接口得 403；把配额字段塞进每一个设置接口也写不进去。"""
    isolate_rate_limiters(monkeypatch)
    factory, user = web.context.session_factory, await make_user()
    await set_default(factory, QuotaKey.GROUP_LIMIT, LIMIT)
    await set_override(factory, user.id, QuotaKey.RETENTION_DAYS, RETENTION_DAYS)
    before = await effective(factory, user.id)
    settings_paths = settings_post_paths()
    assert "/settings/mail" in settings_paths, settings_paths
    async with web_client(web) as client:
        csrf = await login_as(client, user)
        form = {
            "csrf_token": csrf,
            "group_limit": "0",
            "retention_days": "0",
            "slot_limit": str(MAX_ACCOUNT_SLOTS),
            QuotaKey.SLOT_LIMIT.value: str(MAX_ACCOUNT_SLOTS),
            QuotaKey.GROUP_LIMIT.value: "0",
            QuotaKey.RETENTION_DAYS.value: "0",
        }
        for path in ("/admin/system/quota", f"/admin/users/{user.id}/quota"):
            assert (await client.post(path, data=form)).status_code == HTTP_FORBIDDEN
        for path in [*settings_paths, "/account/profile"]:
            await client.post(path, data=form)
    assert await effective(factory, user.id) == before
    async with factory() as session:
        stored = await user_setting_dao.list_values(session, user.id, list(QuotaKey))
    assert stored == {QuotaKey.RETENTION_DAYS.value: str(RETENTION_DAYS)}


def settings_post_paths() -> list[str]:
    """设置路由模块里全部不带路径参数的 POST 接口。"""
    return sorted(
        route.path
        for route in iter_route_contexts(settings_router.routes)
        if route.path and "POST" in (route.methods or set()) and not re.search(r"\{", route.path)
    )
