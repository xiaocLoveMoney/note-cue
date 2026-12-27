"""管理后台的账号功能走一遍完整流程：注册、审批、登录、二步验证、改口令、找回口令、导出、注销，以及禁用即吊销。

共享服务的细节规则由事务前台的测试覆盖，这里只证明接到管理后台上之后能用。
"""

import re
import secrets
from email.message import EmailMessage
from urllib.parse import quote

import httpx
import pyotp
import pytest
from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AuditAction, Role, UserStatus
from note_cue.dao import user_dao
from note_cue.model.account_orm import AppUser, AuditLog
from note_cue_hub.consts.web_consts import HUB_TOTP_ISSUER
from note_cue_hub.model.orm import Node, NodeInstallToken
from tests.hub.conftest import HUB_PUBLIC_BASE_URL, HubWebEnv, MakeHubUser, MakeNode, hub_login

CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
LINK_TOKEN_PATTERN = re.compile(r"\?token=([A-Za-z0-9_\-]+)")
SEED_PATTERN = re.compile(r'<code id="totp-seed" class="totp-seed">([A-Z2-7]+)</code>')
SECRET_BYTES = 24
DIGEST_BYTES = 32
INVITE_DAYS = 7


def new_plain() -> str:
    """运行时生成的随机口令。"""
    return secrets.token_urlsafe(SECRET_BYTES)


async def submit(client: httpx.AsyncClient, page: str, fields: dict[str, str], action: str = "") -> httpx.Response:
    """打开 ``page`` 取 CSRF token，再把表单提交到 ``action``（缺省同 ``page``）。"""
    match = CSRF_PATTERN.search((await client.get(page)).text)
    assert match is not None, page
    return await client.post(action or page, data={"csrf_token": match.group(1), **fields})


def mail_token(message: EmailMessage) -> str:
    """账号邮件里的令牌；链接必须指向管理后台自己的地址。"""
    body = message.get_content()
    assert HUB_PUBLIC_BASE_URL in body
    match = LINK_TOKEN_PATTERN.search(body)
    assert match is not None
    return match.group(1)


async def load_user(env: HubWebEnv, username: str) -> AppUser | None:
    async with env.context.session_factory() as session:
        return await user_dao.get_by_username(session, username)


async def load_nodes(env: HubWebEnv, user_id: int) -> list[Node]:
    async with env.context.session_factory() as session:
        return list(await session.scalars(select(Node).where(Node.user_id == user_id).order_by(Node.id)))


async def test_register_approve_and_login(hub_web: HubWebEnv, hub_mails: list[EmailMessage]) -> None:
    created = await hub_web.context.invites.create(hub_web.owner, max_uses=1, valid_days=INVITE_DAYS, note="")
    visitor = hub_web.open_client()
    plain = new_plain()
    name = f"u_{secrets.token_hex(4)}"
    form = {
        "invite_code": created.code,
        "username": name,
        "email": f"{name}@example.test",
        "nickname": "",
        "password": plain,
        "password_confirm": plain,
    }
    assert "注册成功" in (await submit(visitor, "/register", form)).text
    user = await load_user(hub_web, name)
    assert user is not None
    assert user.status == UserStatus.PENDING
    assert (await visitor.get(f"/verify-email?token={mail_token(hub_mails[0])}")).status_code == 200

    credentials = {"identifier": name, "password": plain}
    assert (await submit(visitor, "/login", credentials)).status_code == 403
    await hub_web.context.user_admin.approve(hub_web.owner, user.id)
    response = await submit(visitor, "/login", credentials)
    assert (response.status_code, response.headers["location"]) == (303, "/")
    home = await visitor.get("/", follow_redirects=True)
    assert home.url.path == "/nodes"
    assert "还没有接入服务器" in home.text


async def test_registration_needs_a_valid_invite(hub_web: HubWebEnv) -> None:
    plain = new_plain()
    form = {
        "invite_code": secrets.token_urlsafe(SECRET_BYTES),
        "username": "someone",
        "email": "someone@example.test",
        "nickname": "",
        "password": plain,
        "password_confirm": plain,
    }
    response = await submit(hub_web.open_client(), "/register", form)
    assert response.status_code == 400
    assert await load_user(hub_web, "someone") is None


