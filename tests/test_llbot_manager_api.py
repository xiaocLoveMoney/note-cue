"""LLBot 管理器接口与插件配置：实例增删启停、日志、等待就绪、OneBot 与代理写入，以及各类失败对应的异常。"""

import asyncio
import logging
import secrets

import pytest

from note_cue.consts.llbot_consts import LlbotInstancePhase
from note_cue.consts.slot_consts import SLOT_STOP_TIMEOUT_SECONDS
from note_cue.manager import llbot_client
from note_cue.manager.llbot_client import (
    MAX_INSTANCE_LOG_LINE_LENGTH,
    MAX_INSTANCE_LOG_LINES,
    LlbotClient,
    LlbotConfigConflictError,
    LlbotGateway,
    LlbotInstanceBusyError,
    LlbotInstanceExistsError,
    LlbotInstanceNotFoundError,
    LlbotInstanceUnavailableError,
    LlbotPluginNotReadyError,
    LlbotRequestError,
    LlbotUnreachableError,
)
from tests.conftest import SlotEnv
from tests.fakes_llbot import ONEBOT_PLUGIN, PROTOCOL_PLUGIN, PROXY_PLUGIN, FakeLlbotSlot

INSTANCES = "/api/manager/instances"
INSTANCE = f"{INSTANCES}/default"
HOST, PORT = "0.0.0.0", 3001  # noqa: S104 -- 容器内的监听地址
NEVER_READY = 1_000_000


@pytest.fixture(autouse=True)
def fast_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llbot_client, "INSTANCE_READY_POLL_SECONDS", 0.001)


@pytest.fixture
def env(slot_env) -> SlotEnv:
    return slot_env(1)


@pytest.fixture
def fake(env: SlotEnv) -> FakeLlbotSlot:
    return env.llbot[1]


@pytest.fixture
async def client(env: SlotEnv) -> LlbotClient:
    """1 号槽位的客户端，管理口令已经设好。"""
    client = await (await env.open_context()).gateways.client_for(1)
    await client.get_auth_token_status()
    return client


@pytest.fixture
def gateway(client: LlbotClient) -> LlbotGateway:
    return client.gateway


# ---------- 实例 ----------


async def test_instance_lifecycle(gateway: LlbotGateway, fake: FakeLlbotSlot) -> None:
    [info] = await gateway.list_instances()
    assert (info.name, info.phase, info.is_default) == ("default", LlbotInstancePhase.RUNNING, True)
    assert (await gateway.stop_instance("default")).phase == LlbotInstancePhase.STOPPED
    assert (await gateway.start_instance("default")).phase == LlbotInstancePhase.RUNNING
    assert (await gateway.restart_instance("default")).phase == LlbotInstancePhase.RUNNING
    with pytest.raises(LlbotInstanceExistsError):
        await gateway.create_instance("default", autostart=True, start=True)
    await gateway.delete_instance("default")
    assert await gateway.list_instances() == []
    created = await gateway.create_instance("default", autostart=True, start=False)
    assert created.phase == LlbotInstancePhase.STOPPED and created.autostart
    assert fake.default.phase == LlbotInstancePhase.STOPPED


async def test_missing_instance(gateway: LlbotGateway) -> None:
    for call in (
        gateway.start_instance("other"),
        gateway.stop_instance("other"),
        gateway.restart_instance("other"),
        gateway.delete_instance("other"),
        gateway.get_instance_logs("other"),
        gateway.wait_instance_ready("other", 1),
    ):
        with pytest.raises(LlbotInstanceNotFoundError):
            await call


@pytest.mark.parametrize("name", ["", "../x", "a/b", "a?b", "-a", "a" * 65, "default\n"])
async def test_instance_name_is_checked_before_sending(gateway: LlbotGateway, fake: FakeLlbotSlot, name: str) -> None:
    sent = len(fake.requests)
    for call in (gateway.start_instance(name), gateway.delete_instance(name), gateway.get_instance_logs(name)):
        with pytest.raises(ValueError):
            await call
    assert len(fake.requests) == sent


async def test_other_failures_keep_status_and_message(gateway: LlbotGateway, fake: FakeLlbotSlot) -> None:
    fake.failures[("DELETE", INSTANCE)] = (409, "实例正被占用")
    with pytest.raises(LlbotInstanceBusyError):
        await gateway.delete_instance("default")
    fake.failures[("POST", f"{INSTANCE}/start")] = (500, "boom")
    with pytest.raises(LlbotRequestError) as caught:
        await gateway.start_instance("default")
    assert (caught.value.status_code, caught.value.message) == (500, "boom")
    fake.is_down = True
    with pytest.raises(LlbotUnreachableError):
        await gateway.stop_instance("default")


@pytest.mark.parametrize("data", [None, [], {}, {"name": 1, "phase": "running"}, {"name": "x", "phase": "nope"}])
async def test_malformed_instance_is_refused(gateway: LlbotGateway, monkeypatch, data) -> None:
    async def respond(*_: object, **__: object) -> object:
        return data

    monkeypatch.setattr(gateway, "call_root", respond)
    with pytest.raises(LlbotRequestError):
        await gateway.start_instance("default")
    with pytest.raises(LlbotRequestError):
        await gateway.get_instance_logs("default")


async def test_slow_operations_use_a_longer_timeout(gateway: LlbotGateway, monkeypatch) -> None:
    seen = []
    call_root = gateway.call_root

    async def spy(*args: object, **kwargs: object) -> object:
        seen.append(kwargs.get("timeout"))
        return await call_root(*args, **kwargs)

    monkeypatch.setattr(gateway, "call_root", spy)
    await gateway.stop_instance("default")
    await gateway.restart_instance("default")
    await gateway.delete_instance("default")
    assert seen == [SLOT_STOP_TIMEOUT_SECONDS] * 3


