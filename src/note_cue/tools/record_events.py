"""M0 录制工具：连上 OneBot 实现，把收到的全部事件原样录到本地，并打印不含消息正文的摘要。

运行：``python -m note_cue.tools.record_events``（宿主机）或
``docker compose --profile record up recorder``（容器）。Ctrl+C 退出。
"""

import asyncio
import logging
from typing import Any

from note_cue.config import Settings
from note_cue.consts.message_consts import AT_ALL_QQ, SegmentType
from note_cue.consts.onebot_consts import META_EVENT_HEARTBEAT, ActionName, PostType
from note_cue.manager.onebot_client import OneBotClient
from note_cue.service.message_parser import segment_list
from note_cue.service.record_store import RecordStore
from note_cue.service.sanitizer import mask_id

logger = logging.getLogger(__name__)

EVENTS_KIND = "events"
STARTUP_KIND = "startup"


def summarize_event(event: dict[str, Any]) -> str:
    """生成事件摘要：类型、群号尾号、消息段类型，不含正文与昵称。

    Args:
        event: OneBot 事件。

    Returns:
        单行摘要文本。
    """
    post_type = event.get("post_type", "?")
    sub_type = event.get("message_type") or event.get("notice_type") or event.get("meta_event_type") or ""
    group_id = event.get("group_id")
    group_part = f" group={mask_id(group_id)}" if group_id else ""
    message_segments = segment_list(event.get("message"))
    segments = [seg.get("type", "?") for seg in message_segments]
    is_at_all = any(
        seg.get("type") == SegmentType.AT and seg.get("data", {}).get("qq") == AT_ALL_QQ for seg in message_segments
    )
    segment_part = f" segments={segments}" if segments else ""
    at_all_part = " AT_ALL" if is_at_all else ""
    return f"{post_type}/{sub_type}{group_part}{segment_part}{at_all_part}"


async def main() -> None:
    """录制入口。"""
    settings = Settings()
    store = RecordStore(settings.record_dir)
    client = OneBotClient(settings.onebot_ws_url, settings.onebot_token.get_secret_value())

    async def on_connected(conn: OneBotClient) -> None:
        login_info = await conn.call(ActionName.GET_LOGIN_INFO)
        status = await conn.call(ActionName.GET_STATUS)
        groups = await conn.call(ActionName.GET_GROUP_LIST)
        store.append(STARTUP_KIND, {"login_info": login_info, "status": status, "groups": groups})
        logger.info("logged in, online=%s, group_count=%d", (status or {}).get("online"), len(groups or []))

    async def on_event(event: dict[str, Any]) -> None:
        is_heartbeat = event.get("post_type") == PostType.META_EVENT and (
            event.get("meta_event_type") == META_EVENT_HEARTBEAT
        )
        if is_heartbeat:
            return
        path = store.append(EVENTS_KIND, event)
        logger.info("%s -> %s", summarize_event(event), path.name)

    logger.info("recording to %s, url=%s", settings.record_dir, settings.onebot_ws_url)
    await client.run(on_event, on_connected)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("recorder stopped by user")
