"""摄取与连接加固：断线补漏翻页、事务外展开合并转发、落库失败重试、初始化前事件暂缓、畸形消息跳过等。

全部用临时 SQLite 与进程内假 OneBot（不连网络），对应补审报告 M-4 / M-5 / M-6 / C-7 / S-3 / O-1 / O-3 / O-7。
"""

import logging
import os
import sqlite3
import stat
import traceback
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.onebot_consts import (
    HISTORY_BACKFILL_MAX_MESSAGES,
    HISTORY_FETCH_COUNT,
    ActionName,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import raw_message_dao, user_qq_dao
from note_cue.dao.database import SQLITE_BUSY_TIMEOUT_MILLIS, create_engine, create_session_factory
from note_cue.dao.errors import DAOError
from note_cue.model.orm import Base, RawMessage, UserQqGroup
from note_cue.service import ingest_service as ingest_module
from note_cue.service import message_parser
from note_cue.service.ingest_service import IngestService
from note_cue.service.record_store import RecordStore
from note_cue.service.sync_service import SyncService
from tests.conftest import CLASS_GROUP, NOTICE_GROUP, SELF_ID
from tests.fakes import ScriptedCompleter
from tests.fakes_llbot import bind_legacy_slot, runtime_of
from tests.pipeline_support import make_ingest
from tests.test_item_service import _owner_id
from tests.test_web import _settings as _web_settings

SENDER_QQ = 812345678
SENDER_NAME = "测试昵称甲"
SECRET_TEXT = "考试地点A101 联系人分机7788"
OWNER_MODE = 0o600
PERMISSION_BITS = 0o777
SECONDS_PER_HOUR = 3600
HOURS_PER_TWO_DAYS = 48
STALE_GAP_SECONDS = HOURS_PER_TWO_DAYS * SECONDS_PER_HOUR
LOCK_PROBE_TIMEOUT_SECONDS = 0.1
FIRST_SEQ = 1001
FORWARD_TEXT = "年级大会"
REJECT_INSERT_TRIGGERS: dict[str, tuple[str, ...]] = {
    "sqlite": ("CREATE TRIGGER reject_raw BEFORE INSERT ON raw_message BEGIN SELECT RAISE(ABORT, 'rejected'); END",),
    "postgresql": (
        "CREATE OR REPLACE FUNCTION reject_raw() RETURNS trigger LANGUAGE plpgsql "
        "AS $$ BEGIN RAISE EXCEPTION 'rejected'; END $$",
        "CREATE TRIGGER reject_raw BEFORE INSERT ON raw_message FOR EACH ROW EXECUTE FUNCTION reject_raw()",
    ),
}
"""让 raw_message 的插入一律失败的触发器（按方言写；PostgreSQL 的触发器随表一起被夹具删掉）。"""


def _message(seq: int, sent_seconds: int, body: str, group_id: int = CLASS_GROUP, **extra: Any) -> dict[str, Any]:
    segments = extra.pop("segments", None) or [{"type": "text", "data": {"text": body}}]
    return {
        "post_type": "message",
        "message_type": "group",
        "message_id": seq,
        "message_seq": seq,
        "group_id": group_id,
        "user_id": SENDER_QQ,
        "time": sent_seconds,
        "sender": {"user_id": SENDER_QQ, "nickname": SENDER_NAME, "card": ""},
        "message": segments,
        **extra,
    }


def _history(count: int, start_seq: int = FIRST_SEQ, group_id: int = CLASS_GROUP) -> list[dict[str, Any]]:
    now_seconds = now_millis() // MILLIS_PER_SECOND
    return [_message(start_seq + i, now_seconds - (count - i), f"闲聊第{i}条", group_id=group_id) for i in range(count)]


class FakeOneBot:
    """进程内假 OneBot：按 message_seq 往回分页（或忽略分页参数），记录全部动作调用。"""

    def __init__(
        self,
        history: dict[int, list[dict[str, Any]]],
        *,
        honor_seq: bool = True,
        login_info: Any = None,
    ) -> None:
        self.history = history
        self.honor_seq = honor_seq
        self.login_info = {"user_id": SELF_ID} if login_info is None else login_info
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.is_connected = True

    async def call(self, action: ActionName | str, params: dict[str, Any] | None = None) -> Any:
        params = dict(params or {})
        self.calls.append((str(action), params))
        if action == ActionName.GET_LOGIN_INFO:
            return self.login_info
        if action == ActionName.GET_GROUP_LIST:
            return [{"group_id": group_id, "group_name": "群"} for group_id in self.history]
        if action == ActionName.GET_GROUP_MSG_HISTORY:
            messages = self.history.get(params["group_id"], [])
            seq = params.get("message_seq")
            if self.honor_seq and seq is not None:
                messages = [m for m in messages if m["message_seq"] <= seq]
            return {"messages": [dict(m) for m in messages[-params["count"] :]]}
        if action == ActionName.GET_GROUP_NOTICE:
            return []
        if action == ActionName.SEND_PRIVATE_MSG:
            return {"message_id": 1}
        if action == ActionName.GET_FORWARD_MSG:
            return {"messages": [{"sender": {"nickname": "教务处"}, "content": FORWARD_TEXT}]}
        return None

    def history_calls(self) -> list[dict[str, Any]]:
        return [params for action, params in self.calls if action == ActionName.GET_GROUP_MSG_HISTORY]


async def _ingest(session_factory, profile, groups_config, self_id: int | None = SELF_ID) -> IngestService:
    """为 owner 构造接入服务（库里没有 owner 时先建一个）。"""
    service = await make_ingest(session_factory, await _owner_id(session_factory), profile, groups_config)
    service.self_id = self_id
    return service


async def _rows(session_factory) -> list[RawMessage]:
    async with session_factory() as session:
        return list(await session.scalars(select(RawMessage).order_by(RawMessage.id)))


async def _get_cursor(session: AsyncSession, user_id: int, group_id: int) -> UserQqGroup | None:
    account = await user_qq_dao.get_by_self_id(session, user_id, SELF_ID)
    return None if account is None else await user_qq_dao.get_group_state(session, account.id, group_id)


async def _set_cursor(session_factory, group_id: int, seq: int) -> None:
    user_id = await _owner_id(session_factory)
    async with session_factory() as session:
        account = await user_qq_dao.ensure_account(session, user_id, SELF_ID, now_millis())
        await user_qq_dao.advance_cursor(session, account.id, group_id, message_seq=seq, notice_at=0, now=now_millis())
        await session.commit()


# ---------- M-4 断线补漏翻页 ----------


async def test_backfill_pages_back_until_cursor(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    await _set_cursor(session_factory, CLASS_GROUP, FIRST_SEQ - 1)
    history = _history(120)
    history[10]["message"] = [{"type": "at", "data": {"qq": "all"}}, {"type": "text", "data": {"text": "明天考试"}}]
    fake = FakeOneBot({CLASS_GROUP: history})

    await SyncService(ingest).on_connected(fake)

    rows = await _rows(session_factory)
    assert len(rows) == len(history)
    assert any(row.is_at_all for row in rows)
    calls = fake.history_calls()
    assert "message_seq" not in calls[0] and calls[0]["count"] == HISTORY_FETCH_COUNT
    assert all("message_seq" in params for params in calls[1:])
    async with session_factory() as session:
        cursor = await _get_cursor(session, await _owner_id(session_factory), CLASS_GROUP)
    assert cursor.last_message_seq == history[-1]["message_seq"]


async def test_backfill_without_cursor_fetches_one_page(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    fake = FakeOneBot({CLASS_GROUP: _history(120)})
    await SyncService(ingest).on_connected(fake)
    assert len(fake.history_calls()) == 1
    assert len(await _rows(session_factory)) == HISTORY_FETCH_COUNT


async def test_backfill_stops_when_paging_is_ignored(session_factory, profile, groups_config, caplog) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    await _set_cursor(session_factory, CLASS_GROUP, FIRST_SEQ - 1)
    fake = FakeOneBot({CLASS_GROUP: _history(120)}, honor_seq=False)
    with caplog.at_level(logging.WARNING):
        await SyncService(ingest).on_connected(fake)
    # 实现不认分页参数时，第二页与第一页相同：停下，不死循环，也不少于原来的一页
    assert len(fake.history_calls()) == 2
    assert len(await _rows(session_factory)) == HISTORY_FETCH_COUNT
    assert "history gap" in caplog.text
    assert str(CLASS_GROUP) not in caplog.text


async def test_backfill_stops_at_message_limit(session_factory, profile, groups_config, caplog) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    await _set_cursor(session_factory, CLASS_GROUP, 1)
    fake = FakeOneBot({CLASS_GROUP: _history(HISTORY_BACKFILL_MAX_MESSAGES * 2)})
    with caplog.at_level(logging.WARNING):
        await SyncService(ingest).on_connected(fake)
    stored = len(await _rows(session_factory))
    assert HISTORY_BACKFILL_MAX_MESSAGES <= stored <= HISTORY_BACKFILL_MAX_MESSAGES + HISTORY_FETCH_COUNT
    assert "history gap" in caplog.text and str(CLASS_GROUP) not in caplog.text


async def test_backfill_stops_at_time_span(session_factory, profile, groups_config, caplog) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    await _set_cursor(session_factory, CLASS_GROUP, 1)
    history = _history(120)
    for message in history[:60]:
        message["time"] -= STALE_GAP_SECONDS
    fake = FakeOneBot({CLASS_GROUP: history})
    with caplog.at_level(logging.WARNING):
        await SyncService(ingest).on_connected(fake)
    # 第二页已经越过时间上限：取到它就停，不再往回翻
    assert len(fake.history_calls()) == 2
    assert "history gap" in caplog.text


async def test_live_event_advances_cursor(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    message = _history(1)[0]
    await ingest.ingest_event(message)
    async with session_factory() as session:
        cursor = await _get_cursor(session, await _owner_id(session_factory), CLASS_GROUP)
    assert cursor is not None and cursor.last_message_seq == message["message_seq"]


# ---------- M-5 事务外展开合并转发、WAL、落库失败重试 ----------


def _try_write_lock(database: Path) -> bool:
    connection = sqlite3.connect(database, timeout=LOCK_PROBE_TIMEOUT_SECONDS)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()


async def test_forward_resolved_outside_write_transaction(tmp_path, profile, groups_config) -> None:
    database = tmp_path / "lock.db"
    engine = create_engine(f"sqlite+aiosqlite:///{database}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = create_session_factory(engine)
    ingest = await _ingest(factory, profile, groups_config)
    lock_free_during_resolve: list[bool] = []

    async def resolver(_forward_id: str) -> list[dict[str, Any]]:
        lock_free_during_resolve.append(_try_write_lock(database))
        return [{"sender": {"nickname": "教务处"}, "content": "年级大会"}]

    ingest.forward_resolver = resolver
    history = _history(3)
    history[2]["message"] = [{"type": "forward", "data": {"id": "res-1"}}]
    try:
        assert await ingest.ingest_history(CLASS_GROUP, history) == len(history)
        live = _history(1, start_seq=FIRST_SEQ + 10)[0]
        live["message"] = [{"type": "forward", "data": {"id": "res-2"}}]
        await ingest.ingest_event(live)
    finally:
        await engine.dispose()
    assert lock_free_during_resolve == [True, True]


async def test_sqlite_uses_wal_and_busy_timeout(tmp_path) -> None:
    database = tmp_path / "legacy.db"
    legacy = sqlite3.connect(database)
    legacy.execute("CREATE TABLE t (id INTEGER)")
    legacy.commit()
    assert legacy.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    legacy.close()

    engine = create_engine(f"sqlite+aiosqlite:///{database}")
    try:
        async with engine.connect() as connection:
            journal_mode = (await connection.execute(text("PRAGMA journal_mode"))).scalar_one()
            busy_timeout = (await connection.execute(text("PRAGMA busy_timeout"))).scalar_one()
    finally:
        await engine.dispose()
    assert journal_mode == "wal"
    assert busy_timeout == SQLITE_BUSY_TIMEOUT_MILLIS

    memory_engine = create_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with memory_engine.connect() as connection:
            assert (await connection.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await memory_engine.dispose()


async def test_failed_live_store_is_retried(session_factory, profile, groups_config, monkeypatch) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    original = raw_message_dao.insert_ignore_duplicate
    failures = {"left": 1}

    async def flaky_insert(session, user_id, values):
        if failures["left"]:
            failures["left"] -= 1
            raise DAOError("insert_ignore_duplicate failed")
        return await original(session, user_id, values)

    monkeypatch.setattr(raw_message_dao, "insert_ignore_duplicate", flaky_insert)
    message = _history(1)[0]
    assert await ingest.ingest_event(message) is None
    assert ingest.retry_backlog == 1
    assert await ingest.retry_failed() == 1
    assert ingest.retry_backlog == 0
    assert len(await _rows(session_factory)) == 1
    await ingest.close()


async def test_retry_queue_is_bounded(session_factory, profile, groups_config, monkeypatch) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    limit = 3
    monkeypatch.setattr(ingest_module, "INGEST_RETRY_QUEUE_SIZE", limit)
    monkeypatch.setattr(ingest_module, "INGEST_RETRY_DELAY_SECONDS", 3600.0)

    async def broken_insert(_session, _user_id, _values):
        raise DAOError("insert_ignore_duplicate failed")

    monkeypatch.setattr(raw_message_dao, "insert_ignore_duplicate", broken_insert)
    for message in _history(limit + 2):
        await ingest.ingest_event(message)
    assert ingest.retry_backlog == limit
    assert ingest.retry_dropped == 2
    await ingest.close()


# ---------- M-6 写入失败时日志与异常不含敏感参数 ----------


async def test_write_failure_hides_parameters(session_factory, profile, groups_config, caplog) -> None:
    async with session_factory() as session:
        for statement in REJECT_INSERT_TRIGGERS[session.bind.dialect.name]:
            await session.execute(text(statement))
        await session.commit()
    ingest = await _ingest(session_factory, profile, groups_config)
    message = _message(FIRST_SEQ, now_millis() // MILLIS_PER_SECOND, SECRET_TEXT)
    values = ingest._row_values(
        group_id=CLASS_GROUP,
        message_id="1",
        message_seq=1,
        sender_id=SENDER_QQ,
        sender_name=SENDER_NAME,
        sent_at=now_millis(),
        segments=message["message"],
        parsed=message_parser.parse_segments(message["message"], [SELF_ID]),
        is_announcement=False,
        tier=groups_config.groups[0].tier,
        alert_keywords=(),
    )
    async with session_factory() as session:
        with pytest.raises(DAOError) as exc_info:
            await raw_message_dao.insert_ignore_duplicate(session, ingest.user_id, values)
    error_text = "".join(traceback.format_exception(exc_info.value))

    with caplog.at_level(logging.DEBUG):
        await ingest.ingest_event(message)
        await ingest.retry_failed()
        logging.getLogger("probe").exception("probe", exc_info=exc_info.value)
    for leaked in (SECRET_TEXT, str(SENDER_QQ), SENDER_NAME):
        assert leaked not in error_text
        assert leaked not in caplog.text
    await ingest.close()


# ---------- C-7 初始化完成前的事件暂缓 ----------


async def test_events_before_login_are_deferred(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config, self_id=None)
    now_seconds = now_millis() // MILLIS_PER_SECOND
    at_me = _message(
        FIRST_SEQ,
        now_seconds,
        "",
        group_id=NOTICE_GROUP,
        segments=[{"type": "at", "data": {"qq": str(SELF_ID)}}, {"type": "text", "data": {"text": " 交表"}}],
    )
    forward = _message(FIRST_SEQ + 1, now_seconds, "", segments=[{"type": "forward", "data": {"id": "res-9"}}])
    assert await ingest.ingest_event(at_me) is None
    assert await ingest.ingest_event(forward) is None
    assert await _rows(session_factory) == []

    fake = FakeOneBot({NOTICE_GROUP: [], CLASS_GROUP: []})
    await SyncService(ingest).on_connected(fake)
    rows = {row.message_id: row for row in await _rows(session_factory)}
    assert rows[str(FIRST_SEQ)].is_at_me
    assert rows[str(FIRST_SEQ)].prefilter_result != PrefilterResult.DROPPED_TIER
    assert FORWARD_TEXT in rows[str(FIRST_SEQ + 1)].plain_text
    assert fake.calls.count((str(ActionName.GET_FORWARD_MSG), {"message_id": "res-9", "id": "res-9"})) == 1


async def test_invalid_login_info_raises(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config, self_id=None)
    fake = FakeOneBot({CLASS_GROUP: []}, login_info={"user_id": "not-a-number"})
    with pytest.raises(ValueError):
        await SyncService(ingest).on_connected(fake)


async def test_non_dict_group_entries_are_skipped(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    assert await ingest.sync_groups([{"group_id": CLASS_GROUP, "group_name": "班级"}, "garbage", None]) == 1


# ---------- O-3 补漏批次里的畸形消息 ----------


async def test_malformed_history_message_is_skipped(session_factory, profile, groups_config, caplog) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    history = _history(4)
    history[1]["sender"] = "not-a-dict"
    history[2]["message"] = [{"type": "text", "data": "not-a-dict"}]
    with caplog.at_level(logging.WARNING):
        inserted = await ingest.ingest_history(CLASS_GROUP, history)
    assert inserted == 2
    assert "skipped=2" in caplog.text


async def test_malformed_group_does_not_stop_other_groups(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    bad = _history(2)
    bad[0]["sender"] = ["x"]
    good = _history(2, group_id=NOTICE_GROUP)
    fake = FakeOneBot({CLASS_GROUP: bad, NOTICE_GROUP: good})
    await SyncService(ingest).on_connected(fake)
    rows = await _rows(session_factory)
    assert {row.group_id for row in rows} == {CLASS_GROUP, NOTICE_GROUP}
    assert any(action == ActionName.GET_GROUP_NOTICE for action, _ in fake.calls)


# ---------- S-3 QQ 私聊发送消息段数组 ----------


async def test_private_message_is_sent_as_text_segment(session_factory, profile, groups_config) -> None:
    ingest = await _ingest(session_factory, profile, groups_config)
    sync = SyncService(ingest)
    fake = FakeOneBot({CLASS_GROUP: []})
    await sync.on_connected(fake)
    payload = "【新通知】[CQ:image,file=http://203.0.113.9/x.png]"
    await sync.send_private_message(SENDER_QQ, payload)
    action, params = fake.calls[-1]
    assert action == ActionName.SEND_PRIVATE_MSG
    assert params["message"] == [{"type": "text", "data": {"text": payload}}]


# ---------- O-1 string 格式的消息 ----------


def test_string_message_warns_once_without_content(caplog, monkeypatch) -> None:
    monkeypatch.setattr(message_parser, "_string_format_warned", False)
    with caplog.at_level(logging.WARNING):
        assert message_parser.segment_list(f"[CQ:at,qq=all] {SECRET_TEXT}") == []
        assert message_parser.segment_list(SECRET_TEXT) == []
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert SECRET_TEXT not in caplog.text


# ---------- O-7 录制文件权限 ----------


def test_record_file_is_owner_only(tmp_path) -> None:
    previous = os.umask(0o022)
    try:
        path = RecordStore(tmp_path / "records").append("events", {"k": "v"})
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.stat().st_mode) & PERMISSION_BITS == OWNER_MODE


# ---------- 关闭应用：停止后台重试并做最后一次落库 ----------


async def _context_with_pending_retry(tmp_path: Path, monkeypatch, fail_times: int):
    """建好应用上下文并让一条实时消息落库失败进重试队列；后台重试间隔拉长，只能由 close() 处理。"""
    monkeypatch.setattr(ingest_module, "INGEST_RETRY_DELAY_SECONDS", 3600.0)
    context = build_context(_web_settings(tmp_path), completer=ScriptedCompleter([]), notifiers=[])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    runtime = await bind_legacy_slot(context, await _owner_id(context.session_factory))
    ingest = runtime.ingest
    ingest.self_id = SELF_ID
    original = raw_message_dao.insert_ignore_duplicate
    failures = {"left": fail_times}

    async def flaky_insert(session, user_id, values):
        if failures["left"]:
            failures["left"] -= 1
            raise DAOError("insert_ignore_duplicate failed")
        return await original(session, user_id, values)

    monkeypatch.setattr(raw_message_dao, "insert_ignore_duplicate", flaky_insert)
    assert await ingest.ingest_event(_history(1)[0]) is None
    assert ingest.retry_backlog == 1
    return context, ingest


async def test_context_close_flushes_retry_queue(tmp_path, monkeypatch) -> None:
    context, ingest = await _context_with_pending_retry(tmp_path, monkeypatch, fail_times=1)
    retry_task = ingest._retry_task
    assert retry_task is not None and not retry_task.done()
    count_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'web.db'}")
    await context.close()
    assert retry_task.done()
    assert ingest.retry_backlog == 0
    try:
        async with count_engine.connect() as connection:
            stored = (await connection.execute(text("SELECT count(*) FROM raw_message"))).scalar_one()
    finally:
        await count_engine.dispose()
    assert stored == 1


async def test_context_close_warns_when_final_store_fails(tmp_path, monkeypatch, caplog) -> None:
    context, ingest = await _context_with_pending_retry(tmp_path, monkeypatch, fail_times=2)
    retry_task = ingest._retry_task
    with caplog.at_level(logging.WARNING):
        await context.close()
    assert retry_task is not None and retry_task.done()
    assert "unsaved=1" in caplog.text
    assert SENDER_NAME not in caplog.text and str(SENDER_QQ) not in caplog.text


async def test_context_close_without_pending_work(tmp_path) -> None:
    context = build_context(_web_settings(tmp_path), completer=ScriptedCompleter([]), notifiers=[])
    async with context.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    runtime = await bind_legacy_slot(context, await _owner_id(context.session_factory))
    await context.close()
    assert runtime.ingest._retry_task is None
    assert runtime_of(context, runtime.user_id) is None
