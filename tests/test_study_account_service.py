"""平台账号：绑定、重新登录核对、扫码、解绑、状态展示与加密。"""

import asyncio
import gc
import logging

import pytest

from note_cue.app_context import build_context
from note_cue.consts.item_consts import ItemStatus
from note_cue.consts.study_consts import QrLoginState, StudyAccountState
from note_cue.dao import study_dao
from note_cue.manager.study.types import (
    CredentialRejectedError,
    PageChangedError,
    PlatformUnreachableError,
    QrPoll,
    SessionExpiredError,
    StudyCredential,
)
from note_cue.model.orm import Feedback
from note_cue.service import study_account_service
from note_cue.service.study_account_service import (
    StudyAccountMismatchError,
    StudyBindingCancelledError,
    StudyQr,
    mask_account,
)
from tests.fakes import ScriptedCompleter, make_settings
from tests.study_support import (
    CHAOXING,
    FAKE_PNG,
    STEP_SECONDS,
    UNIPUS,
    WAIT_SECONDS,
    FakeStudyPlatform,
    StudyEnv,
    make_credential,
    make_session,
    make_study_env,
    remote_task,
)


@pytest.fixture
async def env(session_factory, owner_user, monkeypatch):
    monkeypatch.setattr(study_account_service, "QR_POLL_SECONDS", STEP_SECONDS)
    study = make_study_env(session_factory, owner_user.id)
    yield study
    await study.close()


async def _wait_qr(env: StudyEnv, *states: QrLoginState) -> StudyQr:
    async with asyncio.timeout(WAIT_SECONDS):
        while (qr := env.accounts.get_qr(env.user_id)) is None or qr.state not in states:
            await asyncio.sleep(STEP_SECONDS)
    await env.settle()
    return qr


# ---------- 账号密码 ----------


async def test_bind_saves_encrypted_and_syncs(env: StudyEnv, caplog) -> None:
    view = await env.accounts.get_account_view(env.user_id, CHAOXING)
    assert view.state == StudyAccountState.UNBOUND and not view.is_bound
    env.platform.fetch_gate = asyncio.Event()
    credential = make_credential("13812345678")
    with caplog.at_level(logging.DEBUG):
        await env.accounts.bind_password(
            env.user_id, CHAOXING, StudyCredential(f" {credential.account} ", credential.password)
        )
        view = await env.accounts.get_account_view(env.user_id, CHAOXING)
        assert (view.state, view.is_running) == (StudyAccountState.SYNCING, True)
        env.platform.fetch_gate.set()
        await env.settle()
    view = await env.accounts.get_account_view(env.user_id, CHAOXING)
    assert (view.state, view.masked_account, view.has_password) == (StudyAccountState.OK, "138****5678", True)
    assert view.last_success_at and view.next_sync_at and not view.is_running
    account = await env.account()
    stored = f"{account.account_cipher}{account.password_cipher}{account.session_cipher}"
    secrets_text = (credential.account, credential.password, env.platform.fetches[0].cookies[0].value)
    assert not any(text in stored or text in caplog.text for text in secrets_text)
    assert env.platform.logins == [credential] and env.platform.is_all_closed


async def test_failed_login_changes_nothing(env: StudyEnv) -> None:
    env.platform.login_errors = [CredentialRejectedError("x")]
    credential = make_credential()
    with pytest.raises(CredentialRejectedError):
        await env.accounts.bind_password(env.user_id, CHAOXING, credential)
    assert await env.account() is None
    await env.accounts.bind_password(env.user_id, CHAOXING, credential)
    await env.settle()
    before = await env.account()
    env.platform.login_errors = [PlatformUnreachableError("x")]
    with pytest.raises(PlatformUnreachableError):
        await env.accounts.bind_password(env.user_id, CHAOXING, StudyCredential(credential.account, "changed"))
    after = await env.account()
    assert (after.bound_at, after.password_cipher) == (before.bound_at, before.password_cipher)
    assert env.platform.is_all_closed


