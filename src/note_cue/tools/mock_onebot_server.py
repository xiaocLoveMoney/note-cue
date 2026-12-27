"""模拟 OneBot 11 实现：在没有真实 QQ 接入层时，回放合成样例供演示与联调。

按 OneBot 11 正向 WebSocket 标准工作：校验 Bearer token，按间隔推送 ``sample_events.jsonl`` 中的群消息事件
（时间改写为当前时间），并应答 ``get_login_info``、``get_status``、``get_group_list``、
``get_group_msg_history``、``_get_group_notice``、``send_private_msg``。

运行：``python -m note_cue.tools.mock_onebot_server --port 3001``，token 取环境变量 ``ONEBOT_TOKEN``。

同时模拟多个 QQ 号时起多个进程，各用自己的端口、``--self-id``、``--tag`` 和环境变量 ``ONEBOT_TOKEN``
（token 不作为命令行参数，避免出现在进程列表里）。``--tag a`` 会给消息文本与公告文本加上 ``[a] ``，
给消息 id 与公告 id 加上 ``a-``。

模拟同一账号的几个 QQ 同群时不加 ``--tag``，各进程的消息 id 就相同；再用 ``--mention-id`` 让各进程里 @ 的是同一个号，
用 ``--group``（可重复）限定这个 QQ 在哪些群里。
"""

import argparse
import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from note_cue.consts.message_consts import SegmentType
from note_cue.consts.onebot_consts import AUTH_HEADER, AUTH_SCHEME, RESPONSE_STATUS_OK, RETCODE_OK, ActionName
from note_cue.service.sanitizer import mask_id

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 3001
DEFAULT_INTERVAL_SECONDS = 3.0
MIN_INTERVAL_SECONDS = 0.0
MAX_INTERVAL_SECONDS = 3600.0
MIN_PORT = 1
MAX_PORT = 65535
DEFAULT_FIXTURE_DIR = Path("tests/fixtures")
EVENTS_FILE = "sample_events.jsonl"
NOTICES_FILE = "sample_notices.json"
ACCOUNT_FILE = "sample_account.json"
TOKEN_ENV_NAME = "ONEBOT_TOKEN"  # noqa: S105 环境变量名，不是口令
POLICY_VIOLATION_CLOSE_CODE = 1008
RETCODE_UNSUPPORTED = 1404
STARTUP_DELAY_SECONDS = 1.0
MIN_SELF_ID = 1
MAX_SELF_ID = 9_999_999_999
MIN_GROUP_ID = 1
MAX_GROUP_ID = 9_999_999_999
MAX_TAG_LENGTH = 16
TAG_PATTERN = re.compile(rf"[A-Za-z0-9]{{1,{MAX_TAG_LENGTH}}}")


