"""出口代理三层：保存与清除、失败时断网、重试、槽位状态、兼容性检查、设置页「网络」标签。"""

import asyncio
import json
import logging
import secrets
import stat
from pathlib import Path

import httpx
import pyotp
import pytest

from note_cue.api.app import create_app
from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.egress_consts import INVALID_PROXY_MASK
from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.consts.slot_consts import SidecarMode, SidecarState, SlotState
from note_cue.dao import qq_slot_dao, user_setting_dao
from note_cue.manager import egress_sidecar
from note_cue.manager.egress import EgressDeniedError, InvalidProxyError, UserHttpClients
from note_cue.manager.egress_sidecar import EGRESS_CONFIG_NAME, SidecarConfigError
from note_cue.model.orm import AppUser, QqSlot
from note_cue.service import slot_egress_service
from note_cue.service.slot_egress_service import (
    PROXY_DOWN_STATES,
    SIDECAR_STALE_HINT,
    SIDECAR_STATE_HINTS,
    SYNC_PENDING_HINT,
    SlotEgressSyncError,
    describe_sidecar,
)
from note_cue.service.user_admin_service import Reauth
from tests import fakes_sidecar
from tests.conftest import TEST_BASE_URL
from tests.fakes import login_as
from tests.fakes_llbot import PROXY_PLUGIN, bind_legacy_slot

STOP = "POST /api/manager/instances/default/stop"
START = "POST /api/manager/instances/default/start"
NETWORK_TAB = "/settings?tab=network"
WORD = secrets.token_hex(8)
PROXY = f"socks5h://u:{WORD}@9.9.9.9:1080"
OTHER_PROXY = "http://9.9.9.9:3128"
DIRECT_CONFIG = b"mode=direct\n"


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_sidecar, "EGRESS_STATUS_POLL_SECONDS", 0.01)
    monkeypatch.setattr(slot_egress_service, "EGRESS_APPLY_TIMEOUT_SECONDS", 0.5)


def _config(env, slot_id: int = 1) -> Path:
    return env.specs[slot_id - 1].egress_dir / EGRESS_CONFIG_NAME


async def _slot(context: AppContext, slot_id: int = 1) -> QqSlot:
    async with context.session_factory() as session:
        return await qq_slot_dao.get_slot(session, slot_id)


async def _set_slot(context: AppContext, slot_id: int = 1, **values: object) -> None:
    async with context.session_factory() as session:
        slot = await session.get(QqSlot, slot_id)
        for key, value in values.items():
            setattr(slot, key, value)
        await session.commit()


def _phase(env, slot_id: int = 1) -> LlbotInstancePhase:
    return env.llbot[slot_id].default.phase


def _break_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """只让 ``egress.conf`` 写不进去（文件系统层面的中断见 ``test_egress_sidecar``）。"""

    def fail(*_: object) -> None:
        raise SidecarConfigError("cannot write egress config")

    monkeypatch.setattr(slot_egress_service, "write_config", fail)


# ---------- 带边车的槽位 ----------


