"""``ReleaseService``：发现与拒绝版本、按状态图推进、管理员操作、灰度设置；以及取发布页的 ``ReleaseSource``。"""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pyotp
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.setting_consts import SETTING_TRUE, SystemSettingKey
from note_cue.dao import app_setting_dao
from note_cue.model.account_orm import AuditLog
from note_cue.service.errors import InvalidInputError
from note_cue.service.user_admin_service import (
    AdminForbiddenError,
    AdminStateConflictError,
    AdminTargetNotFoundError,
    Reauth,
    ReauthFailedError,
)
from note_cue_hub import scheduler as hub_scheduler
from note_cue_hub.app_context import HubContext
from note_cue_hub.config import DEFAULT_RELEASE_BASE_URL
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.node_consts import UpdateResult
from note_cue_hub.consts.release_consts import (
    OFFER_TIMEOUT_MINUTES,
    PauseReason,
    RejectReason,
    ReleaseState,
    SyncOutcome,
)
from note_cue_hub.consts.setting_consts import (
    DEFAULT_CANARY_HOURS,
    MAX_CANARY_HOURS,
    MIN_CANARY_HOURS,
    HubSettingKey,
)
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service import release_service
from note_cue_hub.service.release_service import ReleaseService, RolloutReauthRequiredError, RolloutSettings
from note_cue_hub.service.release_source import ReleaseSource, SignersUnavailableError
from note_cue_release.consts import MAX_MANIFEST_BYTES, MAX_SIGNATURE_BYTES
from note_cue_release.errors import FetchError, ManifestError, ReleaseError, SignatureError, SignatureToolError
from note_cue_release.manifest import ReleaseManifest, parse_manifest
from note_cue_release.signature import sign_payload
from tests.fakes import TestUser
from tests.hub.conftest import MakeHubUser, MakeNode, make_hub_settings
from tests.hub.release_fakes import HOUR, MINUTE, NOW, make_release, node_values, offered, reported
from tests.release.conftest import SigningKey, encode, make_document

BASE_URL = "https://releases.example.test/note-cue/releases"
MISSING_SEQUENCE = 999
S = ReleaseState


class Page:
    """发布页替身：记下请求过的地址，返回预设内容。"""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.requests: list[tuple[str, int]] = []

    def fetch(self, url: str, *, max_bytes: int) -> bytes:
        self.requests.append((url, max_bytes))
        name = url.rpartition("/")[2]
        if name not in self.files:
            raise FetchError("HTTP 404")
        return self.files[name]


@pytest.fixture
def key(tmp_path: Path) -> SigningKey:
    return SigningKey(tmp_path, "release")


@pytest.fixture
def signers(tmp_path: Path, key: SigningKey) -> Path:
    path = tmp_path / "allowed_signers"
    path.write_text(f"# 说明\n{key.allowed_line()}", encoding="utf-8")
    return path


def signed(raw: bytes, key: SigningKey) -> Page:
    return Page({"manifest.json": raw, "manifest.json.sig": sign_payload(raw, key.path)})


def manifest(sequence: int = 12, **values: Any) -> ReleaseManifest:
    defaults = {"sequence": sequence, "version": f"v1.{sequence}.0", "min_sequence": 0, "security_sequence": 0}
    return parse_manifest(encode({**make_document(), **defaults, **values}))


@pytest.fixture
def feed(hub_context: HubContext) -> Callable[[ReleaseManifest | Exception], Awaitable[Any]]:
    """让下一次同步取到给定的清单或抛出给定的异常，返回同步结果。"""
    current: list[ReleaseManifest | Exception] = []

    def load(_base_url: str) -> ReleaseManifest:
        if isinstance(current[-1], Exception):
            raise current[-1]
        return current[-1]

    context = hub_context
    context.releases = ReleaseService(
        context.session_factory,
        context.audit,
        context.password_hasher,
        context.totp,
        context.release_addresses,
        load,
    )

    async def sync(item: ReleaseManifest | Exception) -> Any:
        current.append(item)
        return await context.releases.sync()

    return sync


async def save(context: HubContext, *rows: object) -> None:
    async with context.session_factory() as session:
        session.add_all(rows)
        await session.commit()


async def states(context: HubContext) -> dict[int, str]:
    async with context.session_factory() as session:
        return {row.sequence: row.state for row in await session.scalars(select(Release))}


