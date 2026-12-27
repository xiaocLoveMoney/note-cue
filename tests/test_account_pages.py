"""账号页：两道门（必须改口令、staff 必须开 TOTP）、改口令后旧 Cookie 失效、TOTP 开启 / 关闭与恢复码一次性、
资料与邮箱验证重发、数据导出不含密钥、自助注销级联删除、owner 不可注销。"""

import json
import re
import secrets
import time

import httpx
import pyotp
import pytest
from sqlalchemy import func, select

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    RECOVERY_CODE_COUNT,
    VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR,
    AuditAction,
    Role,
)
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES, SESSION_COOKIE_NAME
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import AppUser, Feedback, GroupInfo, NoticeItem, UserSetting
from tests import test_auth_flow as flow
from tests.fakes import TestUser, login_as, logout_client
from tests.test_auth_flow import (
    AuthEnv,
    audit_actions,
    client_for,
    get_user,
    new_plain,
    post_login,
    post_totp,
    wrong_totp_code,
)

# 复用认证流程测试的夹具：应用环境（截获邮件）与每个测试一套新的频控器
auth_env = flow.auth_env
fresh_limiters = flow.fresh_limiters

SEED_PATTERN = re.compile(r'<code id="totp-seed" class="totp-seed">([A-Z2-7]+)</code>')
RECOVERY_PATTERN = re.compile(r"<li>([A-Za-z0-9_\-]+)</li>")
GROUP_ID = 900000001
SEEDED_ROWS_PER_USER = 4
SECRET_MARKERS = ("password_hash", "totp_secret", "recovery_code", "calendar_token", "llm_api_key")
CURRENT = "current_password"
NEW = "password"
CONFIRM = "password_confirm"


async def post_form(env: AuthEnv, path: str, csrf: str, fields: dict[str, str] | None = None) -> httpx.Response:
    return await env.client.post(path, data={"csrf_token": csrf, **(fields or {})})


def change_fields(current: str, fresh: str) -> dict[str, str]:
    return {CURRENT: current, NEW: fresh, CONFIRM: fresh}


async def enable_totp(env: AuthEnv, csrf: str) -> tuple[str, list[str]]:
    """走一遍开启流程，返回（密钥, 恢复码）。"""
    page = await env.client.get("/account/totp")
    seed = SEED_PATTERN.search(page.text).group(1)
    response = await post_form(env, "/account/totp/enable", csrf, {"code": pyotp.TOTP(seed).now()})
    assert response.status_code == 200
    codes = RECOVERY_PATTERN.findall(response.text)
    assert len(codes) == RECOVERY_CODE_COUNT
    return seed, codes


# ---------- 两道门 ----------