async def test_save_and_clear_with_sidecar(slot_env, make_slot_user, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    async with env.sidecars[1].run():
        await context.user_settings.update_proxy(user.id, PROXY)
        assert _config(env).read_bytes() == f"mode=proxy\nproxy={PROXY}\n".encode()
        assert stat.S_IMODE(_config(env).stat().st_mode) == 0o600
        assert not (await _slot(context)).is_proxy_sync_pending
        status = await context.slot_egress.sidecar_status(user.id)
        assert status.state == SidecarState.ACTIVE and WORD not in repr(status)

        await context.user_settings.clear_proxy(user.id)
        assert _config(env).read_bytes() == DIRECT_CONFIG
        assert (await context.slot_egress.sidecar_status(user.id)).is_ready(SidecarMode.DIRECT)
    # 带边车的槽位不写 builtin:proxy，也不重启实例
    assert env.llbot[1].requests == [] and env.llbot[0].requests == []
    assert WORD not in caplog.text
    # 旧口令不留在目录里的任何文件中
    assert all(WORD.encode() not in path.read_bytes() for path in _config(env).parent.iterdir())


async def test_layer_one_follows_the_proxy(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    seen: list[str | None] = []

    def transport(proxy: httpx.Proxy | None) -> httpx.AsyncBaseTransport:
        seen.append(None if proxy is None else str(proxy.url))
        return httpx.MockTransport(lambda _: httpx.Response(200))

    clients = UserHttpClients(context.user_settings.get_egress_profile, context.egress, transport_factory=transport)
    context.slot_egress._http_clients = clients
    try:
        await clients.for_user(user.id)
        async with env.sidecars[1].run():
            await context.user_settings.update_proxy(user.id, PROXY)
            assert clients._clients == {}
            await clients.for_user(user.id)
            await context.user_settings.clear_proxy(user.id)
            await clients.for_user(user.id)
        assert seen == [None, "socks5h://9.9.9.9:1080", None]
    finally:
        await clients.aclose()


@pytest.mark.parametrize("state", sorted(PROXY_DOWN_STATES))
async def test_unusable_proxy_stays_cut_off_without_falling_back(slot_env, make_slot_user, state) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    env.sidecars[1].proxy_state = state
    async with env.sidecars[1].run():
        await context.user_settings.update_proxy(user.id, PROXY)
        await context.slot_egress.retry_pending()
    assert env.sidecars[1].applied == [f"mode=proxy\nproxy={PROXY}\n".encode()]
    assert not (await _slot(context)).is_proxy_sync_pending
    assert _phase(env) == LlbotInstancePhase.RUNNING


async def test_unresponsive_sidecar_stops_instance_then_recovers(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    sidecar = env.sidecars[1]
    async with sidecar.run():
        await context.user_settings.clear_proxy(user.id)
        sidecar.is_responding = False
        await context.user_settings.update_proxy(user.id, PROXY)
        assert STOP in env.llbot[1].requests and _phase(env) == LlbotInstancePhase.STOPPED
        assert (await _slot(context)).is_proxy_sync_pending
        # 新配置留在文件里：边车恢复后按它走代理，不会按旧的直连
        assert b"mode=proxy" in _config(env).read_bytes()

        assert await context.slot_egress.retry_pending() == 0
        assert _phase(env) == LlbotInstancePhase.STOPPED and START not in env.llbot[1].requests

        sidecar.is_responding = True
        assert await context.slot_egress.retry_pending() == 1
        assert _phase(env) == LlbotInstancePhase.RUNNING
        assert not (await _slot(context)).is_proxy_sync_pending
        assert await context.slot_egress.retry_pending() == 0


async def test_failed_write_cuts_the_slot_off(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    async with env.sidecars[1].run():
        await context.user_settings.clear_proxy(user.id)
        with monkeypatch.context() as patch:
            _break_writes(patch)
            await context.user_settings.update_proxy(user.id, PROXY)
        # 旧的 mode=direct 不能留着：实例停掉，文件也删掉
        assert not _config(env).exists()
        assert _phase(env) == LlbotInstancePhase.STOPPED and (await _slot(context)).is_proxy_sync_pending
        assert await context.user_settings.get_proxy_masked(user.id) == "socks5h://9.9.9.9:1080"
        assert await context.slot_egress.retry_pending() == 1
    assert _phase(env) == LlbotInstancePhase.RUNNING and b"mode=proxy" in _config(env).read_bytes()
    assert WORD not in caplog.text


async def test_cutting_off_survives_an_unreachable_llbot(slot_env, make_slot_user, monkeypatch) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    _config(env).write_bytes(DIRECT_CONFIG)
    env.llbot[1].is_down = True
    _break_writes(monkeypatch)
    with pytest.raises(SlotEgressSyncError):
        await _save_quietly(context, user.id, PROXY)
    assert not _config(env).exists() and (await _slot(context)).is_proxy_sync_pending


async def _save_quietly(context: AppContext, user_id: int, raw: str) -> None:
    """存代理但不触发监听器，再直接调用它，便于断言它抛出的异常。"""
    context.user_settings._proxy_listeners.clear()
    await context.user_settings.update_proxy(user_id, raw)
    await context.slot_egress.on_proxy_changed(user_id)


async def test_rejected_config_counts_as_failure(slot_env, make_slot_user, monkeypatch, caplog) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    monkeypatch.setattr(fakes_sidecar, "PROXY_SCHEMES", frozenset())
    async with env.sidecars[1].run():
        await context.user_settings.update_proxy(user.id, PROXY)
    assert _phase(env) == LlbotInstancePhase.STOPPED and (await _slot(context)).is_proxy_sync_pending
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert any("sidecar rejected" in record.getMessage() for record in errors) and WORD not in caplog.text


async def test_failed_clear_keeps_the_old_proxy_running(slot_env, make_slot_user, monkeypatch) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    async with env.sidecars[1].run():
        await context.user_settings.update_proxy(user.id, PROXY)
        before = _config(env).read_bytes()
        with monkeypatch.context() as patch:
            _break_writes(patch)
            await context.user_settings.clear_proxy(user.id)
        assert _config(env).read_bytes() == before
        assert _phase(env) == LlbotInstancePhase.RUNNING and (await _slot(context)).is_proxy_sync_pending
        assert await context.slot_egress.retry_pending() == 1
    assert _config(env).read_bytes() == DIRECT_CONFIG


async def test_unreadable_proxy_is_never_treated_as_direct(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    async with context.session_factory() as session:
        await user_setting_dao.upsert_value(session, user.id, UserSettingKey.PROXY_URL, "broken", now_millis())
        await session.commit()
    with pytest.raises(InvalidProxyError):
        await context.user_settings.get_egress_profile(user.id)
    with pytest.raises(InvalidProxyError):
        await context.http_clients.for_user(user.id)
    assert await context.user_settings.get_proxy_masked(user.id) == INVALID_PROXY_MASK
    _config(env).write_bytes(DIRECT_CONFIG)
    async with env.sidecars[1].run():
        with pytest.raises(SidecarConfigError):
            await context.slot_egress.write_for_slot(1, user.id)
    assert not _config(env).exists() and _phase(env) == LlbotInstancePhase.STOPPED


async def test_only_owner_may_use_private_proxies(slot_env, make_slot_user) -> None:
    env = slot_env(2)
    context = await env.open_context()
    owner = await make_slot_user(context, 1, role=Role.OWNER, username="boss")
    member = await make_slot_user(context, 2, username="alice")
    async with env.sidecars[1].run(), env.sidecars[2].run():
        await context.user_settings.update_proxy(owner.id, "socks5://10.0.0.9:1080")
        await context.user_settings.update_proxy(member.id, PROXY)
        assert b"\nallow_private=1\n" in _config(env, 1).read_bytes()
        assert b"allow_private" not in _config(env, 2).read_bytes()
        # 绕过保存时的校验（例如 owner 转让之后）也写不进去
        box = context.secret_box.for_user(member.id)
        async with context.session_factory() as session:
            cipher = box.encrypt("socks5://10.0.0.9:1080")
            await user_setting_dao.upsert_value(session, member.id, UserSettingKey.PROXY_URL, cipher, now_millis())
            await session.commit()
        with pytest.raises(SidecarConfigError):
            await context.slot_egress.write_for_slot(2, member.id)
    assert not _config(env, 2).exists() and _phase(env, 2) == LlbotInstancePhase.STOPPED


async def test_layer_one_follows_the_role(slot_env, make_user) -> None:
    """只有身份变、代理没变时，缓存的客户端也要换：它带着内网代理的许可。"""
    context = await slot_env(0).open_context()
    owner = await make_user(role=Role.OWNER)
    await context.user_settings.update_proxy(owner.id, PRIVATE_PROXY)
    clients = UserHttpClients(context.user_settings.get_egress_profile, context.egress)
    try:
        await clients.for_user(owner.id)
        async with context.session_factory() as session:
            (await session.get(AppUser, owner.id)).role = Role.ADMIN
            await session.commit()
        with pytest.raises(EgressDeniedError):
            await clients.for_user(owner.id)
    finally:
        await clients.aclose()


PRIVATE_PROXY = "socks5://10.0.0.9:1080"


async def _transfer(context: AppContext, owner, target_id: int) -> None:
    reauth = Reauth(owner.password, pyotp.TOTP(owner.totp_seed).now())
    await context.user_admin.transfer_owner(owner, target_id, reauth)
    await context.slots.wait_idle()


@pytest.mark.parametrize("state", [SlotState.ASSIGNED, SlotState.SUSPENDED])
async def test_owner_transfer_rewrites_both_slots_at_once(slot_env, make_slot_user, state) -> None:
    env = slot_env(2)
    context = await env.open_context()
    owner = await make_slot_user(context, 1, role=Role.OWNER, username="boss")
    member = await make_slot_user(context, 2, username="alice")
    async with env.sidecars[1].run(), env.sidecars[2].run():
        await context.user_settings.update_proxy(owner.id, PROXY)
        await context.user_settings.update_proxy(member.id, OTHER_PROXY)
        assert b"allow_private=1" in _config(env, 1).read_bytes()
        await _set_slot(context, 1, state=state)
        await _transfer(context, owner, member.id)
    assert _config(env, 1).read_bytes() == f"mode=proxy\nproxy={PROXY}\n".encode()
    assert b"allow_private=1" in _config(env, 2).read_bytes()
    assert _phase(env, 1) == _phase(env, 2) == LlbotInstancePhase.RUNNING


async def test_former_owner_loses_the_private_proxy(slot_env, make_slot_user, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    owner = await make_slot_user(context, 1, role=Role.OWNER, username="boss")
    successor = await make_user(username="alice")
    async with env.sidecars[1].run():
        await context.user_settings.update_proxy(owner.id, PRIVATE_PROXY)
        await _transfer(context, owner, successor.id)
        assert not _config(env).exists() and _phase(env) == LlbotInstancePhase.STOPPED
        assert (await _slot(context)).is_proxy_sync_pending
        # 换成允许的代理后自己恢复
        await context.user_settings.update_proxy(owner.id, PROXY)
    assert b"allow_private" not in _config(env).read_bytes() and _phase(env) == LlbotInstancePhase.RUNNING


async def _store_proxy(context: AppContext, user_id: int, proxy: str) -> None:
    """直接存库，相当于第一期留下的设置。"""
    async with context.session_factory() as session:
        cipher = context.secret_box.for_user(user_id).encrypt(proxy)
        await user_setting_dao.upsert_value(session, user_id, UserSettingKey.PROXY_URL, cipher, now_millis())
        await session.commit()


async def test_startup_syncs_proxies_saved_earlier(slot_env, make_slot_user, make_user) -> None:
    env = slot_env(3)
    context = await env.open_context()
    operator = await make_user(role=Role.OWNER)
    await bind_legacy_slot(context, operator.id)
    stale, current, _ = [await make_slot_user(context, i, username=f"user{i}") for i in (1, 2, 3)]
    await _store_proxy(context, operator.id, OTHER_PROXY)
    async with env.sidecars[1].run(), env.sidecars[2].run(), env.sidecars[3].run():
        await context.user_settings.update_proxy(current.id, PROXY)
        await _store_proxy(context, stale.id, PROXY)
        untouched = _config(env, 2).stat().st_mtime_ns
        context.slots.start_background_sync()
        await context.slots.wait_idle()
        assert b"mode=proxy" in _config(env, 1).read_bytes()
        assert _config(env, 2).stat().st_mtime_ns == untouched
        assert not _config(env, 3).exists() and not (await _slot(context, 3)).is_proxy_sync_pending
        plugin = env.llbot[0].default.plugin(PROXY_PLUGIN)
        assert plugin.config["proxyAgent"] == OTHER_PROXY
        # 再启动一次：内容一致的 builtin:proxy 不重写，免得插件重新加载
        writes = [line for line in env.llbot[0].requests if not line.startswith("GET ")]
        await context.slot_egress.sync_saved()
        assert [line for line in env.llbot[0].requests if not line.startswith("GET ")] == writes


async def test_startup_keeps_a_builtin_proxy_nobody_saved(slot_env, make_user) -> None:
    env = slot_env(0)
    context = await env.open_context()
    operator = await make_user(role=Role.OWNER)
    await bind_legacy_slot(context, operator.id)
    plugin = env.llbot[0].default.plugin(PROXY_PLUGIN)
    plugin.config["proxyAgent"] = OTHER_PROXY
    assert await context.slot_egress.sync_saved() == 0
    assert plugin.config["proxyAgent"] == OTHER_PROXY


async def test_startup_sync_failure_is_retried_later(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    await _store_proxy(context, user.id, PROXY)
    assert await context.slot_egress.sync_saved() == 0
    assert (await _slot(context)).is_proxy_sync_pending and _phase(env) == LlbotInstancePhase.STOPPED
    async with env.sidecars[1].run():
        assert await context.slot_egress.retry_pending() == 1
    assert _phase(env) == LlbotInstancePhase.RUNNING


async def test_rebound_proxy_stays_cut_off_without_restarts(slot_env, make_slot_user) -> None:
    """非 owner 的代理域名后来解析到受限网段：边车断网，note-cue 不改配置，也不反复停启实例。"""
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    async with env.sidecars[1].run():
        await context.user_settings.update_proxy(user.id, PROXY)
        env.sidecars[1].proxy_state = SidecarState.PROXY_ADDRESS_BLOCKED
        # 已生效的配置变成受限，以及带着受限地址重新保存，两种情况都一样
        for _ in range(2):
            env.sidecars[1].step()
            status = await context.slot_egress.sidecar_status(user.id)
            assert (status.state, status.mode) == (SidecarState.PROXY_ADDRESS_BLOCKED, "none")
            assert status.proxy_masked == "socks5h://9.9.9.9:1080"
            assert await context.slot_egress.retry_pending() == 0
            await context.user_settings.update_proxy(user.id, PROXY)
        [view] = await context.slot_egress.views_for_user(user.id)
    assert view.hint == "代理地址指向内网或受限地址，已断网，请更换代理" and not view.is_healthy
    assert not view.is_sync_pending
    assert env.sidecars[1].applied == [f"mode=proxy\nproxy={PROXY}\n".encode()]
    assert env.llbot[1].requests == [] and _phase(env) == LlbotInstancePhase.RUNNING


@pytest.mark.parametrize(
    "raw",
    [
        b"mode=direct\nallow_private=1\n",
        b"mode=proxy\nproxy=socks5://9.9.9.9:1\nallow_private=yes\n",
        b"mode=proxy\nproxy=socks5://9.9.9.9:1\nallow_private=1\nallow_private=1\n",
    ],
)
def test_fake_sidecar_rejects_misused_allow_private(raw: bytes) -> None:
    with pytest.raises(ValueError):
        fakes_sidecar.parse_egress_config(raw)


# ---------- 分配与回收用到的方法 ----------


async def test_write_and_clear_for_slot(slot_env, make_slot_user, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    stranger = await make_user()
    await _set_slot(context, state=SlotState.SUSPENDED, is_proxy_sync_pending=True)
    async with env.sidecars[1].run(), context.gateways.slot_lock(1):
        # 调用方已持锁，这几个方法不得再取锁
        status = await asyncio.wait_for(context.slot_egress.write_for_slot(1, user.id), 5)
        assert status.state == SidecarState.DIRECT and not (await _slot(context)).is_proxy_sync_pending
        with pytest.raises(SidecarConfigError):
            await context.slot_egress.write_for_slot(1, stranger.id)
        await asyncio.wait_for(context.slot_egress.clear_for_slot(1), 5)
    assert not _config(env).exists()
    await context.slot_egress.apply_builtin_proxy(1, user.id)
    assert env.llbot[1].requests == []


async def test_reclaiming_slot_is_not_written_again(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    lock = context.gateways.slot_lock(1)
    assert context.gateways.slot_lock(1) is lock and context.gateways.slot_lock(2) is not lock
    async with lock:
        saving = asyncio.create_task(context.user_settings.update_proxy(user.id, PROXY))
        await asyncio.sleep(0.1)
        assert not saving.done()
        await _set_slot(context, state=SlotState.RECLAIMING)
        await context.slot_egress.clear_for_slot(1)
    await saving
    assert not _config(env).exists()


async def test_concurrent_saves_end_with_the_stored_setting(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    async with env.sidecars[1].run():
        await asyncio.gather(
            *(context.user_settings.update_proxy(user.id, f"socks5://9.9.9.9:{port}") for port in range(1080, 1085))
        )
    stored = (await context.user_settings.get_egress_profile(user.id)).proxy_url
    assert f"proxy={stored}\n".encode() in _config(env).read_bytes()


# ---------- 槽位状态 ----------


async def test_suspended_slot_is_only_marked_then_retry_writes_the_file(slot_env, make_slot_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    await _set_slot(context, state=SlotState.SUSPENDED)
    await context.user_settings.update_proxy(user.id, PROXY)
    assert (await _slot(context)).is_proxy_sync_pending and not _config(env).exists()
    async with env.sidecars[1].run():
        assert await context.slot_egress.retry_pending() == 1
    assert b"mode=proxy" in _config(env).read_bytes()
    assert env.llbot[1].requests == []


async def test_user_without_slot_touches_no_slot(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    user = await make_user()
    # 没有槽位时照第一期规则，边车用不了的地址也能保存
    await context.user_settings.update_proxy(user.id, "socks5://only-user@9.9.9.9:1080")
    assert await context.slot_egress.sidecar_status(user.id) is None
    assert await context.slot_egress.views_for_user(user.id) == ()
    with pytest.raises(SidecarConfigError):
        await context.slot_egress.check_user_proxy(user.id)
    await context.user_settings.update_proxy(user.id, PROXY)
    await context.slot_egress.check_user_proxy(user.id)
    await context.user_settings.clear_proxy(user.id)
    await context.slot_egress.check_user_proxy(user.id)
    assert not _config(env).exists() and env.llbot[1].requests == []


INCOMPATIBLE = (
    "socks5://[2620:fe::fe]:1080",
    "socks5://only-user@9.9.9.9:1080",
    "socks5://bad_host.example.com:1080",
    "socks5://代理.example.com:1080",
)


@pytest.mark.parametrize("raw", INCOMPATIBLE)
async def test_incompatible_proxy_is_refused_with_slot_or_in_queue(slot_env, make_slot_user, make_user, raw) -> None:
    context = await slot_env(1).open_context()
    holder = await make_slot_user(context, 1, username="holder")
    waiting = await make_user(username="waiting")
    async with context.session_factory() as session:
        await qq_slot_dao.enqueue_request(session, waiting.id, now_millis())
        await session.commit()
    for user in (holder, waiting):
        with pytest.raises(SidecarConfigError):
            await context.user_settings.update_proxy(user.id, raw)
        assert await context.user_settings.get_proxy_masked(user.id) == ""


# ---------- 0 号槽位 ----------


async def test_legacy_slot_writes_builtin_proxy_only(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    owner = await make_user(role=Role.OWNER)
    await bind_legacy_slot(context, owner.id)
    plugin = env.llbot[0].default.plugin(PROXY_PLUGIN)
    await context.user_settings.update_proxy(owner.id, PROXY)
    assert plugin.config["proxyAgent"] == PROXY.replace("socks5h://", "socks5://")
    await context.user_settings.clear_proxy(owner.id)
    assert plugin.config["proxyAgent"] == ""
    assert not _config(env).exists() and env.llbot[1].requests == []

    env.llbot[0].is_down = True
    await context.user_settings.update_proxy(owner.id, OTHER_PROXY)
    assert (await _slot(context, 0)).is_proxy_sync_pending
    env.llbot[0].is_down = False
    assert await context.slot_egress.retry_pending() == 1
    assert plugin.config["proxyAgent"] == OTHER_PROXY
    # 0 号的 QQ 本来就直连，第 2 层失败不停实例
    assert STOP not in env.llbot[0].requests


async def test_legacy_slot_drops_a_proxy_no_longer_allowed(slot_env, make_user) -> None:
    """owner 转让后，0 号槽位里原来的内网代理要清空；它的 QQ 本来就直连，不停实例。"""
    env = slot_env(1)
    context = await env.open_context()
    owner = await make_user(role=Role.OWNER, username="boss", totp=True)
    successor = await make_user(username="alice")
    await bind_legacy_slot(context, owner.id)
    plugin = env.llbot[0].default.plugin(PROXY_PLUGIN)
    await context.user_settings.update_proxy(owner.id, PRIVATE_PROXY)
    assert plugin.config["proxyAgent"] == PRIVATE_PROXY
    await _set_role(context, owner.id, Role.ADMIN)
    await _set_role(context, successor.id, Role.OWNER)
    await context.slot_egress.on_role_changed(owner.id)
    assert plugin.config["proxyAgent"] == "" and STOP not in env.llbot[0].requests
    assert (await _slot(context, 0)).is_proxy_sync_pending
    # 换成允许的代理后恢复同步
    await context.user_settings.update_proxy(owner.id, OTHER_PROXY)
    assert plugin.config["proxyAgent"] == OTHER_PROXY and not (await _slot(context, 0)).is_proxy_sync_pending


async def _set_role(context: AppContext, user_id: int, role: Role) -> None:
    async with context.session_factory() as session:
        (await session.get(AppUser, user_id)).role = role
        await session.commit()


# ---------- 状态说明与页面 ----------


def test_every_sidecar_state_has_a_hint() -> None:
    assert set(SIDECAR_STATE_HINTS) == set(SidecarState) and all(SIDECAR_STATE_HINTS.values())
    assert describe_sidecar(None, now_millis()) == SIDECAR_STALE_HINT


async def _page(context: AppContext, user) -> tuple[httpx.AsyncClient, str]:
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(context)), base_url=TEST_BASE_URL)
    return client, await login_as(client, user)


async def test_network_tab_with_sidecar(slot_env, make_slot_user, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    env = slot_env(1)
    context = await env.open_context()
    user = await make_slot_user(context, 1)
    client, csrf = await _page(context, user)
    async with client, env.sidecars[1].run():
        saved = await client.post("/settings/proxy", data={"csrf_token": csrf, "proxy_url": PROXY})
        assert saved.headers["location"] == f"{NETWORK_TAB}&notice=saved"
        page = (await client.get(NETWORK_TAB)).text
        for text in (
            "域名解析（DNS）不经代理",
            "UDP 与 IPv6 连接一律被拦截",
            "切换代理时 QQ 会断开重连",
            "建议填固定 IP",
        ):
            assert text in page
        assert SIDECAR_STATE_HINTS[SidecarState.ACTIVE] in page
        assert "建议使用 SOCKS5" not in page and "未同步" not in page and WORD not in page

        await client.post("/settings/proxy", data={"csrf_token": csrf, "proxy_url": OTHER_PROXY})
        page = (await client.get(NETWORK_TAB)).text
        assert "建议使用 SOCKS5" in page and "http://9.9.9.9:3128" in page

        refused = await client.post("/settings/proxy", data={"csrf_token": csrf, "proxy_url": INCOMPATIBLE[0]})
        assert refused.status_code == 400 and "不支持 IPv6" in refused.text

        env.sidecars[1].is_responding = False
        await client.post("/settings/proxy", data={"csrf_token": csrf, "proxy_url": PROXY})
        page = (await client.get(NETWORK_TAB)).text
        assert "代理设置未同步到 QQ 槽位" in page and "QQ 已停止" in page
        assert SYNC_PENDING_HINT in page and SIDECAR_STATE_HINTS[SidecarState.ACTIVE] not in page

        status_file = env.specs[0].egress_dir / "status.json"
        document = json.loads(status_file.read_text(encoding="utf-8"))
        status_file.write_text(json.dumps({**document, "checked_at": 1}), encoding="utf-8")
        assert SIDECAR_STALE_HINT in (await client.get(NETWORK_TAB)).text
    assert WORD not in caplog.text


async def test_network_tab_for_legacy_slot_and_no_slot(slot_env, make_user) -> None:
    env = slot_env(1)
    context = await env.open_context()
    owner = await make_user(role=Role.OWNER)
    await bind_legacy_slot(context, owner.id)
    client, _ = await _page(context, owner)
    async with client:
        assert "QQ 连接不走代理，只有模型、Bark 与 LLBot 插件请求经代理" in (await client.get(NETWORK_TAB)).text
    client, _ = await _page(context, await make_user())
    async with client:
        page = (await client.get(NETWORK_TAB)).text
        assert "你还没有 QQ 槽位" in page and "QQ 连接不走代理" not in page
