"""模拟 OneBot 服务端：参数校验、缺省行为不变，以及两个进程各自的账号、标记与 token 互不混淆。"""

import asyncio
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed

from note_cue.consts.onebot_consts import ActionName
from note_cue.tools.mock_onebot_server import (
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_PORT,
    MAX_SELF_ID,
    MAX_TAG_LENGTH,
    POLICY_VIOLATION_CLOSE_CODE,
    FixtureReplay,
    parse_args,
)
from tests.onebot_process import FIXTURE_DIR, MockProcess, mock_process

TOKEN_BYTES = 16
RECEIVE_TIMEOUT_SECONDS = 10
SAMPLE_SELF_ID = 800000001
NOTICE_GROUP = 900000002
SELF_ID_A = 800000101
SELF_ID_B = 800000102
TAG_A = "a"
TAG_B = "b"


@pytest.fixture
async def start_mock(allow_loopback_port) -> AsyncIterator[Callable[..., Awaitable[MockProcess]]]:
    """``mock = await start_mock("--self-id", "…", "--tag", "…")``，测试结束时统一关闭。"""
    async with AsyncExitStack() as stack:

        async def _start(*args: str) -> MockProcess:
            return await stack.enter_async_context(mock_process(allow_loopback_port, *args))

        yield _start


async def _receive_events(ws: ClientConnection, count: int) -> list[dict[str, Any]]:
    async with asyncio.timeout(RECEIVE_TIMEOUT_SECONDS):
        return [json.loads(await ws.recv()) for _ in range(count)]


async def _call(ws: ClientConnection, action: ActionName, **params: Any) -> Any:
    echo = secrets.token_hex(TOKEN_BYTES)
    await ws.send(json.dumps({"action": action, "params": params, "echo": echo}))
    async with asyncio.timeout(RECEIVE_TIMEOUT_SECONDS):
        while True:
            response = json.loads(await ws.recv())
            if response.get("echo") == echo:
                return response["data"]


def _texts(events: list[dict[str, Any]]) -> list[str]:
    return [segment["data"]["text"] for event in events for segment in event["message"] if segment["type"] == "text"]


def _mentions(events: list[dict[str, Any]]) -> set[str]:
    return {segment["data"]["qq"] for event in events for segment in event["message"] if segment["type"] == "at"}


# ---- 参数与样例改写 ----


def test_default_args_unchanged() -> None:
    args = parse_args([])
    assert (args.port, args.interval) == (DEFAULT_PORT, DEFAULT_INTERVAL_SECONDS)
    assert (args.self_id, args.tag) == (None, None)


def test_default_replay_keeps_fixture_as_is(sample_events, sample_notices) -> None:
    replay = FixtureReplay(FIXTURE_DIR, interval=0)
    assert replay.events == sample_events
    assert replay.account["self_id"] == SAMPLE_SELF_ID
    for group_id, notices in sample_notices.items():
        replayed = [{**notice, "publish_time": 0} for notice in replay.notices[group_id]]
        assert replayed == [{**notice, "publish_time": 0} for notice in notices]