async def test_must_change_password_gate(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    user = await make_user(role=Role.USER, must_change_password=True)
    csrf = await login_as(auth_env.client, user)
    blocked = await auth_env.client.get("/today")
    assert blocked.status_code == 303
    assert blocked.headers["location"] == "/account/password"
    assert (await auth_env.client.get("/account?tab=profile")).status_code == 303
    page = await auth_env.client.get("/account/password")
    assert page.status_code == 200
    assert "请先修改口令" in page.text
    changed = await post_form(auth_env, "/account/password", csrf, change_fields(user.password, new_plain()))
    assert changed.status_code == 303
    assert (await auth_env.client.get("/account")).status_code == 200
    assert not (await get_user(session_factory, user.id)).must_change_password


async def test_staff_must_enable_totp_gate(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    staff = await make_user(role=Role.STAFF, totp=False)
    csrf = await login_as(auth_env.client, staff)
    blocked = await auth_env.client.get("/today")
    assert blocked.status_code == 303
    assert blocked.headers["location"] == "/account/totp"
    page = await auth_env.client.get("/account/totp")
    assert page.status_code == 200
    assert "请先开启二步验证" in page.text
    await enable_totp(auth_env, csrf)
    assert (await auth_env.client.get("/account")).status_code == 200
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.TOTP_ENABLE in actions


async def test_unknown_tab_is_rejected(auth_env: AuthEnv, make_user) -> None:
    await login_as(auth_env.client, await make_user(role=Role.USER))
    assert (await auth_env.client.get("/account?tab=unknown")).status_code == 422
    for tab in ("profile", "password", "totp", "data"):
        assert (await auth_env.client.get(f"/account?tab={tab}")).status_code == 200


# ---------- 改口令 ----------


async def test_change_password_logs_out_other_devices(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER)
    async with client_for(auth_env) as other_device:
        await login_as(other_device, user)
        csrf = await login_as(auth_env.client, user)
        response = await post_form(auth_env, "/account/password", csrf, change_fields(user.password, new_plain()))
        assert response.status_code == 303
        assert (await auth_env.client.get("/account")).status_code == 200
        assert (await other_device.get("/account")).status_code == 303
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.PASSWORD_CHANGE in actions


async def test_change_password_wrong_current_is_rejected_and_locked(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER)
    csrf = await login_as(auth_env.client, user)
    fresh = new_plain()
    for _ in range(LOGIN_MAX_FAILURES):
        response = await post_form(auth_env, "/account/password", csrf, change_fields(new_plain(), fresh))
        assert response.status_code == 401
    locked = await post_form(auth_env, "/account/password", csrf, change_fields(user.password, fresh))
    assert locked.status_code == 429


# ---------- TOTP ----------


async def test_recovery_code_works_once(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    user = await make_user(role=Role.USER, totp=False)
    csrf = await login_as(auth_env.client, user)
    _, codes = await enable_totp(auth_env, csrf)
    logout_client(auth_env.client)
    assert (await post_login(auth_env.client, user.username, user.password)).status_code == 303
    assert (await post_totp(auth_env.client, codes[0])).status_code == 303
    async with client_for(auth_env) as other:
        assert (await post_login(other, user.username, user.password)).status_code == 303
        reused = await post_totp(other, codes[0])
        assert reused.status_code == 401
        assert (await post_totp(other, codes[1])).status_code == 303
    row = await get_user(session_factory, user.id)
    assert len(row.recovery_code_hashes) == RECOVERY_CODE_COUNT - 2
    assert all(code not in json.dumps(row.recovery_code_hashes) for code in codes)


async def test_recovery_code_tolerates_separators_and_case(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER, totp=False)
    csrf = await login_as(auth_env.client, user)
    _, codes = await enable_totp(auth_env, csrf)
    code = codes[0]
    typed = f" {code[:4].upper()}-{code[4:]} "
    assert await auth_env.context.totp.verify(user.id, typed)
    assert not await auth_env.context.totp.verify(user.id, code)


async def test_totp_service_rejects_replay(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER, totp=True)
    code = pyotp.TOTP(user.totp_seed).now()
    assert await auth_env.context.totp.verify(user.id, code)
    assert not await auth_env.context.totp.verify(user.id, code)
    no_totp = await make_user(role=Role.USER, totp=False)
    assert not await auth_env.context.totp.verify(no_totp.id, code)


async def test_enable_with_wrong_code_does_nothing(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER, totp=False)
    csrf = await login_as(auth_env.client, user)
    page = await auth_env.client.get("/account/totp")
    seed = SEED_PATTERN.search(page.text).group(1)
    response = await post_form(auth_env, "/account/totp/enable", csrf, {"code": wrong_totp_code(seed)})
    assert response.status_code == 401
    assert (await get_user(session_factory, user.id)).totp_secret is None
    again = await auth_env.client.get("/account/totp")
    assert SEED_PATTERN.search(again.text).group(1) == seed


async def test_disable_totp_requires_current_password(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory
) -> None:
    user = await make_user(role=Role.USER, totp=True)
    csrf = await login_as(auth_env.client, user)
    wrong = await post_form(auth_env, "/account/totp/disable", csrf, {CURRENT: new_plain()})
    assert wrong.status_code == 401
    assert (await get_user(session_factory, user.id)).totp_secret is not None
    right = await post_form(auth_env, "/account/totp/disable", csrf, {CURRENT: user.password})
    assert right.status_code == 303
    row = await get_user(session_factory, user.id)
    assert row.totp_secret is None
    assert row.recovery_code_hashes == []
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.TOTP_DISABLE in actions


# ---------- 资料与邮箱验证 ----------


async def test_profile_update_and_email_change(auth_env: AuthEnv, make_user, session_factory: SessionFactory) -> None:
    user = await make_user(role=Role.USER)
    csrf = await login_as(auth_env.client, user)
    nickname_only = await post_form(auth_env, "/account/profile", csrf, {"nickname": "小明", "email": user.email})
    assert nickname_only.status_code == 303
    assert (await get_user(session_factory, user.id)).nickname == "小明"
    new_email = f"moved_{secrets.token_hex(4)}@example.test"
    no_current = await post_form(auth_env, "/account/profile", csrf, {"nickname": "小明", "email": new_email})
    assert no_current.status_code == 401
    # 保存失败：说明写在「当前口令」旁边，已填的新昵称与新邮箱留着
    assert 'id="profile_current-error"' in no_current.text and f'value="{new_email}"' in no_current.text
    typo = await post_form(auth_env, "/account/profile", csrf, {"nickname": "小红", "email": "not-an-email"})
    assert typo.status_code == 400 and 'id="email-error"' in typo.text
    assert 'value="小红"' in typo.text and 'value="not-an-email"' in typo.text
    fields = {"nickname": "小明", "email": new_email.upper(), CURRENT: user.password}
    changed = await post_form(auth_env, "/account/profile", csrf, fields)
    assert changed.status_code == 303
    row = await get_user(session_factory, user.id)
    assert row.email == new_email
    assert not row.is_email_verified
    assert auth_env.mails[-1]["To"] == new_email


async def test_email_taken_by_someone_else(auth_env: AuthEnv, make_user, owner_user: TestUser) -> None:
    user = await make_user(role=Role.USER)
    csrf = await login_as(auth_env.client, user)
    fields = {"nickname": "", "email": owner_user.email, CURRENT: user.password}
    response = await post_form(auth_env, "/account/profile", csrf, fields)
    assert response.status_code == 400
    assert "已被其他账号使用" in response.text


async def test_resend_verification_is_rate_limited(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER)
    csrf = await login_as(auth_env.client, user)
    for _ in range(VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR):
        response = await post_form(auth_env, "/account/verify-email/resend", csrf)
        assert response.headers["location"].endswith("notice=verify_sent")
    limited = await post_form(auth_env, "/account/verify-email/resend", csrf)
    assert limited.headers["location"].endswith("notice=verify_limited")
    assert len(auth_env.mails) == VERIFY_RESEND_ACCOUNT_MAX_PER_HOUR


# ---------- 导出与注销 ----------


async def _seed_business_rows(session_factory: SessionFactory, user_id: int) -> None:
    now = now_millis()
    async with session_factory() as session:
        session.add(GroupInfo(user_id=user_id, group_id=GROUP_ID, name="班级群", gmt_create=now, gmt_modified=now))
        item = NoticeItem(
            user_id=user_id,
            title="周五班会",
            category="event",
            urgency="normal",
            fingerprint=secrets.token_hex(8),
            group_id=GROUP_ID,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(item)
        await session.flush()
        feedback = Feedback(
            user_id=user_id, item_id=item.id, verdict="relevant", source_text="", expected={}, gmt_create=now
        )
        session.add(feedback)
        session.add(
            UserSetting(user_id=user_id, key="mail_to", value="x@example.test", gmt_create=now, gmt_modified=now)
        )
        await session.commit()


async def _count_rows(session_factory: SessionFactory, user_id: int) -> int:
    total = 0
    async with session_factory() as session:
        for model in (GroupInfo, NoticeItem, Feedback, UserSetting):
            total += await session.scalar(select(func.count()).select_from(model).where(model.user_id == user_id))
    return total


async def test_export_contains_own_data_without_secrets(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory, owner_user: TestUser
) -> None:
    user = await make_user(role=Role.USER, totp=True)
    await _seed_business_rows(session_factory, user.id)
    await _seed_business_rows(session_factory, owner_user.id)
    csrf = await login_as(auth_env.client, user)
    response = await post_form(auth_env, "/account/export", csrf)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]
    payload = response.json()
    assert payload["account"]["username"] == user.username
    assert payload["account"]["is_totp_enabled"] is True
    assert [item["title"] for item in payload["items"]] == ["周五班会"]
    assert len(payload["feedback"]) == 1
    assert [group["group_id"] for group in payload["groups"]] == [GROUP_ID]
    text = response.text
    assert all(marker not in text for marker in SECRET_MARKERS)
    assert user.totp_seed not in text
    actions = [log.action for log in await audit_actions(session_factory)]
    assert AuditAction.ACCOUNT_EXPORT in actions
    # R 审阅 L5：按用户冷却，紧接着再导出被拒，且不再写审计
    again = await post_form(auth_env, "/account/export", csrf)
    assert again.status_code == 429
    later_actions = [log.action for log in await audit_actions(session_factory)]
    assert later_actions.count(AuditAction.ACCOUNT_EXPORT) == 1


async def test_self_delete_cascades(
    auth_env: AuthEnv, make_user, session_factory: SessionFactory, owner_user: TestUser
) -> None:
    user = await make_user(role=Role.USER, totp=True)
    await _seed_business_rows(session_factory, user.id)
    await _seed_business_rows(session_factory, owner_user.id)
    csrf = await login_as(auth_env.client, user)
    cookie = auth_env.client.cookies.get(SESSION_COOKIE_NAME)
    wrong = {CURRENT: user.password, "code": wrong_totp_code(user.totp_seed)}
    assert (await post_form(auth_env, "/account/delete", csrf, wrong)).status_code == 401
    assert await get_user(session_factory, user.id) is not None
    right = {CURRENT: user.password, "code": pyotp.TOTP(user.totp_seed).at(time.time())}
    response = await post_form(auth_env, "/account/delete", csrf, right)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?notice=deleted"
    assert await get_user(session_factory, user.id) is None
    assert await _count_rows(session_factory, user.id) == 0
    assert await _count_rows(session_factory, owner_user.id) == SEEDED_ROWS_PER_USER
    async with client_for(auth_env) as other:
        other.cookies.set(SESSION_COOKIE_NAME, cookie)
        assert (await other.get("/account")).status_code == 303
    deletions = [log for log in await audit_actions(session_factory) if log.action == AuditAction.ACCOUNT_DELETE]
    assert len(deletions) == 1
    assert deletions[0].actor_name == user.username
    assert deletions[0].actor_id is None


async def test_owner_cannot_self_delete(
    auth_env: AuthEnv, owner_user: TestUser, session_factory: SessionFactory
) -> None:
    csrf = await login_as(auth_env.client, owner_user)
    page = await auth_env.client.get("/account?tab=data")
    assert "owner 账号不能注销" in page.text
    fields = {CURRENT: owner_user.password, "code": pyotp.TOTP(owner_user.totp_seed).now()}
    response = await post_form(auth_env, "/account/delete", csrf, fields)
    assert response.status_code == 403
    async with session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(AppUser).where(AppUser.id == owner_user.id))
    assert count == 1


@pytest.mark.parametrize("path", ["/account/export", "/account/delete", "/account/totp/disable"])
async def test_account_posts_require_csrf(auth_env: AuthEnv, make_user, path: str) -> None:
    user = await make_user(role=Role.USER)
    await login_as(auth_env.client, user)
    response = await post_form(auth_env, path, secrets.token_urlsafe(16), {CURRENT: user.password})
    assert response.status_code == 403


# ---------- R 审阅 L2：开关 TOTP 吊销其他会话，已开启时不能再开 ----------


async def test_stale_setup_seed_cannot_rebind_totp(auth_env: AuthEnv, make_user, session_factory) -> None:
    """设备甲打开过绑定页（Cookie 里有待绑定密钥），设备乙完成绑定后，甲的会话失效，不能用旧密钥重新绑定。"""
    user = await make_user(role=Role.USER, totp=False)
    csrf_a = await login_as(auth_env.client, user)
    page_a = await auth_env.client.get("/account/totp")
    stale_seed = SEED_PATTERN.search(page_a.text).group(1)
    async with client_for(auth_env) as device_b:
        csrf_b = await login_as(device_b, user)
        seed_b = SEED_PATTERN.search((await device_b.get("/account/totp")).text).group(1)
        enabled = await device_b.post(
            "/account/totp/enable", data={"csrf_token": csrf_b, "code": pyotp.TOTP(seed_b).now()}
        )
        assert enabled.status_code == 200
        # 开启后乙自己换了新会话，仍然登录着
        assert (await device_b.get("/account?tab=totp")).status_code == 200
    secret_after_bind = (await get_user(session_factory, user.id)).totp_secret
    response = await post_form(auth_env, "/account/totp/enable", csrf_a, {"code": pyotp.TOTP(stale_seed).now()})
    assert response.status_code == 303 and response.headers["location"].startswith("/login")
    assert (await get_user(session_factory, user.id)).totp_secret == secret_after_bind


async def test_enable_refused_when_already_enabled(auth_env: AuthEnv, make_user, session_factory) -> None:
    from note_cue.service.totp_service import TotpAlreadyEnabledError

    user = await make_user(role=Role.USER, totp=True)
    seed = pyotp.random_base32()
    with pytest.raises(TotpAlreadyEnabledError):
        await auth_env.context.totp.enable(user, seed, pyotp.TOTP(seed).now())


async def test_disable_totp_revokes_other_sessions(auth_env: AuthEnv, make_user) -> None:
    user = await make_user(role=Role.USER, totp=True)
    csrf = await login_as(auth_env.client, user)
    async with client_for(auth_env) as other:
        await login_as(other, user)
        response = await post_form(auth_env, "/account/totp/disable", csrf, {CURRENT: user.password})
        assert response.status_code == 303
        assert (await other.get("/account")).status_code == 303
    assert (await auth_env.client.get("/account")).status_code == 200