async def test_rebind_recovers_blocked_account(env: StudyEnv) -> None:
    credential = await env.bind()
    env.platform.fetch_errors = [SessionExpiredError("x"), SessionExpiredError("x")]
    await env.resync()
    blocked = await env.account()
    assert blocked.state == StudyAccountState.SESSION_EXPIRED
    env.platform.fetch_gate = asyncio.Event()
    await env.accounts.bind_password(env.user_id, CHAOXING, credential)
    rebound = await env.account()
    # 同步成功过的账号不回到「首次同步中」
    assert rebound.state == StudyAccountState.OK and rebound.bound_at > blocked.bound_at
    assert rebound.first_synced_at == blocked.first_synced_at and rebound.failure_count == 0
    env.platform.fetch_gate.set()
    await env.settle()


async def test_other_account_name_is_rejected_before_login(env: StudyEnv) -> None:
    await env.bind()
    before = await env.account()
    with pytest.raises(StudyAccountMismatchError):
        await env.accounts.bind_password(env.user_id, CHAOXING, make_credential())
    assert len(env.platform.logins) == 1 and (await env.account()).account_cipher == before.account_cipher
    # 两个平台各管各的
    await env.bind(UNIPUS)


async def test_other_user_key_is_rejected(env: StudyEnv) -> None:
    env.platform.user_key = "one"
    credential = await env.bind()
    before = await env.account()
    env.platform.user_key = "two"
    with pytest.raises(StudyAccountMismatchError):
        await env.accounts.bind_password(env.user_id, CHAOXING, credential)
    assert (await env.account()).bound_at == before.bound_at
    assert await env.accounts.unbind(env.user_id, CHAOXING)
    await env.accounts.bind_password(env.user_id, CHAOXING, credential)


async def test_concurrent_first_bindings_leave_one_account(env: StudyEnv) -> None:
    credential = make_credential()
    env.platform.login_gate = asyncio.Event()
    binds = [asyncio.create_task(env.accounts.bind_password(env.user_id, CHAOXING, credential)) for _ in range(3)]
    async with asyncio.timeout(WAIT_SECONDS):
        while len(env.platform.logins) < len(binds):
            await asyncio.sleep(STEP_SECONDS)
        env.platform.login_gate.set()
        await asyncio.gather(*binds)
    await env.settle()
    async with env.session_factory() as session:
        assert len(await study_dao.list_accounts(session, env.user_id)) == 1


async def test_unreadable_secrets_ask_for_login(env: StudyEnv) -> None:
    """换过会话密钥后密文解不开：当作登录失效，可以重新绑定。"""
    await env.bind()
    broken = {"account_cipher": "x", "password_cipher": "x", "session_cipher": "x"}
    await env.change(await env.account(), **broken)
    await env.resync()
    view = await env.accounts.get_account_view(env.user_id, CHAOXING)
    assert (view.state, view.masked_account) == (StudyAccountState.SESSION_EXPIRED, "****")
    await env.bind()
    assert (await env.account()).state == StudyAccountState.OK


@pytest.mark.parametrize(
    ("account", "masked"), [("15812349119", "158****9119"), ("abcd", "a****"), ("12345678", "1****"), ("", "****")]
)
def test_mask_account(account: str, masked: str) -> None:
    assert mask_account(account) == masked


# ---------- 扫码 ----------


async def test_qr_binding(env: StudyEnv) -> None:
    session = make_session("me")
    env.platform.tasks = [remote_task()]
    assert env.accounts.get_qr(env.user_id) is None
    await env.accounts.start_qr(env.user_id)
    qr = env.accounts.get_qr(env.user_id)
    assert (qr.image, qr.media_type, qr.state) == (FAKE_PNG, "image/png", QrLoginState.WAITING)
    assert env.accounts.get_qr(env.user_id + 1) is None and "fake" not in repr(qr)
    env.platform.qr_polls = [
        QrPoll(QrLoginState.SCANNED),
        PlatformUnreachableError("x"),
        QrPoll(QrLoginState.CONFIRMED, session),
    ]
    await _wait_qr(env, QrLoginState.CONFIRMED)
    view = await env.accounts.get_account_view(env.user_id, CHAOXING)
    assert (view.state, view.masked_account, view.has_password) == (StudyAccountState.OK, "", False)
    assert env.platform.fetches == [session] and env.platform.is_all_closed
    # 没有密码，会话失效就等用户处理
    env.platform.fetch_errors = [SessionExpiredError("x")]
    await env.resync()
    assert (await env.account()).state == StudyAccountState.SESSION_EXPIRED and env.platform.logins == []


