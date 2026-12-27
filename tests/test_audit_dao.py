"""审计日志的数据访问：只取最近几条。"""

import pytest
from sqlalchemy import event

from note_cue.consts.auth_consts import AuditAction
from note_cue.dao import audit_dao
from note_cue.dao.audit_dao import MAX_RECENT_LOGS_LIMIT
from note_cue.dao.database import SessionFactory
from note_cue.model.account_orm import AuditLog

EARLIER = 1_700_000_000_000
LATER = 1_700_000_100_000


async def save_logs(session_factory: SessionFactory, *logs: tuple[str, int]) -> None:
    """按顺序写入（操作者, 时间）。"""
    async with session_factory() as session:
        for actor_name, created in logs:
            row = AuditLog(
                action=AuditAction.LOGIN_SUCCESS.value,
                actor_name=actor_name,
                target_name="",
                detail={},
                client_ip="",
                gmt_create=created,
            )
            await audit_dao.insert_log(session, row)
            await session.flush()
        await session.commit()


async def test_list_recent_is_newest_first_and_bounded(session_factory: SessionFactory) -> None:
    async with session_factory() as session:
        assert await audit_dao.list_recent(session, 1) == []
    # 时间相同的后写入的在前
    await save_logs(session_factory, ("late", LATER), ("early", EARLIER), ("late_again", LATER))
    async with session_factory() as session:
        logs = await audit_dao.list_recent(session, MAX_RECENT_LOGS_LIMIT)
        assert [log.actor_name for log in logs] == ["late_again", "late", "early"]
        assert [log.actor_name for log in await audit_dao.list_recent(session, 2)] == ["late_again", "late"]


async def test_list_recent_does_not_count_the_table(session_factory: SessionFactory) -> None:
    statements: list[str] = []

    def remember(_conn, _cursor, statement: str, *_args: object) -> None:
        statements.append(statement.lower())

    async with session_factory() as session:
        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", remember)
        try:
            await audit_dao.list_recent(session, 1)
        finally:
            event.remove(engine, "before_cursor_execute", remember)
    queries = [statement for statement in statements if "audit_log" in statement]
    assert len(queries) == 1 and "count(" not in queries[0]


@pytest.mark.parametrize("limit", [-1, 0, MAX_RECENT_LOGS_LIMIT + 1])
async def test_list_recent_rejects_limits_out_of_range(session_factory: SessionFactory, limit: int) -> None:
    async with session_factory() as session:
        with pytest.raises(ValueError, match="limit"):
            await audit_dao.list_recent(session, limit)