async def get(context: HubContext, sequence: int) -> Release:
    async with context.session_factory() as session:
        row = await session.get(Release, sequence)
    assert row is not None
    return row


async def audits(context: HubContext, action: HubAuditAction) -> list[AuditLog]:
    async with context.session_factory() as session:
        statement = select(AuditLog).where(AuditLog.action == action.value).order_by(AuditLog.id)
        return list(await session.scalars(statement))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """可调的当前时间：改 ``clock[0]``。"""
    current = [NOW]
    monkeypatch.setattr(release_service, "now_millis", lambda: current[0])
    return current


@pytest.fixture
async def owner(hub_context: HubContext, make_hub_user: MakeHubUser) -> TestUser:
    """初始 owner，已记录在系统设置里。"""
    user = await make_hub_user(role=Role.OWNER)
    async with hub_context.session_factory() as session:
        await app_setting_dao.upsert_value(session, SystemSettingKey.INITIAL_OWNER_ID, str(user.id), NOW)
        await session.commit()
    return user


def reauth(user: TestUser) -> Reauth:
    return Reauth(user.password, pyotp.TOTP(user.totp_seed).now() if user.totp_seed else "")


async def enable_rollout(context: HubContext, hours: int = DEFAULT_CANARY_HOURS) -> None:
    async with context.session_factory() as session:
        await app_setting_dao.upsert_value(session, HubSettingKey.IS_ROLLOUT_ENABLED, SETTING_TRUE, NOW)
        await app_setting_dao.upsert_value(session, HubSettingKey.CANARY_HOURS, str(hours), NOW)
        await session.commit()


# ---------- 取发布页 ----------


def test_source_verifies_then_parses(key: SigningKey, signers: Path) -> None:
    page = signed(encode(make_document()), key)
    result = ReleaseSource(signers_path=signers, fetch=page.fetch).load_latest(BASE_URL)
    assert result.sequence == make_document()["sequence"]
    assert page.requests == [
        (f"{BASE_URL}/latest/download/manifest.json", MAX_MANIFEST_BYTES),
        (f"{BASE_URL}/latest/download/manifest.json.sig", MAX_SIGNATURE_BYTES),
    ]


def test_source_rejects_changed_or_foreign_manifest(key: SigningKey, signers: Path, tmp_path: Path) -> None:
    raw = encode(make_document())
    changed = signed(raw, key)
    changed.files["manifest.json"] = raw + b" "
    foreign = signed(raw, SigningKey(tmp_path, "foreign"))
    for page in (changed, foreign):
        with pytest.raises(SignatureError):
            ReleaseSource(signers_path=signers, fetch=page.fetch).load_latest(BASE_URL)


def test_source_rejects_signed_garbage(key: SigningKey, signers: Path) -> None:
    with pytest.raises(ManifestError):
        ReleaseSource(signers_path=signers, fetch=signed(b"{}", key).fetch).load_latest(BASE_URL)


@pytest.mark.parametrize("content", [None, "", "# 占位说明\n\n"])
def test_source_without_public_key_does_not_fetch(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "placeholder"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    page = Page({})
    with pytest.raises(SignersUnavailableError):
        ReleaseSource(signers_path=path, fetch=page.fetch).load_latest(BASE_URL)
    assert page.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/a/b/releases",
        "https://",
        "github.com/a/b",
        "https://user@github.com/a",
        "https://github.com/a?x=1",
        "https://github.com/a#x",
        "https://github.com:port/a",
        "https://github.com/" + "a" * 600,
    ],
)
def test_release_base_url_is_validated(url: str) -> None:
    with pytest.raises(ValidationError):
        make_hub_settings("sqlite+aiosqlite:///:memory:", release_base_url=url)


def test_release_base_url_default_and_normalized() -> None:
    assert make_hub_settings("sqlite+aiosqlite:///:memory:").release_base_url == DEFAULT_RELEASE_BASE_URL
    settings = make_hub_settings("sqlite+aiosqlite:///:memory:", release_base_url=f" {BASE_URL}/ ")
    assert settings.release_base_url == BASE_URL


# ---------- 发现与拒绝 ----------


