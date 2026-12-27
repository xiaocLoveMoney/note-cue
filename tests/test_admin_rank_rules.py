"""管理端等级规则（Service 层）：每一条规则直接调用 ``UserAdminService``，不经过 Web 层的权限依赖。

二次验证里的 TOTP 校验由 A 的 ``TotpService.verify`` 实现；这里换成按库内密钥现算验证码的替身，
只验证 M 的逻辑（口令错、验证码错都拒绝，且不留下任何改动）。
"""

import secrets
from dataclasses import dataclass

import pyotp
import pytest
from sqlalchemy import select

from note_cue.consts.auth_consts import AuditAction, AuthTokenPurpose, Role, UserStatus
from note_cue.dao import audit_dao, user_dao
from note_cue.dao.audit_dao import AuditQuery
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import AuditLog, AuthToken
from note_cue.service.user_admin_service import (
    AdminForbiddenError,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    ReauthFailedError,
)
from tests.fakes import TestUser

WRONG_SECRET_BYTES = 12
AUDIT_PAGE_SIZE = 100


@dataclass(frozen=True, slots=True)
class Actor:
    """``AdminActor`` 的最小实现。"""

    id: int
    username: str


def actor_of(user: TestUser) -> Actor:
    return Actor(user.id, user.username)


def reauth_of(user: TestUser) -> Reauth:
    """正确的二次验证：口令 + 当前验证码。"""
    return Reauth(user.password, pyotp.TOTP(user.totp_seed).now() if user.totp_seed else "")


def wrong_text() -> str:
    return secrets.token_urlsafe(WRONG_SECRET_BYTES)


@pytest.fixture
def fake_totp(web, monkeypatch):
    """用库里的 TOTP 密文现算验证码的替身（不做防重放，防重放归 A 测）。"""
    context = web.context

    async def verify(user_id: int, code: str) -> bool:
        async with context.session_factory() as session:
            row = await user_dao.get_user(session, user_id)
        if row is None or row.totp_secret is None:
            return False
        seed = context.secret_box.for_user(user_id).decrypt(row.totp_secret)
        return pyotp.TOTP(seed).verify(code, valid_window=1)

    monkeypatch.setattr(context.totp, "verify", verify)
    return verify


@pytest.fixture
def admin_service(web, fake_totp):
    return web.context.user_admin


async def load(web, user_id: int):
    async with web.context.session_factory() as session:
        return await user_dao.get_user(session, user_id)


async def audit_actions(web, target_user_id: int | None = None) -> list[str]:
    async with web.context.session_factory() as session:
        statement = select(AuditLog)
        if target_user_id is not None:
            statement = statement.where(AuditLog.target_user_id == target_user_id)
        return [row.action for row in await session.scalars(statement)]


# ---------------------------------------------------------------- 只能操作等级严格低于自己的账号


@pytest.mark.parametrize("target_role", [Role.STAFF, Role.ADMIN, Role.OWNER])
async def test_staff_cannot_touch_equal_or_higher(web, make_user, admin_service, target_role) -> None:
    staff = await make_user(role=Role.STAFF)
    target = await make_user(role=target_role) if target_role != Role.OWNER else web.owner
    for method in (admin_service.disable, admin_service.force_logout, admin_service.create_reset_link):
        with pytest.raises(AdminForbiddenError):
            await method(actor_of(staff), target.id)
    row = await load(web, target.id)
    assert row.status == UserStatus.ACTIVE
    assert await audit_actions(web, target.id) == []


async def test_staff_cannot_approve_pending_staff(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF)
    pending_staff = await make_user(role=Role.STAFF, status=UserStatus.PENDING)
    with pytest.raises(AdminForbiddenError):
        await admin_service.approve(actor_of(staff), pending_staff.id)