async def test_qr_binding_clears_saved_password(env: StudyEnv) -> None:
    await env.bind()
    env.platform.qr_polls = [QrPoll(QrLoginState.CONFIRMED, make_session())]
    await env.accounts.start_qr(env.user_id)
    await _wait_qr(env, QrLoginState.CONFIRMED)
    account = await env.account()
    assert (account.account_cipher, account.password_cipher) == ("", "")


async def test_qr_of_another_account_is_reported(env: StudyEnv) -> None:
    env.platform.user_key = "one"
    await env.bind()
    before = await env.account()
    env.platform.qr_polls = [QrPoll(QrLoginState.CONFIRMED, make_session("two"))]
    await env.accounts.start_qr(env.user_id)
    qr = await _wait_qr(env, QrLoginState.CANCELLED)
    assert qr.is_account_mismatch and (await env.account()).password_cipher == before.password_cipher


@pytest.mark.parametrize(
    ("poll", "state"),
    [
        (QrPoll(QrLoginState.EXPIRED), QrLoginState.EXPIRED),
        (QrPoll(QrLoginState.CANCELLED), QrLoginState.CANCELLED),
        (PageChangedError("x"), QrLoginState.EXPIRED),
    ],
)
async def test_qr_ends_and_is_forgotten(env: StudyEnv, monkeypatch, poll, state) -> None:
    monkeypatch.setattr(study_account_service, "QR_RESULT_KEEP_SECONDS", STEP_SECONDS * 10)
    env.platform.qr_polls = [poll]
    await env.accounts.start_qr(env.user_id)
    await _wait_qr(env, state)
    assert env.platform.is_all_closed and await env.account() is None
    async with asyncio.timeout(WAIT_SECONDS):
        while env.accounts.get_qr(env.user_id) is not None:
            await asyncio.sleep(STEP_SECONDS)


async def test_qr_expires_by_itself(env: StudyEnv, monkeypatch) -> None:
    monkeypatch.setattr(study_account_service, "QR_TICKET_TTL_SECONDS", STEP_SECONDS * 4)
    await env.accounts.start_qr(env.user_id)
    await _wait_qr(env, QrLoginState.EXPIRED)
    assert env.platform.is_all_closed


async def test_qr_start_failure_leaves_nothing(env: StudyEnv) -> None:
    env.platform.qr_error = PageChangedError("x")
    with pytest.raises(PageChangedError):
        await env.accounts.start_qr(env.user_id)
    assert env.accounts.get_qr(env.user_id) is None and env.platform.is_all_closed


async def test_new_qr_replaces_old_one(env: StudyEnv) -> None:
    await env.accounts.start_qr(env.user_id)
    await env.accounts.start_qr(env.user_id)
    assert [http.is_closed for http in env.platform.http_clients] == [True, False]
    # 同时点两次：最后只剩一张，没被取代的那次成功
    results = await asyncio.gather(*(env.accounts.start_qr(env.user_id) for _ in range(2)), return_exceptions=True)
    assert None in results and env.accounts.get_qr(env.user_id) is not None
    assert sum(not http.is_closed for http in env.platform.http_clients) == 1
    await env.accounts.aclose()
    assert env.platform.is_all_closed and env.accounts.get_qr(env.user_id) is None
    with pytest.raises(PlatformUnreachableError):
        await env.accounts.start_qr(env.user_id)


async def test_password_binding_cancels_pending_qr(env: StudyEnv) -> None:
    await env.accounts.start_qr(env.user_id)
    await env.bind()
    assert env.accounts.get_qr(env.user_id) is None and env.platform.is_all_closed


# ---------- 解绑 ----------