class FixtureReplay:
    """合成样例与回放状态。"""

    def __init__(
        self,
        fixture_dir: Path,
        interval: float,
        *,
        self_id: int | None = None,
        tag: str | None = None,
        mention_id: int | None = None,
        group_ids: Collection[int] | None = None,
    ) -> None:
        """
        Args:
            fixture_dir: 样例目录。
            interval: 相邻两条事件的推送间隔（秒）。
            self_id: 模拟的登录账号；为 None 时用样例里的账号。样例中 @ 原账号的消息段一并改成 @ 这个账号。
            tag: 加在文本与消息 id 前的标记，用来区分多个进程的数据；为 None 时不加。
            mention_id: 样例中 @ 原账号的消息段改成 @ 谁；为 None 时跟随 ``self_id``。
            group_ids: 这个账号在哪些群里，其他群的消息、公告与群列表都去掉；为 None 时用样例里的全部群。

        Raises:
            OSError / json.JSONDecodeError: 样例文件缺失或格式错误。
        """
        lines = (fixture_dir / EVENTS_FILE).read_text(encoding="utf-8").splitlines()
        self.events: list[dict[str, Any]] = [json.loads(line) for line in lines if line.strip()]
        self.notices: dict[str, list[dict[str, Any]]] = json.loads((fixture_dir / NOTICES_FILE).read_text("utf-8"))
        self.account: dict[str, Any] = json.loads((fixture_dir / ACCOUNT_FILE).read_text("utf-8"))
        self.interval = interval
        self.sent: list[dict[str, Any]] = []
        started = int(time.time())
        for notices in self.notices.values():
            for notice in notices:
                notice["publish_time"] = started
        if group_ids is not None:
            self._keep_groups(group_ids)
        if self_id is not None or mention_id is not None:
            self._use_account(self_id or self.account["self_id"], mention_id)
        if tag is not None:
            self._apply_tag(tag)

    def _keep_groups(self, group_ids: Collection[int]) -> None:
        """只留下这些群。"""
        self.events = [event for event in self.events if event["group_id"] in group_ids]
        self.notices = {group_id: notices for group_id, notices in self.notices.items() if int(group_id) in group_ids}
        self.account["groups"] = [group for group in self.account["groups"] if group["group_id"] in group_ids]

    def _use_account(self, self_id: int, mention_id: int | None) -> None:
        """把样例里的登录账号换成 ``self_id``，@ 它的消息段改成 @ ``mention_id``（缺省同 ``self_id``）。"""
        original = str(self.account["self_id"])
        self.account["self_id"] = self_id
        for event in self.events:
            event["self_id"] = self_id
            for segment in event["message"]:
                if segment["type"] == SegmentType.AT and segment["data"]["qq"] == original:
                    segment["data"]["qq"] = str(mention_id or self_id)

    def _apply_tag(self, tag: str) -> None:
        """给消息与公告的文本、id 加上标记。没有文本段的消息（图片、表情）只改 id。"""
        for event in self.events:
            event["message_id"] = _tagged_id(tag, event["message_id"])
            for segment in event["message"]:
                if segment["type"] == SegmentType.TEXT:
                    segment["data"]["text"] = _tagged_text(tag, segment["data"]["text"])
                elif segment["type"] == SegmentType.REPLY:
                    segment["data"]["id"] = _tagged_id(tag, segment["data"]["id"])
        for notices in self.notices.values():
            for notice in notices:
                notice["notice_id"] = _tagged_id(tag, notice["notice_id"])
                notice["message"]["text"] = _tagged_text(tag, notice["message"]["text"])

    def respond(self, action: str, params: dict[str, Any]) -> tuple[bool, Any]:
        """应答一个动作，返回 (是否支持, data)。"""
        group_id = params.get("group_id")
        match action:
            case ActionName.GET_LOGIN_INFO:
                return True, {"user_id": self.account["self_id"], "nickname": self.account["nickname"]}
            case ActionName.GET_STATUS:
                return True, {"online": True, "good": True}
            case ActionName.GET_GROUP_LIST:
                return True, self.account["groups"]
            case ActionName.GET_GROUP_MSG_HISTORY:
                return True, {"messages": [event for event in self.sent if event["group_id"] == group_id]}
            case ActionName.GET_GROUP_NOTICE:
                return True, self.notices.get(str(group_id), [])
            case ActionName.SEND_PRIVATE_MSG:
                logger.info("send_private_msg received, length=%d", len(str(params.get("message", ""))))
                return True, {"message_id": int(time.time())}
            case _:
                return False, None


def _tagged_id(tag: str, original_id: int | str) -> str:
    return f"{tag}-{original_id}"


def _tagged_text(tag: str, text: str) -> str:
    return f"[{tag}] {text}"


async def _replay(ws: ServerConnection, replay: FixtureReplay) -> None:
    await asyncio.sleep(STARTUP_DELAY_SECONDS)
    pending = [event for event in replay.events if event not in replay.sent]
    for event in pending:
        event = {**event, "time": int(time.time())}
        replay.sent.append(event)
        await ws.send(json.dumps(event, ensure_ascii=False))
        logger.info("pushed event message_id=%s group=%s", event["message_id"], mask_id(event["group_id"]))
        await asyncio.sleep(replay.interval)
    logger.info("replay finished, events=%d", len(pending))