async def test_two_step_login(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user(role=Role.ADMIN)
    client = hub_web.open_client()
    response = await submit(client, "/login", {"identifier": user.username, "password": user.password})
    assert response.headers["location"] == "/login/totp"
    assert (await client.get("/nodes")).status_code == 303
    code = pyotp.TOTP(user.totp_seed).now()
    response = await submit(client, "/login/totp", {"code": code})
    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert (await client.get("/nodes")).status_code == 200


async def test_manager_without_two_step_is_sent_to_setup(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user(role=Role.ADMIN, totp=False)
    client = hub_web.open_client()
    csrf = await hub_login(client, user)
    assert (await client.get("/nodes")).headers["location"] == "/account/totp"
    page = await client.get("/account/totp")
    assert f"issuer={quote(HUB_TOTP_ISSUER)}" in page.text
    seed = SEED_PATTERN.search(page.text)
    assert seed is not None
    fields = {"csrf_token": csrf, "code": pyotp.TOTP(seed.group(1)).now()}
    assert "二步验证已开启" in (await client.post("/account/totp/enable", data=fields)).text
    assert (await client.get("/nodes")).status_code == 200


async def test_first_login_must_change_password(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user(must_change_password=True)
    client = hub_web.open_client()
    csrf = await hub_login(client, user)
    assert (await client.get("/nodes")).headers["location"] == "/account/password"
    fresh = new_plain()
    fields = {"csrf_token": csrf, "current_password": user.password, "password": fresh, "password_confirm": fresh}
    assert (await client.post("/account/password", data=fields)).status_code == 303
    assert (await client.get("/nodes")).status_code == 200


async def test_forgot_and_reset_password(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, hub_mails: list[EmailMessage]
) -> None:
    user = await make_hub_user()
    client = hub_web.open_client()
    response = await submit(client, "/forgot-password", {"identifier": user.username})
    assert response.status_code == 200
    page = f"/reset-password?token={(token := mail_token(hub_mails[-1]))}"
    fresh = new_plain()
    fields = {"token": token, "password": fresh, "password_confirm": fresh}
    assert (await submit(client, page, fields, "/reset-password")).status_code == 303
    assert (await submit(client, "/login", {"identifier": user.username, "password": fresh})).status_code == 303


async def test_export_has_own_servers_and_no_secrets(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user, other = await make_hub_user(), await make_hub_user()
    node = await make_node(user, name="书房")
    foreign = await make_node(other, name="别人的")
    client = hub_web.open_client()
    csrf = await hub_login(client, user)
    response = await client.post("/account/export", data={"csrf_token": csrf})
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"format_version", "exported_at", "account", "servers"}
    assert data["account"]["username"] == user.username
    assert [(row["public_id"], row["name"]) for row in data["servers"]] == [(node.public_id, "书房")]
    assert foreign.public_id not in response.text
    assert node.token_hash not in response.text
    assert "token" not in response.text
    assert "password" not in response.text


async def test_delete_account_removes_servers(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user, other = await make_hub_user(), await make_hub_user()
    await make_node(user)
    await make_node(other)
    client = hub_web.open_client()
    csrf = await hub_login(client, user)
    wrong = {"csrf_token": csrf, "current_password": new_plain(), "code": ""}
    assert (await client.post("/account/delete", data=wrong)).status_code == 401
    assert len(await load_nodes(hub_web, user.id)) == 1
    response = await client.post("/account/delete", data={**wrong, "current_password": user.password})
    assert response.headers["location"].startswith("/login")
    assert await load_user(hub_web, user.username) is None
    assert await load_nodes(hub_web, user.id) == []
    assert len(await load_nodes(hub_web, other.id)) == 1


async def test_owner_cannot_delete_account(hub_web: HubWebEnv) -> None:
    fields = {"csrf_token": hub_web.csrf, "current_password": hub_web.owner.password, "code": ""}
    assert (await hub_web.client.post("/account/delete", data=fields)).status_code == 403
    assert await load_user(hub_web, hub_web.owner.username) is not None


# ---------- 禁用即吊销（硬约束 47） ----------


async def add_install_token(env: HubWebEnv, node: Node, *, used_at: int | None = None) -> None:
    now = now_millis()
    async with env.context.session_factory() as session:
        token = NodeInstallToken(node_id=node.id, token_hash=secrets.token_hex(DIGEST_BYTES), expires_at=now)
        token.used_at = used_at
        token.gmt_create = now
        session.add(token)
        await session.commit()


async def test_disabling_user_revokes_node_tokens(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user, other = await make_hub_user(), await make_hub_user()
    node = await make_node(user)
    await make_node(user, token_hash=None, registered_at=None)
    await make_node(other)
    await add_install_token(hub_web, node)
    await add_install_token(hub_web, node, used_at=now_millis())
    await hub_web.context.user_admin.disable(hub_web.owner, user.id)
    registered, never_registered = await load_nodes(hub_web, user.id)
    assert registered.token_hash is None
    assert registered.revoked_at is not None
    assert never_registered.revoked_at is None
    assert (await load_nodes(hub_web, other.id))[0].token_hash is not None
    async with hub_web.context.session_factory() as session:
        remaining = list(await session.scalars(select(NodeInstallToken)))
        actions = set(await session.scalars(select(AuditLog.action)))
    assert [token.used_at is not None for token in remaining] == [True]
    assert AuditAction.USER_DISABLE in actions

    await hub_web.context.user_admin.enable(hub_web.owner, user.id)
    assert (await load_nodes(hub_web, user.id))[0].token_hash is None


async def test_failed_revocation_keeps_user_active(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤令牌与禁用在同一事务：撤不下来时账号也不能变成已禁用。"""
    user = await make_hub_user()
    await make_node(user)

    async def fail(*_args: object) -> int:
        raise RuntimeError("write failed")

    monkeypatch.setattr("note_cue_hub.dao.node_dao.revoke_for_user", fail)
    with pytest.raises(RuntimeError):
        await hub_web.context.user_admin.disable(hub_web.owner, user.id)
    row = await load_user(hub_web, user.username)
    assert row is not None
    assert row.status == UserStatus.ACTIVE
    assert (await load_nodes(hub_web, user.id))[0].token_hash is not None