async def test_unbind_removes_account_and_dismisses_items(env: StudyEnv, session_factory) -> None:
    env.platform.tasks = [remote_task("active"), remote_task("confirmed"), remote_task("done"), remote_task("expired")]
    await env.bind()
    await env.bind(UNIPUS)
    items = {item.title.split()[-1]: item for item in await env.items() if item.origin == CHAOXING}
    for key, status in (
        ("confirmed", ItemStatus.CONFIRMED),
        ("done", ItemStatus.DONE),
        ("expired", ItemStatus.EXPIRED),
    ):
        await env.change(items[key], status=status)
    await env.accounts.start_qr(env.user_id)
    assert await env.accounts.unbind(env.user_id, CHAOXING)
    assert env.accounts.get_qr(env.user_id) is None and env.platform.is_all_closed
    assert await env.account() is None and await env.tasks() == {}
    statuses = {item.title.split()[-1]: item.status for item in await env.items() if item.origin == CHAOXING}
    assert statuses == {
        "active": ItemStatus.IGNORED,
        "confirmed": ItemStatus.IGNORED,
        "done": ItemStatus.DONE,
        "expired": ItemStatus.EXPIRED,
    }
    # 另一个平台不受影响，也不留下反馈
    assert len(await env.tasks(UNIPUS)) == 4
    assert all(item.status == ItemStatus.PENDING for item in await env.items() if item.origin == UNIPUS)
    async with session_factory() as session:
        assert await session.get(Feedback, 1) is None
    assert not await env.accounts.unbind(env.user_id, CHAOXING)


async def test_unbind_is_scoped_to_user(env: StudyEnv, make_user) -> None:
    other = (await make_user(username="other")).id
    await env.bind()
    assert not await env.accounts.unbind(other, CHAOXING)
    assert await env.account() is not None


# ---------- 装配 ----------


async def test_context_closes_study_tasks_before_clients_and_database(
    tmp_path, database_url, owner_user, caplog
) -> None:
    """应用退出时扫码轮询与同步都还在跑：先停它们，HTTP 客户端都关上，不留下没人取的异常。"""
    platform = FakeStudyPlatform(fetch_gate=asyncio.Event())
    context = build_context(
        make_settings(tmp_path, database_url=database_url),
        completer=ScriptedCompleter(["{}"]),
        notifiers=[],
        operator_id=owner_user.id,
        study_client_factory=platform,
    )
    assert context.closers[:2] == [context.study_accounts.aclose, context.study_sync.aclose]
    assert context.closers.index(context.http_clients.aclose) > 1
    try:
        await context.study_accounts.bind_password(owner_user.id, CHAOXING, make_credential())
        await context.study_accounts.start_qr(owner_user.id)
        async with asyncio.timeout(WAIT_SECONDS):
            while not platform.fetches:
                await asyncio.sleep(STEP_SECONDS)
        assert not platform.is_all_closed
    finally:
        await context.close()
    gc.collect()
    await asyncio.sleep(0)
    assert platform.is_all_closed and "never retrieved" not in caplog.text
    assert not any(task.get_name().startswith("study-") for task in asyncio.all_tasks())


async def test_unbind_during_relogin_wins(env: StudyEnv) -> None:
    """重新登录还没结束时在别处解绑：密码不能又被存回来。"""
    credential = await env.bind()
    env.platform.login_gate = asyncio.Event()
    login = asyncio.create_task(env.accounts.bind_password(env.user_id, CHAOXING, credential))
    async with asyncio.timeout(WAIT_SECONDS):
        while len(env.platform.logins) < 2:
            await asyncio.sleep(STEP_SECONDS)
    assert await env.accounts.unbind(env.user_id, CHAOXING)
    env.platform.login_gate.set()
    with pytest.raises(StudyBindingCancelledError):
        await login
    assert await env.account() is None
    # 之后重新绑定不受影响
    await env.bind()
    assert (await env.account()).state == StudyAccountState.OK


async def test_release_user_drops_qr_and_running_sync(env: StudyEnv, make_user) -> None:
    other = await make_user()
    await env.bind()
    await env.accounts.start_qr(env.user_id)
    await env.accounts.start_qr(other.id)
    env.platform.fetch_gate = asyncio.Event()
    assert env.sync.request_sync(env.user_id, CHAOXING)
    await env.accounts.release_user(env.user_id)
    assert env.accounts.get_qr(env.user_id) is None and not env.sync.is_running(env.user_id, CHAOXING)
    assert env.accounts.get_qr(other.id) is not None