async def test_admin_cannot_touch_admin(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    other_admin = await make_user(role=Role.ADMIN)
    with pytest.raises(AdminForbiddenError):
        await admin_service.disable(actor_of(admin), other_admin.id)
    with pytest.raises(AdminForbiddenError):
        await admin_service.delete_user(actor_of(admin), other_admin.id, reauth_of(admin))


async def test_cannot_operate_self(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    with pytest.raises(AdminForbiddenError):
        await admin_service.disable(actor_of(admin), admin.id)
    with pytest.raises(AdminForbiddenError):
        await admin_service.force_logout(actor_of(web.owner), web.owner.id)
    with pytest.raises(AdminForbiddenError):
        await admin_service.change_role(actor_of(web.owner), web.owner.id, Role.ADMIN, reauth_of(web.owner))
    with pytest.raises(AdminForbiddenError):
        await admin_service.transfer_owner(actor_of(web.owner), web.owner.id, reauth_of(web.owner))


async def test_owner_cannot_be_disabled_demoted_or_deleted(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    with pytest.raises(AdminForbiddenError):
        await admin_service.disable(actor_of(admin), web.owner.id)
    with pytest.raises(AdminForbiddenError):
        await admin_service.change_role(actor_of(admin), web.owner.id, Role.USER, reauth_of(admin))
    with pytest.raises(AdminForbiddenError):
        await admin_service.delete_user(actor_of(admin), web.owner.id, reauth_of(admin))
    row = await load(web, web.owner.id)
    assert (row.role, row.status) == (Role.OWNER, UserStatus.ACTIVE)


async def test_owner_cannot_be_promoted_to_by_role_change(web, make_user, admin_service) -> None:
    user = await make_user(role=Role.USER)
    with pytest.raises(AdminForbiddenError):
        await admin_service.change_role(actor_of(web.owner), user.id, Role.OWNER, reauth_of(web.owner))
    assert (await load(web, user.id)).role == Role.USER


# ---------------------------------------------------------------- 权限点在 Service 层再校验一次


async def test_staff_has_no_role_change_or_delete_even_via_service(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF)
    user = await make_user(role=Role.USER)
    with pytest.raises(AdminForbiddenError):
        await admin_service.change_role(actor_of(staff), user.id, Role.USER, reauth_of(staff))
    with pytest.raises(AdminForbiddenError):
        await admin_service.delete_user(actor_of(staff), user.id, reauth_of(staff))
    with pytest.raises(AdminForbiddenError):
        await admin_service.transfer_owner(actor_of(staff), user.id, reauth_of(staff))
    assert await load(web, user.id) is not None


async def test_plain_user_has_no_admin_permission(web, make_user, admin_service) -> None:
    user = await make_user(role=Role.USER)
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    with pytest.raises(AdminForbiddenError):
        await admin_service.approve(actor_of(user), pending.id)


async def test_disabled_actor_is_rejected_even_with_stale_session(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF, status=UserStatus.DISABLED)
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    with pytest.raises(AdminForbiddenError):
        await admin_service.approve(actor_of(staff), pending.id)


async def test_actor_role_is_read_from_database(web, make_user, admin_service) -> None:
    """调用方传来的操作者只用 id；角色以库里的为准（已被降级的 admin 不能再删人）。"""
    admin = await make_user(role=Role.ADMIN)
    user = await make_user(role=Role.USER)
    await admin_service.change_role(actor_of(web.owner), admin.id, Role.USER, reauth_of(web.owner))
    with pytest.raises(AdminForbiddenError):
        await admin_service.delete_user(actor_of(admin), user.id, reauth_of(admin))


# ---------------------------------------------------------------- 改角色


async def test_admin_can_switch_between_user_and_staff(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    user = await make_user(role=Role.USER)
    before = await load(web, user.id)
    await admin_service.change_role(actor_of(admin), user.id, Role.STAFF, reauth_of(admin))
    after = await load(web, user.id)
    assert after.role == Role.STAFF
    assert after.session_version == before.session_version + 1
    await admin_service.change_role(
        actor_of(admin), user.id, Role.USER, Reauth(admin.password, pyotp.TOTP(admin.totp_seed).now())
    )
    assert (await load(web, user.id)).role == Role.USER


async def test_admin_cannot_grant_admin(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    staff = await make_user(role=Role.STAFF)
    with pytest.raises(AdminForbiddenError):
        await admin_service.change_role(actor_of(admin), staff.id, Role.ADMIN, reauth_of(admin))
    assert (await load(web, staff.id)).role == Role.STAFF


async def test_owner_can_grant_and_revoke_admin(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF)
    await admin_service.change_role(actor_of(web.owner), staff.id, Role.ADMIN, reauth_of(web.owner))
    assert (await load(web, staff.id)).role == Role.ADMIN
    await admin_service.change_role(actor_of(web.owner), staff.id, Role.USER, reauth_of(web.owner))
    assert (await load(web, staff.id)).role == Role.USER


async def test_same_role_is_conflict(web, make_user, admin_service) -> None:
    user = await make_user(role=Role.USER)
    with pytest.raises(AdminStateConflictError):
        await admin_service.change_role(actor_of(web.owner), user.id, Role.USER, reauth_of(web.owner))


# ---------------------------------------------------------------- 敏感动作必须二次验证


async def test_sensitive_actions_reject_wrong_password(web, make_user, admin_service) -> None:
    user = await make_user(role=Role.USER)
    bad = Reauth(wrong_text(), pyotp.TOTP(web.owner.totp_seed).now())
    with pytest.raises(ReauthFailedError):
        await admin_service.change_role(actor_of(web.owner), user.id, Role.STAFF, bad)
    with pytest.raises(ReauthFailedError):
        await admin_service.delete_user(actor_of(web.owner), user.id, bad)
    with pytest.raises(ReauthFailedError):
        await admin_service.transfer_owner(actor_of(web.owner), user.id, bad)
    row = await load(web, user.id)
    assert row is not None and row.role == Role.USER
    assert await audit_actions(web, user.id) == []


async def test_sensitive_actions_reject_missing_or_wrong_totp(web, make_user, admin_service) -> None:
    user = await make_user(role=Role.USER)
    for code in ("", wrong_text()):
        with pytest.raises(ReauthFailedError):
            await admin_service.delete_user(actor_of(web.owner), user.id, Reauth(web.owner.password, code))
    assert await load(web, user.id) is not None


# ---------------------------------------------------------------- 状态流转


async def test_status_transitions(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF)
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    await admin_service.approve(actor_of(staff), pending.id)
    row = await load(web, pending.id)
    assert row.status == UserStatus.ACTIVE
    assert row.approved_by == staff.id and row.approved_at is not None
    with pytest.raises(AdminStateConflictError):
        await admin_service.approve(actor_of(staff), pending.id)

    version = row.session_version
    await admin_service.disable(actor_of(staff), pending.id)
    row = await load(web, pending.id)
    assert row.status == UserStatus.DISABLED and row.session_version == version + 1
    with pytest.raises(AdminStateConflictError):
        await admin_service.disable(actor_of(staff), pending.id)
    await admin_service.enable(actor_of(staff), pending.id)
    assert (await load(web, pending.id)).status == UserStatus.ACTIVE


async def test_rejected_is_terminal_but_deletable(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF)
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    await admin_service.reject(actor_of(staff), pending.id)
    assert (await load(web, pending.id)).status == UserStatus.REJECTED
    for method in (admin_service.approve, admin_service.enable, admin_service.disable):
        with pytest.raises(AdminStateConflictError):
            await method(actor_of(staff), pending.id)
    with pytest.raises(AdminStateConflictError):
        await admin_service.create_reset_link(actor_of(staff), pending.id)
    await admin_service.delete_user(actor_of(web.owner), pending.id, reauth_of(web.owner))
    assert await load(web, pending.id) is None


async def test_missing_target_is_not_found(web, admin_service) -> None:
    with pytest.raises(AdminTargetNotFoundError):
        await admin_service.disable(actor_of(web.owner), web.owner.id + 10_000)
    with pytest.raises(AdminTargetNotFoundError):
        await admin_service.get_detail(actor_of(web.owner), web.owner.id + 10_000)


# ---------------------------------------------------------------- 重置链接、强制下线、删除、转让


async def test_reset_link_stores_only_digest(web, make_user, admin_service) -> None:
    # 没配系统发信：只有 owner 能生成并看到链接（R 审阅 M4）
    user = await make_user(role=Role.USER)
    first = (await admin_service.create_reset_link(web.owner, user.id)).plain
    second = (await admin_service.create_reset_link(web.owner, user.id)).plain
    async with web.context.session_factory() as session:
        tokens = list(await session.scalars(select(AuthToken).where(AuthToken.user_id == user.id)))
        logs, _ = await audit_dao.list_page(
            session, AuditQuery(AuditAction.USER_RESET_LINK, "", "", 1, AUDIT_PAGE_SIZE)
        )
    assert {token.purpose for token in tokens} == {AuthTokenPurpose.ADMIN_RESET}
    by_hash = {token.token_hash: token for token in tokens}
    assert by_hash[token_digest(first)].used_at is not None, "older admin reset token is invalidated"
    assert by_hash[token_digest(second)].used_at is None
    assert first not in str([log.detail for log in logs]) and second not in str([log.detail for log in logs])


async def test_force_logout_bumps_session_version(web, make_user, admin_service) -> None:
    staff = await make_user(role=Role.STAFF)
    user = await make_user(role=Role.USER)
    before = (await load(web, user.id)).session_version
    await admin_service.force_logout(actor_of(staff), user.id)
    assert (await load(web, user.id)).session_version == before + 1


async def test_delete_keeps_audit_with_name_snapshot(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    user = await make_user(role=Role.USER)
    await admin_service.delete_user(actor_of(admin), user.id, reauth_of(admin))
    assert await load(web, user.id) is None
    async with web.context.session_factory() as session:
        logs = list(await session.scalars(select(AuditLog).where(AuditLog.action == AuditAction.USER_DELETE)))
    assert [(log.target_name, log.actor_name) for log in logs] == [(user.username, admin.username)]


async def test_transfer_owner_swaps_roles_in_one_step(web, make_user, admin_service) -> None:
    admin = await make_user(role=Role.ADMIN)
    refreshed = await admin_service.transfer_owner(actor_of(web.owner), admin.id, reauth_of(web.owner))
    assert refreshed.id == web.owner.id and refreshed.role == Role.ADMIN
    assert (await load(web, admin.id)).role == Role.OWNER
    async with web.context.session_factory() as session:
        owners = await user_dao.list_users_page(session, user_dao.UserQuery(None, Role.OWNER, "", 1, 10))
    assert owners[1] == 1


async def test_transfer_owner_requires_active_target(web, make_user, admin_service) -> None:
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    with pytest.raises(AdminStateConflictError):
        await admin_service.transfer_owner(actor_of(web.owner), pending.id, reauth_of(web.owner))
    assert (await load(web, web.owner.id)).role == Role.OWNER


# ---------------------------------------------------------------- 每个管理动作都写审计


async def test_every_admin_action_is_audited(web, make_user, admin_service) -> None:
    owner = actor_of(web.owner)
    a = await make_user(role=Role.USER, status=UserStatus.PENDING)
    b = await make_user(role=Role.USER, status=UserStatus.PENDING)
    c = await make_user(role=Role.ADMIN)
    await admin_service.approve(owner, a.id)
    await admin_service.reject(owner, b.id)
    await admin_service.disable(owner, a.id)
    await admin_service.enable(owner, a.id)
    await admin_service.create_reset_link(owner, a.id)
    await admin_service.force_logout(owner, a.id)
    await admin_service.change_role(owner, a.id, Role.STAFF, reauth_of(web.owner))
    await admin_service.delete_user(owner, b.id, reauth_of(web.owner))
    await admin_service.transfer_owner(owner, c.id, reauth_of(web.owner))
    actions = await audit_actions(web)
    expected = {
        AuditAction.USER_APPROVE,
        AuditAction.USER_REJECT,
        AuditAction.USER_DISABLE,
        AuditAction.USER_ENABLE,
        AuditAction.USER_RESET_LINK,
        AuditAction.USER_FORCE_LOGOUT,
        AuditAction.USER_ROLE_CHANGE,
        AuditAction.USER_DELETE,
        AuditAction.OWNER_TRANSFER,
    }
    assert expected <= set(actions)
    async with web.context.session_factory() as session:
        logs = list(await session.scalars(select(AuditLog)))
    assert all(log.actor_name == web.owner.username for log in logs)
    secrets_in_detail = [web.owner.password, b.password, a.password]
    assert not any(secret in str(log.detail) for log in logs for secret in secrets_in_detail)


async def test_real_totp_service_rejects_replayed_code(web, make_user) -> None:
    """不用替身：经 A 的 ``TotpService.verify``，同一验证码第二次使用被拒（防重放）。"""
    service = web.context.user_admin
    first = await make_user(role=Role.USER)
    second = await make_user(role=Role.USER)
    reauth = reauth_of(web.owner)
    await service.change_role(actor_of(web.owner), first.id, Role.STAFF, reauth)
    with pytest.raises(ReauthFailedError):
        await service.change_role(actor_of(web.owner), second.id, Role.STAFF, reauth)
    assert (await load(web, first.id)).role == Role.STAFF
    assert (await load(web, second.id)).role == Role.USER


async def test_approve_with_real_review_mail_degrades_without_smtp(web, make_user) -> None:
    """不用替身：没配系统 SMTP 时 A 的 ``send_review_result_mail`` 返回 False，审批照样生效。"""
    pending = await make_user(role=Role.USER, status=UserStatus.PENDING)
    response = await web.client.post(f"/admin/users/{pending.id}/approve", data={"csrf_token": web.csrf})
    assert response.headers["location"] == f"/admin/users/{pending.id}?notice=approved_mail_skipped"
    assert (await load(web, pending.id)).status == UserStatus.ACTIVE


async def test_read_only_admin_pages_recheck_role_in_service(web, make_user, admin_service) -> None:
    """R 审阅 L8：审计页与系统设置页的读取在服务层按库里的角色再校验一次。"""
    staff = await make_user(role=Role.STAFF)
    query = AuditQuery(None, "", "", 1, AUDIT_PAGE_SIZE)
    with pytest.raises(AdminForbiddenError):
        await admin_service.list_audit_page(actor_of(staff), query)
    with pytest.raises(AdminForbiddenError):
        await admin_service.list_audit_for_target(actor_of(staff), staff.id, AUDIT_PAGE_SIZE)
    with pytest.raises(AdminForbiddenError):
        await admin_service.system_overview(actor_of(staff))
    admin = await make_user(role=Role.ADMIN)
    await admin_service.list_audit_page(actor_of(admin), query)
    overview = await admin_service.system_overview(actor_of(admin))
    assert overview.smtp_host == "" and overview.smtp_user == ""
