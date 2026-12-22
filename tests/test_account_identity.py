"""R 审阅 H1：删号后 id 被复用时，被删账号手里的旧 Cookie 不能接管新账号。"""

from pathlib import Path

import httpx
from sqlalchemy import update

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import AppUser, new_account_key
from tests.conftest import TEST_BASE_URL, MakeUser
from tests.fakes import ScriptedCompleter, TestUser, login_as, make_settings

ACCOUNT_PATH = "/account"
LOGIN_PATH = "/login"
HTTP_SEE_OTHER = 303


async def test_deleted_account_cookie_cannot_take_over_next_account(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, owner_user: TestUser, make_user: MakeUser
) -> None:
    settings = make_settings(tmp_path, database_url=database_url)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    app = create_app(context)
    try:
        victim = await make_user(role=Role.USER, status=UserStatus.PENDING)
        await context.user_admin.approve(owner_user, victim.id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as old_client:
            csrf = await login_as(old_client, victim)
            saved_cookies = dict(old_client.cookies)
            deleted = await old_client.post(
                "/account/delete", data={"csrf_token": csrf, "current_password": victim.password}
            )
            assert deleted.status_code == HTTP_SEE_OTHER
        newcomer = await make_user(role=Role.USER, status=UserStatus.PENDING)
        await context.user_admin.approve(owner_user, newcomer.id)
        assert newcomer.id != victim.id, "SQLite must not reuse the id of a deleted account"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL, cookies=saved_cookies
        ) as attacker:
            response = await attacker.get(ACCOUNT_PATH)
        assert response.status_code == HTTP_SEE_OTHER
        assert response.headers["location"].startswith(LOGIN_PATH)
    finally:
        await context.close()


async def test_session_with_other_account_key_is_rejected(web, session_factory: SessionFactory) -> None:
    """模拟 id 被复用：库里同一个 id 换了账号标识（等同于换了一个人），旧会话立即失效。"""
    assert (await web.client.get(ACCOUNT_PATH)).status_code == 200
    async with session_factory() as session:
        await session.execute(update(AppUser).where(AppUser.id == web.owner.id).values(account_key=new_account_key()))
        await session.commit()
    response = await web.client.get(ACCOUNT_PATH)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"].startswith(LOGIN_PATH)
