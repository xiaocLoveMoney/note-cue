"""端到端：模拟 OneBot 服务端回放合成样例 → 落库 → 预筛 → 聚合 → 假模型判断 → 事务 → 推送。"""

import asyncio
import secrets
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from websockets.asyncio.server import serve

from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import ItemStatus
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind
from note_cue.consts.time_consts import LLM_DATETIME_FORMAT, MILLIS_PER_DAY
from note_cue.manager.onebot_client import OneBotClient
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.service.item_service import ItemService
from note_cue.service.notify_service import NotifyService
from note_cue.service.pipeline import Pipeline
from note_cue.service.sync_service import SyncService
from note_cue.tools.mock_onebot_server import FixtureReplay, make_handler
from tests.conftest import FIXTURE_DIR
from tests.fakes import DEFAULT_JUDGEMENT, RuleCompleter
from tests.pipeline_support import make_classify, make_ingest
from tests.test_notify_service import RecordingNotifier

TZ = ZoneInfo("Asia/Shanghai")
TOKEN_BYTES = 16
TOKEN = secrets.token_urlsafe(TOKEN_BYTES)
"""OneBot access token：运行时生成，仓库里不出现像凭据的字面量。"""
TIMEOUT_SECONDS = 10


def _in_days(days: int) -> str:
    return to_local(now_millis() + days * MILLIS_PER_DAY, TZ).strftime(LLM_DATETIME_FORMAT)


def _rules() -> dict:
    meeting = {**DEFAULT_JUDGEMENT, "title": "班会：寒假社会实践分组", "start_time": _in_days(5), "location": "A301"}
    return {
        "更正": {**meeting, "title": "班会改期", "category": "schedule_change", "start_time": _in_days(6)},
        "开班会": meeting,
        "奖学金": {**DEFAULT_JUDGEMENT, "title": "补交成绩单", "category": "deadline", "deadline": _in_days(1)},
        "程序设计竞赛": {**DEFAULT_JUDGEMENT, "title": "程序设计竞赛报名", "category": "activity", "confidence": 0.8},
        "期末考试": {**DEFAULT_JUDGEMENT, "title": "数据结构期末考试", "category": "exam", "start_time": _in_days(28)},
    }


async def test_replay_end_to_end(session_factory, owner_user, profile, groups_config) -> None:
    replay = FixtureReplay(FIXTURE_DIR, interval=0)
    ingest = await make_ingest(session_factory, owner_user.id, profile, groups_config)
    sync = SyncService(ingest)
    total_events = len(replay.events)

    async with serve(make_handler(replay, TOKEN), "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = OneBotClient(f"ws://127.0.0.1:{port}", TOKEN)

        async def on_event(event: dict) -> None:
            await ingest.ingest_event(event)
            if len(replay.sent) == total_events:
                await asyncio.sleep(0.2)
                await client.stop()

        await asyncio.wait_for(client.run(on_event, sync.on_connected), TIMEOUT_SECONDS)

    completer = RuleCompleter(_rules())
    notifier = RecordingNotifier()
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    notify = NotifyService(session_factory, [notifier, mail], TZ)
    classify = make_classify(session_factory, completer)
    pipeline = Pipeline(session_factory, classify, ItemService(session_factory, TZ), notify, window_millis=0)
    stats = await pipeline.run_once(owner_user.id)
    again = await pipeline.run_once(owner_user.id)

    async with session_factory() as session:
        items = {item.title: item for item in await session.scalars(select(NoticeItem))}
        message_count = await session.scalar(select(func.count()).select_from(RawMessage))
    # 两个群转发的同一条班会通知只生成一个事务，随后的更正被识别为改期
    assert set(items) == {"程序设计竞赛报名", "补交成绩单", "数据结构期末考试", "班会：寒假社会实践分组"}
    assert items["班会：寒假社会实践分组"].reschedule_count == 1
    assert all(item.status == ItemStatus.PENDING for item in items.values())
    assert stats.created == 4 and stats.merged == 1 and stats.rescheduled == 1
    assert again.messages == 0
    # 忽略群的消息不落库；公告经轮询入库
    assert message_count == total_events - 1 + 1
    titles = [title for title, _, _ in notifier.sent]
    assert "【新通知】补交成绩单" in titles and "【改期】班会：寒假社会实践分组" in titles
    # 邮件不看紧急度：每个新事务一封，改期再发一封；Bark 只收到紧急的
    new_mails = {m.mail_subject for m in mail.messages if m.kind == NotifyKind.IMMEDIATE}
    assert new_mails == {f"【DEV】[notice·cue][新通知] {title}" for title in items}
    assert "【DEV】[notice·cue][改期] 班会：寒假社会实践分组" in {m.mail_subject for m in mail.messages}
    assert len(notifier.messages) < len(mail.messages)
    assert all("--- 来源消息（已脱敏）---" in m.mail_body for m in mail.messages)
