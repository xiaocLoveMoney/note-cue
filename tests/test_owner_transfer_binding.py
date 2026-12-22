"""R 审阅 M1：环境变量里的个人项、CALENDAR_TOKEN、0 号槽位（QQ 接入）只归初始 owner，不跟着 owner 角色转让。"""

import secrets
from pathlib import Path

import httpx
import pyotp

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.slot_consts import LEGACY_SLOT_ID
from note_cue.dao import qq_slot_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.manager.secret_box import SecretBox
from note_cue.service.bootstrap_service import BootstrapService
from note_cue.service.user_admin_service import Reauth
from tests.conftest import TEST_BASE_URL, MakeUser, UnreachableLlbot
from tests.fakes import ScriptedCompleter, TestUser, login_as, make_settings
from tests.fakes_llbot import bind_legacy_slot, start_runtime_of

QQ_PAGE_PATH = "/qq"
QQ_STATUS_PATH = "/qq/status"
QQ_LOGOUT_PATH = "/qq/logout"
QQ_PASSWORD_PATHS = ("/qq/password", "/qq/password/clear")
QQ_NO_RUNTIME_LOCATION = "/qq?slot_notice=no_runtime"
HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409
QQ_WIZARD_MARKER = "data-current-step"
QQ_APPLY_MARKER = 'data-slot-panel="apply"'


def _operator_mail() -> str:
    return f"op{secrets.token_hex(3)}@example.com"


async def _transfer(context, owner: TestUser, target_id: int) -> None:
    reauth = Reauth(owner.password, pyotp.TOTP(owner.totp_seed).now())
    await context.user_admin.transfer_owner(owner, target_id, reauth)


async def _bootstrap(session_factory: SessionFactory, settings) -> int | None:
    box = SecretBox(settings.session_secret.get_secret_value())
    return await BootstrapService(session_factory, settings, box, PasswordHasher()).run()


async def test_env_defaults_stay_with_initial_owner_after_transfer(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, owner_user: TestUser, make_user: MakeUser
) -> None:
    operator_mail = _operator_mail()
    settings = make_settings(tmp_path, database_url=database_url, mail_to=operator_mail)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    try:
        newcomer = await make_user(role=Role.USER, status=UserStatus.ACTIVE)
        await _transfer(context, owner_user, newcomer.id)
        assert await context.user_settings.current_recipient(newcomer.id) is None
        assert await context.user_settings.current_recipient(owner_user.id) == operator_mail
    finally:
        await context.close()


async def test_bootstrap_keeps_calendar_token_and_qq_with_initial_owner(
    tmp_path: Path,
    database_url: str,
    session_factory: SessionFactory,
    owner_user: TestUser,
    make_user: MakeUser,
    unreachable_llbot: UnreachableLlbot,
) -> None:
    """转让并重启之后，日历 token 与 0 号槽位仍归原账号；新 owner 没有槽位，碰不到 0 号。"""
    settings = make_settings(tmp_path, database_url=database_url)
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    # 新 owner 已开 TOTP，才不会被「管理角色必须开 TOTP」的门拦住
    newcomer = await make_user(role=Role.USER, status=UserStatus.ACTIVE, totp=True)
    try:
        await bind_legacy_slot(context, owner_user.id)
        await _transfer(context, owner_user, newcomer.id)
    finally:
        await context.close()

    # 重启：bootstrap 仍返回初始 owner，日历 token 不写给新 owner
    operator_id = await _bootstrap(session_factory, settings)
    assert operator_id == owner_user.id
    async with session_factory() as session:
        new_owner = await user_dao.get_user(session, newcomer.id)
        old_owner = await user_dao.get_user(session, owner_user.id)
    assert new_owner is not None and new_owner.role == Role.OWNER
    assert new_owner.calendar_token_hash is None
    assert old_owner is not None and old_owner.calendar_token_hash

    restarted = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=operator_id)
    try:
        # 按库里记录的占用者启动运行时，这里不重新绑定
        assert await start_runtime_of(restarted, newcomer.id) is None
        assert await start_runtime_of(restarted, owner_user.id) is not None
        transport = httpx.ASGITransport(app=create_app(restarted))
        async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
            csrf = await login_as(client, newcomer)
            page = await client.get(QQ_PAGE_PATH)
            assert page.status_code == HTTP_OK
            assert QQ_APPLY_MARKER in page.text and QQ_WIZARD_MARKER not in page.text
            assert (await client.get(QQ_STATUS_PATH)).status_code == HTTP_CONFLICT
            logout = await client.post(QQ_LOGOUT_PATH, data={"csrf_token": csrf})
            assert logout.status_code == HTTP_SEE_OTHER and logout.headers["location"] == QQ_NO_RUNTIME_LOCATION
            for path in QQ_PASSWORD_PATHS:
                assert (await client.post(path, data={"csrf_token": csrf})).status_code == HTTP_NOT_FOUND, path
            assert unreachable_llbot.requests == []
            # 原 owner 已降为管理员，仍用着自己的 0 号槽位
            await login_as(client, owner_user)
            assert QQ_WIZARD_MARKER in (await client.get(QQ_PAGE_PATH)).text
            assert (await client.get(QQ_STATUS_PATH)).status_code == HTTP_OK
        async with session_factory() as session:
            slot = await qq_slot_dao.get_slot(session, LEGACY_SLOT_ID)
        assert slot is not None and slot.user_id == owner_user.id
    finally:
        await restarted.close()


async def test_deleted_initial_owner_leaves_defaults_unbound(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, owner_user: TestUser, make_user: MakeUser
) -> None:
    settings = make_settings(tmp_path, database_url=database_url, mail_to=_operator_mail())
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=owner_user.id)
    newcomer = await make_user(role=Role.USER, status=UserStatus.ACTIVE)
    try:
        await _transfer(context, owner_user, newcomer.id)
        async with session_factory() as session:
            assert await user_dao.delete_user(session, owner_user.id)
            await session.commit()
        assert await _bootstrap(session_factory, settings) is None
        assert await context.user_settings.current_recipient(newcomer.id) is None
    finally:
        await context.close()