def make_handler(replay: FixtureReplay, token: str):
    """构造连接处理函数。"""

    async def handler(ws: ServerConnection) -> None:
        if token and ws.request.headers.get(AUTH_HEADER) != f"{AUTH_SCHEME} {token}":
            await ws.close(code=POLICY_VIOLATION_CLOSE_CODE)
            return
        replay_task = asyncio.create_task(_replay(ws, replay))
        try:
            async for raw in ws:
                request = json.loads(raw)
                is_supported, data = replay.respond(request.get("action", ""), request.get("params") or {})
                response: dict[str, Any] = {"echo": request.get("echo")}
                if is_supported:
                    response |= {"status": RESPONSE_STATUS_OK, "retcode": RETCODE_OK, "data": data}
                else:
                    response |= {"status": "failed", "retcode": RETCODE_UNSUPPORTED, "wording": "unsupported"}
                await ws.send(json.dumps(response, ensure_ascii=False))
        except ConnectionClosed:
            logger.info("client disconnected")
        finally:
            replay_task.cancel()

    return handler


def _interval(value: str) -> float:
    parsed = float(value)
    if not MIN_INTERVAL_SECONDS <= parsed <= MAX_INTERVAL_SECONDS:
        raise argparse.ArgumentTypeError(f"interval must be in [{MIN_INTERVAL_SECONDS}, {MAX_INTERVAL_SECONDS}]")
    return parsed


def _port(value: str) -> int:
    parsed = int(value)
    if not MIN_PORT <= parsed <= MAX_PORT:
        raise argparse.ArgumentTypeError(f"port must be in [{MIN_PORT}, {MAX_PORT}]")
    return parsed


def _self_id(value: str) -> int:
    parsed = int(value)
    if not MIN_SELF_ID <= parsed <= MAX_SELF_ID:
        raise argparse.ArgumentTypeError(f"self id must be in [{MIN_SELF_ID}, {MAX_SELF_ID}]")
    return parsed


def _group_id(value: str) -> int:
    parsed = int(value)
    if not MIN_GROUP_ID <= parsed <= MAX_GROUP_ID:
        raise argparse.ArgumentTypeError(f"group must be in [{MIN_GROUP_ID}, {MAX_GROUP_ID}]")
    return parsed


def _tag(value: str) -> str:
    if not TAG_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(f"tag must be 1-{MAX_TAG_LENGTH} ASCII letters or digits")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="模拟 OneBot 11 实现，回放合成样例")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT)
    parser.add_argument("--interval", type=_interval, default=DEFAULT_INTERVAL_SECONDS)
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURE_DIR)
    parser.add_argument("--self-id", type=_self_id, default=None, help="模拟的登录账号，缺省用样例里的账号")
    parser.add_argument("--tag", type=_tag, default=None, help="加在文本与消息 id 前的标记，用来区分多个进程")
    parser.add_argument("--mention-id", type=_self_id, default=None, help="样例里 @ 登录账号的地方改成 @ 谁")
    parser.add_argument(
        "--group", type=_group_id, action="append", default=None, help="这个账号所在的群，可重复；缺省为样例里的全部群"
    )
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> None:
    """启动模拟服务端，直到进程被终止。"""
    args = parse_args(argv)
    replay = FixtureReplay(
        args.fixtures,
        args.interval,
        self_id=args.self_id,
        tag=args.tag,
        mention_id=args.mention_id,
        group_ids=args.group,
    )
    token = os.environ.get(TOKEN_ENV_NAME, "")
    async with serve(make_handler(replay, token), args.host, args.port) as server:
        logger.info("mock onebot listening on ws://%s:%d, events=%d", args.host, args.port, len(replay.events))
        await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("mock onebot stopped by user")