@pytest.mark.parametrize(
    "argv",
    [
        ["--self-id", "0"],
        ["--self-id", "-1"],
        ["--self-id", str(MAX_SELF_ID + 1)],
        ["--self-id", "abc"],
        ["--mention-id", "0"],
        ["--group", "0"],
        ["--group", "abc"],
        ["--tag", ""],
        ["--tag", "a b"],
        ["--tag", "a\n"],
        ["--tag", "x" * (MAX_TAG_LENGTH + 1)],
    ],
)
def test_invalid_args_are_rejected(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        parse_args(argv)


def test_tag_covers_reply_reference(tmp_path: Path) -> None:
    """回复段引用的消息 id 与被引用的消息一起加标记，引用关系不断。"""
    for source in FIXTURE_DIR.glob("sample_*"):
        (tmp_path / source.name).write_bytes(source.read_bytes())
    events_file = tmp_path / "sample_events.jsonl"
    first = json.loads(events_file.read_text(encoding="utf-8").splitlines()[0])
    reply = {**first, "message_id": 2, "message": [{"type": "reply", "data": {"id": str(first["message_id"])}}]}
    events_file.write_text(f"{json.dumps(first)}\n{json.dumps(reply)}\n", encoding="utf-8")
    replay = FixtureReplay(tmp_path, interval=0, tag=TAG_A)
    assert replay.events[1]["message"][0]["data"]["id"] == replay.events[0]["message_id"]


def test_two_accounts_can_share_the_same_messages() -> None:
    """同群的两个 QQ：消息 id 与 @ 的对象相同，只有登录账号不同；``--group`` 之外的群全部去掉。"""
    replays = []
    for self_id in (SELF_ID_A, SELF_ID_B):
        argv = ["--self-id", str(self_id), "--mention-id", str(SELF_ID_B), "--group", str(NOTICE_GROUP)]
        args = parse_args(argv)
        replays.append(
            FixtureReplay(
                FIXTURE_DIR, interval=0, self_id=args.self_id, mention_id=args.mention_id, group_ids=args.group
            )
        )
    first, second = replays
    assert {event["self_id"] for event in first.events} == {SELF_ID_A}
    assert str(SELF_ID_A) not in _mentions(first.events)
    assert [{**event, "self_id": 0} for event in first.events] == [{**event, "self_id": 0} for event in second.events]
    assert {event["group_id"] for event in first.events} == {NOTICE_GROUP}
    assert [group["group_id"] for group in first.account["groups"]] == [NOTICE_GROUP]
    assert list(first.notices) == [str(NOTICE_GROUP)]


# ---- 子进程 ----


async def test_default_process_replays_fixture(start_mock, sample_events) -> None:
    mock = await start_mock()
    async with mock.connect() as ws:
        events = await _receive_events(ws, len(sample_events))
    assert [{**event, "time": 0} for event in events] == [{**event, "time": 0} for event in sample_events]


async def test_two_processes_are_distinguishable(start_mock, sample_events) -> None:
    mock_a, mock_b = await asyncio.gather(
        start_mock("--self-id", str(SELF_ID_A), "--tag", TAG_A),
        start_mock("--self-id", str(SELF_ID_B), "--tag", TAG_B),
    )
    seen: dict[str, list[dict[str, Any]]] = {}
    for mock, self_id, tag in ((mock_a, SELF_ID_A, TAG_A), (mock_b, SELF_ID_B, TAG_B)):
        async with mock.connect() as ws:
            events = await _receive_events(ws, len(sample_events))
            login = await _call(ws, ActionName.GET_LOGIN_INFO)
            notices = await _call(ws, ActionName.GET_GROUP_NOTICE, group_id=NOTICE_GROUP)
            history = await _call(ws, ActionName.GET_GROUP_MSG_HISTORY, group_id=events[0]["group_id"])
        assert login["user_id"] == self_id
        assert {event["self_id"] for event in events} == {self_id}
        assert str(self_id) in _mentions(events)
        assert str(SAMPLE_SELF_ID) not in _mentions(events)
        assert all(event["message_id"].startswith(f"{tag}-") for event in [*events, *history["messages"]])
        assert _texts(events)
        assert all(text.startswith(f"[{tag}] ") for text in _texts(events))
        assert notices
        assert all(notice["notice_id"].startswith(f"{tag}-") for notice in notices)
        assert all(notice["message"]["text"].startswith(f"[{tag}] ") for notice in notices)
        seen[tag] = events
    ids = {tag: {event["message_id"] for event in events} for tag, events in seen.items()}
    assert ids[TAG_A].isdisjoint(ids[TAG_B])
    assert set(_texts(seen[TAG_A])).isdisjoint(_texts(seen[TAG_B]))


async def test_each_process_only_accepts_its_own_token(start_mock) -> None:
    mock_a, mock_b = await asyncio.gather(start_mock("--tag", TAG_A), start_mock("--tag", TAG_B))
    for mock, other in ((mock_a, mock_b), (mock_b, mock_a)):
        async with mock.connect(token=other.token) as ws:
            with pytest.raises(ConnectionClosed) as caught:
                await asyncio.wait_for(ws.recv(), RECEIVE_TIMEOUT_SECONDS)
        assert caught.value.rcvd.code == POLICY_VIOLATION_CLOSE_CODE
