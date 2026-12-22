"""网关与网关池：同一容器共用口令与锁定，不同槽位互不影响；槽位口令文件不跟随符号链接。"""

import os
import secrets
from pathlib import Path

import httpx
import pytest

from note_cue.consts.llbot_consts import WEBUI_PASSWORD_FILE_NAME, WebuiPasswordSource
from note_cue.consts.slot_consts import LEGACY_SLOT_ID
from note_cue.dao import qq_slot_dao
from note_cue.manager.llbot_client import (
    LlbotClient,
    LlbotConfigConflictError,
    LlbotGateway,
    LlbotInstanceBusyError,
    LlbotInstanceExistsError,
    LlbotInstanceNotFoundError,
    LlbotInstanceUnavailableError,
    LlbotLockedError,
    LlbotPasswordRejectedError,
    LlbotPasswordRequiredError,
    LlbotPluginNotReadyError,
    LlbotRequestError,
    WebuiPasswordFile,
)
from note_cue.service.slot_password_store import SlotNotFoundError
from tests.fakes_llbot import FakeLlbotSlot

STATUS_PATH = "/auth-token/status"
MISSING_FILE = Path("/nonexistent/webui_token.txt")


def _plain() -> str:
    return secrets.token_hex(8)


async def test_instances_share_password_and_lock(slot_env) -> None:
    env = slot_env(1)
    context = await env.open_context()
    fake = env.llbot[1]
    gateway = await context.gateways.for_slot(1)
    first, second = LlbotClient(gateway), LlbotClient(gateway, "other")
    assert (await first.get_auth_token_status())["hasToken"] is False
    assert fake.plain and (await second.password_status()).source == WebuiPasswordSource.GENERATED
    # 没有这个实例是普通的请求失败，不影响口令
    with pytest.raises(LlbotRequestError):
        await second.get_auth_token_status()
    fake.lock_now()
    with pytest.raises(LlbotLockedError):
        await first.get_auth_token_status()
    sent = len(fake.requests)
    with pytest.raises(LlbotLockedError):
        await second.get_auth_token_status()
    with pytest.raises(LlbotLockedError):
        await gateway.call_root("GET", "/api/manager/instances")
    assert len(fake.requests) == sent and fake.total_wrong == 0


async def test_slots_do_not_share_password_or_lock(slot_env) -> None:
    env = slot_env(2)
    context = await env.open_context()
    first, second = await context.gateways.client_for(1), await context.gateways.client_for(2)
    await first.get_auth_token_status()
    await second.get_auth_token_status()
    assert env.llbot[1].plain != env.llbot[2].plain
    env.llbot[1].lock_now()
    with pytest.raises(LlbotLockedError):
        await first.get_auth_token_status()
    await second.get_auth_token_status()
    assert (await first.password_status()).locked_minutes and not (await second.password_status()).locked_minutes

    # 1 号的口令被换掉：只记 1 号的被拒，不会拿去试 2 号，2 号的口令也不会发给 1 号
    env.llbot[1].locked_until = 0
    await context.gateways.invalidate(1)
    env.llbot[1].plain = _plain()
    (env.llbot[1].data_dir / WEBUI_PASSWORD_FILE_NAME).unlink()
    with pytest.raises(LlbotPasswordRejectedError):
        await (await context.gateways.client_for(1)).get_auth_token_status()
    assert (await context.gateways.password_store(1).load_llbot_password()).rejected
    assert (await context.gateways.password_store(2).load_llbot_password()).rejected == {}
    assert env.llbot[2].total_wrong == 0


async def test_generated_password_is_encrypted_per_slot(slot_env) -> None:
    env = slot_env(1)
    context = await env.open_context()
    await (await context.gateways.client_for(1)).get_auth_token_status()
    async with context.session_factory() as session:
        cipher, *_ = await qq_slot_dao.get_webui_password(session, 1)
        legacy_cipher, *_ = await qq_slot_dao.get_webui_password(session, LEGACY_SLOT_ID)
    assert cipher and env.llbot[1].plain not in cipher and legacy_cipher is None
    # 重启后沿用库里的口令
    restarted = await env.open_context()
    await (await restarted.gateways.client_for(1)).get_auth_token_status()
    assert env.llbot[1].total_wrong == 0