async def test_sync_discovers_once(hub_context: HubContext, feed: Any) -> None:
    item = manifest(12, min_sequence=5, security_sequence=11)
    assert (await feed(item)).outcome == SyncOutcome.DISCOVERED
    assert (await feed(item)).outcome == SyncOutcome.UNCHANGED
    row = await get(hub_context, 12)
    assert (row.version, row.state, row.min_sequence, row.security_sequence) == ("v1.12.0", S.AVAILABLE, 5, 11)
    assert row.install_sha256 == item.files["install.sh"].sha256
    assert row.created_at == int(item.created_at.timestamp() * 1000)
    logs = await audits(hub_context, HubAuditAction.RELEASE_DISCOVER)
    assert [log.detail for log in logs] == [{"version": "v1.12.0", "sequence": 12, "state": "available"}]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SignatureError("x"), RejectReason.SIGNATURE_INVALID),
        (SignatureToolError("x"), RejectReason.SIGNATURE_TOOL),
        (ManifestError("x"), RejectReason.MANIFEST_INVALID),
        (ReleaseError("x"), RejectReason.OTHER),
    ],
)
async def test_every_release_error_is_rejected_and_audited(
    hub_context: HubContext, feed: Any, error: ReleaseError, reason: RejectReason
) -> None:
    status = await feed(error)
    assert (status.outcome, status.reason) == (SyncOutcome.REJECTED, reason)
    assert await states(hub_context) == {}
    # 每半小时同步一次，同一个原因不重复写
    await feed(error)
    await feed(FetchError("x"))
    await feed(error)
    assert [log.detail for log in await audits(hub_context, HubAuditAction.RELEASE_REJECT)] == [
        {"reason": reason.value}
    ]
    # 恢复正常之后再出现，重新写
    await feed(manifest())
    await feed(error)
    assert len(await audits(hub_context, HubAuditAction.RELEASE_REJECT)) == 2


@pytest.mark.parametrize(
    "conflicting",
    [
        manifest(12, notes="换了内容"),
        manifest(12, version="v9.0.0"),
        manifest(13, version="v1.12.0"),
        manifest(12, min_sequence=3),
    ],
    ids=["notes", "version", "sequence", "min-sequence"],
)
async def test_reused_sequence_or_version_is_rejected(
    hub_context: HubContext, feed: Any, conflicting: ReleaseManifest
) -> None:
    await feed(manifest(12))
    assert (await feed(conflicting)).reason == RejectReason.CONFLICT
    assert await states(hub_context) == {12: S.AVAILABLE}


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(FetchError("x"), SyncOutcome.UNREACHABLE), (SignersUnavailableError("x"), SyncOutcome.NOT_CONFIGURED)],
)
async def test_nothing_fetched_is_not_a_rejection(
    hub_context: HubContext, feed: Any, error: Exception, outcome: SyncOutcome
) -> None:
    assert (await feed(error)).outcome == outcome
    assert await audits(hub_context, HubAuditAction.RELEASE_REJECT) == []


@pytest.mark.parametrize("state", list(S))
async def test_older_release_found_late(hub_context: HubContext, feed: Any, state: ReleaseState) -> None:
    await save(hub_context, make_release(20, state))
    await feed(manifest(12))
    is_taken_over = state in {S.CANARY, S.ROLLING, S.COMPLETED}
    assert (await states(hub_context))[12] == (S.SUPERSEDED if is_taken_over else S.AVAILABLE)


# ---------- 调度器推进 ----------


async def test_disabled_rollout_leaves_new_release_alone(hub_context: HubContext) -> None:
    await save(hub_context, make_release(2, S.AVAILABLE))
    await hub_context.releases.advance()
    assert await states(hub_context) == {2: S.AVAILABLE}


async def test_newest_release_enters_canary_and_supersedes_unfinished(hub_context: HubContext) -> None:
    await enable_rollout(hub_context)
    older = {n: state for n, state in enumerate(S, start=1)}
    await save(hub_context, *(make_release(n, state) for n, state in older.items()), make_release(20, S.AVAILABLE))
    await hub_context.releases.advance()
    unfinished = {S.AVAILABLE, S.CANARY, S.ROLLING, S.PAUSED}
    expected = {n: (S.SUPERSEDED if state in unfinished else state) for n, state in older.items()}
    assert await states(hub_context) == {**expected, 20: S.CANARY}
    assert (await get(hub_context, 20)).canary_started_at is not None
    detail = (await audits(hub_context, HubAuditAction.RELEASE_CANARY))[0].detail
    assert detail["superseded"] == [n for n, state in older.items() if state in unfinished]


