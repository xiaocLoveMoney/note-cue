"""M0 接口探测：对指定群调用历史消息与群公告接口，录下原始响应以确认结构与分页参数。

运行：``python -m note_cue.tools.probe_api --group-id 123456 [--count 20] [--message-seq 0]``
"""

import argparse
import asyncio
import logging
from typing import Any

from note_cue.config import Settings
from note_cue.consts.onebot_consts import ActionName
from note_cue.manager.onebot_client import OneBotClient, OneBotError
from note_cue.service.record_store import RecordStore

logger = logging.getLogger(__name__)

PROBE_KIND = "probe"
DEFAULT_HISTORY_COUNT = 20
MAX_HISTORY_COUNT = 100
MIN_GROUP_ID = 10_000
MAX_GROUP_ID = 99_999_999_999


def _group_id(value: str) -> int:
    group_id = int(value)
    if not MIN_GROUP_ID <= group_id <= MAX_GROUP_ID:
        raise argparse.ArgumentTypeError(f"group id out of range: {value}")
    return group_id


def _history_count(value: str) -> int:
    count = int(value)
    if not 1 <= count <= MAX_HISTORY_COUNT:
        raise argparse.ArgumentTypeError(f"count must be within 1..{MAX_HISTORY_COUNT}")
    return count


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析并校验命令行参数。

    Args:
        argv: 参数列表，缺省读取 ``sys.argv``。

    Returns:
        包含 group_id、count、message_seq 的命名空间。
    """
    parser = argparse.ArgumentParser(description="探测 OneBot 群历史消息与群公告接口")
    parser.add_argument("--group-id", type=_group_id, required=True)
    parser.add_argument("--count", type=_history_count, default=DEFAULT_HISTORY_COUNT)
    parser.add_argument("--message-seq", type=int, default=None, help="分页起点（实测是否支持）")
    return parser.parse_args(argv)


async def probe(args: argparse.Namespace) -> None:
    """连接 OneBot 实现，依次调用历史消息、群公告接口并录制响应，完成后断开。

    Args:
        args: ``parse_args`` 的结果。
    """
    settings = Settings()
    store = RecordStore(settings.record_dir)
    client = OneBotClient(settings.onebot_ws_url, settings.onebot_token.get_secret_value())

    history_params: dict[str, Any] = {"group_id": args.group_id, "count": args.count}
    if args.message_seq is not None:
        history_params["message_seq"] = args.message_seq
    calls = [
        (ActionName.GET_GROUP_MSG_HISTORY, history_params),
        (ActionName.GET_GROUP_NOTICE, {"group_id": args.group_id}),
    ]

    async def on_connected(conn: OneBotClient) -> None:
        try:
            for action, params in calls:
                await _probe_one(conn, store, action, params)
        finally:
            await conn.stop()

    async def ignore_event(_event: dict[str, Any]) -> None:
        return None

    await client.run(ignore_event, on_connected)


async def _probe_one(conn: OneBotClient, store: RecordStore, action: ActionName, params: dict[str, Any]) -> None:
    try:
        data = await conn.call(action, params)
    except OneBotError as e:
        logger.warning("probe failed: %s", e)
        store.append(PROBE_KIND, {"action": str(action), "params": params, "error": str(e)})
        return
    path = store.append(PROBE_KIND, {"action": str(action), "params": params, "data": data})
    logger.info("%s ok, structure=%s -> %s", action, describe_structure(data), path.name)


def describe_structure(data: Any) -> str:
    """描述响应结构（键名与列表长度），不输出内容本身。

    Args:
        data: 动作响应的 data 字段。

    Returns:
        结构描述文本。
    """
    if isinstance(data, list):
        first = describe_structure(data[0]) if data else "empty"
        return f"list[{len(data)}] of {first}"
    if isinstance(data, dict):
        return "{" + ", ".join(f"{k}: {describe_structure(v)}" for k, v in data.items()) + "}"
    return type(data).__name__


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(probe(parse_args()))