async def test_gateway_without_password_file(slot_env) -> None:
    env = slot_env(1)
    context = await env.open_context()
    fake = FakeLlbotSlot(plain=_plain())
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    gateway = LlbotGateway("http://slot1-llbot:3080/", context.gateways.password_store(1), None, http)
    with pytest.raises(LlbotPasswordRequiredError):
        await gateway.call_instance("default", "GET", STATUS_PATH)
    await context.gateways.password_store(1).update_password(fake.plain)
    assert (await gateway.call_instance("default", "GET", STATUS_PATH))["hasToken"] is False
    assert (await gateway.call_root("GET", "/api/manager/instances"))["selected"] == "default"
    await gateway.close()


async def test_pool_caches_and_rebuilds_on_address_change(slot_env) -> None:
    env = slot_env(1)
    context = await env.open_context()
    pool = context.gateways
    gateway = await pool.for_slot(1)
    assert await pool.for_slot(1) is gateway
    async with context.session_factory() as session:
        slot = await qq_slot_dao.get_slot(session, 1)
        slot.webui_url = "http://slot1-moved:3080"
        await session.commit()
    assert await pool.for_slot(1) is not gateway
    with pytest.raises(SlotNotFoundError):
        await pool.for_slot(9)
    with pytest.raises(SlotNotFoundError):
        await pool.password_store(9).update_password(_plain())


async def test_slot_password_file_does_not_follow_symlinks(tmp_path: Path) -> None:
    """槽位里的 LLBot 能写自己的数据目录；链到别的槽位的口令文件时，不能把别人的口令摘要发给它。"""
    victim = tmp_path / "victim.txt"
    victim.write_text(_plain(), encoding="utf-8")
    link = tmp_path / WEBUI_PASSWORD_FILE_NAME
    link.symlink_to(victim)
    assert await WebuiPasswordFile(link, should_follow_symlinks=False).read() == ""
    assert await WebuiPasswordFile(link).read() == victim.read_text(encoding="utf-8")
    link.unlink()
    os.mkfifo(link)
    assert await WebuiPasswordFile(link, should_follow_symlinks=False).read() == ""
    link.unlink()
    link.write_text(" value \n", encoding="utf-8")
    assert await WebuiPasswordFile(link, should_follow_symlinks=False).read() == "value"
    assert await WebuiPasswordFile(MISSING_FILE, should_follow_symlinks=False).read() == ""


async def test_pool_applies_symlink_rule_to_slots(slot_env) -> None:
    env = slot_env(2)
    context = await env.open_context()
    await (await context.gateways.client_for(2)).get_auth_token_status()
    env.llbot[1].plain = _plain()
    (env.llbot[1].data_dir / WEBUI_PASSWORD_FILE_NAME).symlink_to(env.llbot[2].data_dir / WEBUI_PASSWORD_FILE_NAME)
    with pytest.raises(LlbotPasswordRequiredError):
        await (await context.gateways.client_for(1)).get_auth_token_status()
    assert env.llbot[1].total_wrong == 0


def test_instance_errors_are_request_errors() -> None:
    """现有的 ``except LlbotRequestError`` 分支要继续接得住这些更具体的异常。"""
    phase = "starting"
    errors = [
        LlbotInstanceNotFoundError("m"),
        LlbotInstanceExistsError("m"),
        LlbotInstanceBusyError("m"),
        LlbotInstanceUnavailableError(phase, "m"),
        LlbotPluginNotReadyError("m"),
        LlbotConfigConflictError("rev", "m"),
    ]
    assert all(isinstance(error, LlbotRequestError) and error.message == "m" for error in errors)
    assert [error.status_code for error in errors] == [404, 409, 409, 503, 404, 409]
    assert errors[3].phase == phase and errors[5].current_rev == "rev"