async def test_withdrawn_newest_does_not_start_an_older_one(hub_context: HubContext) -> None:
    await enable_rollout(hub_context)
    await save(hub_context, make_release(2, S.AVAILABLE), make_release(3, S.WITHDRAWN))
    await hub_context.releases.advance()
    assert await states(hub_context) == {2: S.AVAILABLE, 3: S.WITHDRAWN}


async def test_whole_path_to_completed(
    hub_context: HubContext, make_node: MakeNode, owner: TestUser, clock: list[int]
) -> None:
    await enable_rollout(hub_context, hours=1)
    await save(hub_context, make_release(2, S.AVAILABLE))
    await hub_context.releases.advance()
    await hub_context.releases.advance()
    assert await states(hub_context) == {2: S.CANARY}

    done = {**node_values(2), **reported(2, UpdateResult.SUCCEEDED, NOW)}
    await make_node(owner, **{**done, "last_seen_at": NOW + HOUR})
    await hub_context.releases.advance()
    assert await states(hub_context) == {2: S.CANARY}
    clock[0] = NOW + HOUR
    await hub_context.releases.advance()
    row = await get(hub_context, 2)
    assert (row.state, row.rollout_started_at) == (S.ROLLING, NOW + HOUR)
    await hub_context.releases.advance()
    assert await states(hub_context) == {2: S.COMPLETED}
    moves = [log.detail["to"] for log in await audits(hub_context, HubAuditAction.RELEASE_ROLLOUT)]
    assert moves == ["rolling", "completed"]
    assert all(log.actor_id is None for log in await audits(hub_context, HubAuditAction.RELEASE_ROLLOUT))


async def test_canary_failure_pauses(
    hub_context: HubContext, make_node: MakeNode, owner: TestUser, clock: list[int]
) -> None:
    await save(hub_context, make_release(2, S.CANARY, canary_started_at=NOW))
    await make_node(owner, **node_values(1))
    await hub_context.releases.advance()
    assert await states(hub_context) == {2: S.CANARY}
    await make_node(owner, **{**node_values(1), **reported(2, UpdateResult.ROLLED_BACK, NOW)})
    await hub_context.releases.advance()
    row = await get(hub_context, 2)
    assert (row.state, row.pause_reason) == (S.PAUSED, PauseReason.CANARY_FAILED)
    detail = (await audits(hub_context, HubAuditAction.RELEASE_PAUSE))[0].detail
    assert (detail["from"], detail["reason"]) == ("canary", "canary_failed")


async def test_only_user_failing_pauses_instead_of_completing(
    hub_context: HubContext, make_node: MakeNode, owner: TestUser, clock: list[int]
) -> None:
    await save(hub_context, make_release(2, S.ROLLING, rollout_started_at=NOW))
    await make_node(owner, **{**node_values(1), **reported(2, UpdateResult.ROLLED_BACK, NOW)})
    await hub_context.releases.advance()
    row = await get(hub_context, 2)
    assert (row.state, row.pause_reason) == (S.PAUSED, PauseReason.ROLLOUT_FAILED)


async def test_rollout_failure_pauses_then_resume_forgets_it(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser, owner: TestUser, clock: list[int]
) -> None:
    await save(hub_context, make_release(2, S.ROLLING, rollout_started_at=NOW))
    failure = {**node_values(1, auto=False), **reported(2, UpdateResult.FAILED, NOW)}
    for _ in range(3):
        await make_node(await make_hub_user(), **failure)
    await make_node(owner, **node_values(1))
    await hub_context.releases.advance()
    assert (await get(hub_context, 2)).pause_reason == PauseReason.ROLLOUT_FAILED
    clock[0] = NOW + 1
    await hub_context.releases.resume(owner, 2, reauth(owner))
    await hub_context.releases.advance()
    row = await get(hub_context, 2)
    assert (row.state, row.pause_reason, row.rollout_started_at) == (S.ROLLING, "", NOW + 1)


async def offer(context: HubContext, node: Node, now: int) -> Release | None:
    """一次上报里的推荐；令牌已撤下的服务器不会走到这里。"""
    async with context.session_factory() as session:
        row = await session.get(Node, node.id)
        assert row is not None
        release = await context.releases.recommend_for(session, row, now)
        await session.commit()
    return release