async def test_logs_are_bounded(gateway: LlbotGateway, fake: FakeLlbotSlot, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    mark = secrets.token_hex(8)
    fake.default.logs = ["old", *[mark] * (MAX_INSTANCE_LOG_LINES - 1), "x" * (MAX_INSTANCE_LOG_LINE_LENGTH + 1)]
    lines = await gateway.get_instance_logs("default")
    assert len(lines) == MAX_INSTANCE_LOG_LINES and "old" not in lines
    assert len(lines[-1]) == MAX_INSTANCE_LOG_LINE_LENGTH
    assert mark not in caplog.text


# ---------- 等待就绪 ----------


async def test_wait_ready_polls_through_startup(gateway: LlbotGateway, fake: FakeLlbotSlot) -> None:
    fake.default.not_ready_calls = 3
    assert (await gateway.wait_instance_ready("default", 5))["hasToken"] is False
    fake.default.phase = LlbotInstancePhase.STARTING
    waiting = asyncio.create_task(gateway.wait_instance_ready("default", 5))
    await asyncio.sleep(0.02)
    assert not waiting.done()
    fake.default.phase = LlbotInstancePhase.RUNNING
    await waiting


async def test_wait_ready_gives_up(gateway: LlbotGateway, fake: FakeLlbotSlot) -> None:
    fake.default.not_ready_calls = NEVER_READY
    with pytest.raises(TimeoutError):
        await gateway.wait_instance_ready("default", 0.05)
    for phase in (LlbotInstancePhase.STOPPED, LlbotInstancePhase.FAILED):
        fake.default.phase = phase
        with pytest.raises(LlbotInstanceUnavailableError) as caught:
            await gateway.wait_instance_ready("default", 5)
        assert caught.value.phase == phase


async def test_not_ready_is_distinguished_from_missing(client: LlbotClient, fake: FakeLlbotSlot) -> None:
    fake.default.not_ready_calls = 1
    with pytest.raises(LlbotPluginNotReadyError):
        await client.get_auth_token_status()


# ---------- 插件 ----------


async def test_find_and_enable_plugin(client: LlbotClient, fake: FakeLlbotSlot) -> None:
    plugin = fake.default.plugin(PROTOCOL_PLUGIN)
    plugin.state = "pending"
    assert await client.find_plugin_id(PROTOCOL_PLUGIN) == plugin.id
    assert (await client.enable_plugin(plugin.id))["state"] == "active"
    with pytest.raises(LlbotRequestError):
        await client.find_plugin_id("missing")
    plugin.id = "../../logout"
    with pytest.raises(LlbotRequestError):
        await client.find_plugin_id(PROTOCOL_PLUGIN)


async def test_onebot_ws_replaces_every_entry(client: LlbotClient, fake: FakeLlbotSlot, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    token = secrets.token_hex(16)
    config = fake.default.plugin(ONEBOT_PLUGIN).config
    config["connect"] = [
        {"type": "http", "enable": True, "port": 3000},
        {"type": "ws", "enable": False, "port": 9, "token": secrets.token_hex(4), "heartInterval": 60},
    ]
    config["other"] = "kept"
    await client.configure_onebot_ws(HOST, PORT, token)
    saved = fake.default.plugin(ONEBOT_PLUGIN).config
    endpoint = {"type": "ws", "enable": True, "host": HOST, "port": PORT, "token": token, "heartInterval": 60}
    assert saved == {"connect": [endpoint], "other": "kept"}
    assert token not in caplog.text


@pytest.mark.parametrize("conflicts", [1, NEVER_READY])
async def test_config_conflict_is_retried_once(
    client: LlbotClient, fake: FakeLlbotSlot, monkeypatch, conflicts
) -> None:
    read = client.get_plugin_schema
    reads = 0

    async def changed_meanwhile(plugin_id: str) -> dict:
        nonlocal reads
        reads += 1
        schema = await read(plugin_id)
        if reads <= conflicts:
            fake.default.plugins[plugin_id].bump()
        return schema

    monkeypatch.setattr(client, "get_plugin_schema", changed_meanwhile)
    if conflicts == 1:
        await client.set_proxy("http://9.9.9.9:3128")
        assert fake.default.plugin(PROXY_PLUGIN).config["proxyAgent"] == "http://9.9.9.9:3128"
    else:
        with pytest.raises(LlbotConfigConflictError) as caught:
            await client.set_proxy("http://9.9.9.9:3128")
        assert caught.value.current_rev == fake.default.plugin(PROXY_PLUGIN).rev
    assert reads == 2


async def test_set_proxy_rewrites_scheme_and_hides_address(client: LlbotClient, fake: FakeLlbotSlot, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    word = secrets.token_hex(8)
    await client.set_proxy(f"socks5h://u:{word}@9.9.9.9:1080")
    plugin = fake.default.plugin(PROXY_PLUGIN)
    assert plugin.config["proxyAgent"] == f"socks5://u:{word}@9.9.9.9:1080"
    await client.set_proxy("")
    assert plugin.config["proxyAgent"] == ""
    fake.failures[("PUT", f"/i/default/api/plugins/{plugin.id}/config")] = (400, f"bad proxy {word}")
    with pytest.raises(LlbotRequestError) as caught:
        await client.set_proxy(f"ftp://u:{word}@9.9.9.9:1080")
    assert word not in f"{caught.value!r} {caught.value.message}" and caught.value.__suppress_context__
    assert word not in caplog.text