@pytest.mark.parametrize("operation", ["revoke", "delete"])
async def test_removing_a_node_does_not_hand_the_owner_a_new_slot(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser, operation: str
) -> None:
    now = now_millis()
    await save(hub_context, make_release(2, S.ROLLING, rollout_started_at=now))
    user, other = await make_hub_user(), await make_hub_user()
    first, second = [await make_node(user, **node_values(1)) for _ in range(2)]
    assert await offer(hub_context, first, now) is not None
    assert await offer(hub_context, second, now) is None
    await getattr(hub_context.nodes, operation)(user, first.public_id, Reauth(user.password, ""))
    rebuilt = await make_node(user, **node_values(1))
    for node in (second, rebuilt):
        assert await offer(hub_context, node, now) is None
    assert await offer(hub_context, await make_node(other, **node_values(1)), now) is not None
    later = now + OFFER_TIMEOUT_MINUTES * MINUTE
    assert await offer(hub_context, rebuilt, later) is not None


async def test_deleting_a_finished_node_does_not_hold_its_owner(
    hub_context: HubContext, make_node: MakeNode, make_hub_user: MakeHubUser
) -> None:
    now = now_millis()
    await save(hub_context, make_release(2, S.ROLLING, rollout_started_at=now))
    user = await make_hub_user()
    done = await make_node(user, **node_values(2, **offered(2, now)))
    waiting = await make_node(user, **node_values(1))
    await hub_context.nodes.delete(user, done.public_id, Reauth(user.password, ""))
    assert await offer(hub_context, waiting, now) is not None


# ---------- 管理员操作 ----------

ALLOWED_FROM = {
    "pause": {S.CANARY, S.ROLLING},
    "approve": {S.AVAILABLE, S.CANARY},
    "resume": {S.PAUSED},
    "withdraw": {S.AVAILABLE, S.CANARY, S.ROLLING, S.PAUSED, S.COMPLETED},
}
RESULT_STATES = {"pause": S.PAUSED, "approve": S.ROLLING, "resume": S.ROLLING, "withdraw": S.WITHDRAWN}


async def operate(context: HubContext, name: str, actor: TestUser, sequence: int) -> None:
    method = getattr(context.releases, name)
    if name == "pause":
        await method(actor, sequence)
    else:
        await method(actor, sequence, reauth(actor))


@pytest.mark.parametrize("state", list(S))
@pytest.mark.parametrize("name", list(ALLOWED_FROM))
async def test_operations_follow_the_state_diagram(
    hub_context: HubContext, owner: TestUser, name: str, state: ReleaseState
) -> None:
    await save(hub_context, make_release(1, S.AVAILABLE), make_release(2, state))
    action = HubAuditAction(f"release.{name}")
    if state not in ALLOWED_FROM[name]:
        with pytest.raises(AdminStateConflictError):
            await operate(hub_context, name, owner, 2)
        assert await states(hub_context) == {1: S.AVAILABLE, 2: state}
        assert await audits(hub_context, action) == []
        return
    await operate(hub_context, name, owner, 2)
    target = RESULT_STATES[name]
    assert await states(hub_context) == {1: S.SUPERSEDED if target == S.ROLLING else S.AVAILABLE, 2: target}
    log = (await audits(hub_context, action))[0]
    assert (log.actor_id, log.detail["from"], log.detail["to"]) == (owner.id, state.value, target.value)
    row = await get(hub_context, 2)
    assert row.pause_reason == (PauseReason.MANUAL if name == "pause" else "")
    assert (row.rollout_started_at is not None) == (target == S.ROLLING)


@pytest.mark.parametrize("name", list(ALLOWED_FROM))
async def test_operation_on_missing_release(hub_context: HubContext, owner: TestUser, name: str) -> None:
    with pytest.raises(AdminTargetNotFoundError):
        await operate(hub_context, name, owner, MISSING_SEQUENCE)


@pytest.mark.parametrize("name", ["approve", "resume", "withdraw"])
async def test_operations_need_reauth_and_owner(
    hub_context: HubContext, owner: TestUser, make_hub_user: MakeHubUser, name: str
) -> None:
    """服务层自己也校验，不依赖路由。"""
    admin = await make_hub_user(role=Role.ADMIN)
    await save(hub_context, make_release(2, S.PAUSED if name == "resume" else S.AVAILABLE))
    before = await states(hub_context)
    with pytest.raises(AdminForbiddenError):
        await operate(hub_context, name, admin, 2)
    with pytest.raises(ReauthFailedError):
        await getattr(hub_context.releases, name)(owner, 2, Reauth("", ""))
    assert await states(hub_context) == before


async def test_admin_may_pause_but_staff_may_not(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    await save(hub_context, make_release(2, S.ROLLING))
    with pytest.raises(AdminForbiddenError):
        await hub_context.releases.pause(await make_hub_user(role=Role.STAFF), 2)
    await hub_context.releases.pause(await make_hub_user(role=Role.ADMIN), 2)
    assert await states(hub_context) == {2: S.PAUSED}


async def test_concurrent_pause_happens_once(hub_context: HubContext, owner: TestUser) -> None:
    await save(hub_context, make_release(2, S.ROLLING))
    results = await asyncio.gather(*(hub_context.releases.pause(owner, 2) for _ in range(4)), return_exceptions=True)
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, AdminStateConflictError) for result in results) == 3
    assert len(await audits(hub_context, HubAuditAction.RELEASE_PAUSE)) == 1


# ---------- 灰度设置 ----------


async def test_settings_are_saved_audited_and_owner_only(
    hub_context: HubContext, owner: TestUser, make_hub_user: MakeHubUser
) -> None:
    service = hub_context.releases
    admin = await make_hub_user(role=Role.ADMIN)
    assert await service.settings_for(owner) == RolloutSettings(False, DEFAULT_CANARY_HOURS)
    assert await service.settings_for(admin) is None
    with pytest.raises(AdminForbiddenError):
        await service.update_settings(admin, RolloutSettings(True, 1))
    for faster in (RolloutSettings(True, 48), RolloutSettings(False, DEFAULT_CANARY_HOURS - 1)):
        with pytest.raises(RolloutReauthRequiredError):
            await service.update_settings(owner, faster)
    with pytest.raises(ReauthFailedError):
        # 给了口令就一定验证，不管这次改动需不需要
        await service.update_settings(owner, RolloutSettings(False, 48), reauth=Reauth("", ""))
    await service.update_settings(owner, RolloutSettings(True, 48), reauth=reauth(owner))
    assert await service.settings_for(owner) == RolloutSettings(True, 48)
    logs = await audits(hub_context, HubAuditAction.ROLLOUT_POLICY_CHANGE)
    assert [log.detail for log in logs] == [{"is_rollout_enabled": True, "canary_hours": 48}]


@pytest.mark.parametrize("hours", [MIN_CANARY_HOURS - 1, MAX_CANARY_HOURS + 1])
async def test_canary_hours_out_of_range(hub_context: HubContext, owner: TestUser, hours: int) -> None:
    with pytest.raises(InvalidInputError):
        await hub_context.releases.update_settings(owner, RolloutSettings(True, hours))
    assert await hub_context.releases.settings_for(owner) == RolloutSettings(False, DEFAULT_CANARY_HOURS)


@pytest.mark.parametrize("stored", ["", "abc", "0", "9999", "-1"])
async def test_broken_stored_hours_fall_back(hub_context: HubContext, owner: TestUser, stored: str) -> None:
    async with hub_context.session_factory() as session:
        await app_setting_dao.upsert_value(session, HubSettingKey.CANARY_HOURS, stored, NOW)
        await session.commit()
    settings = await hub_context.releases.settings_for(owner)
    assert settings is not None and settings.canary_hours == DEFAULT_CANARY_HOURS


# ---------- 调度器 ----------


async def test_scheduler_syncs_at_startup(hub_context: HubContext, feed: Any) -> None:
    await feed(FetchError("x"))
    scheduler = hub_scheduler.build_scheduler(hub_context)
    assert {job.id for job in scheduler.get_jobs()} == {
        hub_scheduler.SYNC_RELEASES_JOB,
        hub_scheduler.ADVANCE_ROLLOUT_JOB,
    }
    done = asyncio.Event()

    async def sync() -> None:
        done.set()

    scheduler.modify_job(hub_scheduler.SYNC_RELEASES_JOB, func=sync)
    scheduler.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=5)
    finally:
        scheduler.shutdown(wait=False)
