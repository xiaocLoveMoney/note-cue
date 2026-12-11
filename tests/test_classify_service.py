import json
from decimal import Decimal
from zoneinfo import ZoneInfo

from note_cue.clock import day_key, now_millis
from note_cue.dao import llm_usage_dao
from note_cue.model.orm import Feedback, NoticeItem
from note_cue.model.schemas import Candidate
from note_cue.service.classify_service import (
    FAILURE_BUDGET_EXCEEDED,
    FAILURE_INVALID_OUTPUT,
    FAILURE_REQUEST,
    ClassifyService,
    estimate_cost_micro_usd,
)
from tests.fakes import DEFAULT_JUDGEMENT, LlmError, ScriptedCompleter, completion

TZ = ZoneInfo("Asia/Shanghai")
VALID = json.dumps(DEFAULT_JUDGEMENT, ensure_ascii=False)


def _candidate(text="周三下午2点开班会，联系13812345678") -> Candidate:
    now = now_millis()
    return Candidate(
        group_id=1,
        sender_id=2,
        raw_message_ids=[1],
        text=text,
        first_sent_at=now,
        last_sent_at=now,
        is_direct=True,
        is_at_me=False,
        group_note="班级群",
    )


def _service(session_factory, profile, completer, budget="1") -> ClassifyService:
    return ClassifyService(session_factory, completer, profile, Decimal(budget), TZ)


async def test_blank_then_valid_retries(session_factory, profile) -> None:
    completer = ScriptedCompleter(["   ", "{not json", VALID])
    outcome = await _service(session_factory, profile, completer).classify(_candidate())
    assert outcome.judgement is not None and outcome.judgement.title == "班会"
    assert len(completer.calls) == 3
    system_prompt, user_prompt = completer.calls[0]
    assert "json" in system_prompt and "软件工程 3 班" in system_prompt
    assert "奖学金" not in system_prompt  # 直通关键词不发给模型
    assert "13812345678" not in user_prompt and "1**********" in user_prompt


async def test_invalid_output_degrades(session_factory, profile) -> None:
    bad = json.dumps({**DEFAULT_JUDGEMENT, "confidence": 3})
    outcome = await _service(session_factory, profile, ScriptedCompleter([bad])).classify(_candidate())
    assert outcome.judgement is None and outcome.failure_reason == FAILURE_INVALID_OUTPUT


async def test_request_error_degrades(session_factory, profile) -> None:
    completer = ScriptedCompleter([LlmError("down")])
    outcome = await _service(session_factory, profile, completer).classify(_candidate())
    assert outcome.failure_reason == FAILURE_REQUEST


async def test_budget_circuit_breaker(session_factory, profile) -> None:
    completer = ScriptedCompleter([VALID])
    service = _service(session_factory, profile, completer, budget="0.0001")
    assert (await service.classify(_candidate())).judgement is not None
    async with session_factory() as session:
        summary = await llm_usage_dao.summarize_day(session, day_key(now_millis(), TZ))
    assert summary.calls == 1 and summary.cost_micro_usd > 0
    outcome = await service.classify(_candidate())
    assert outcome.failure_reason == FAILURE_BUDGET_EXCEEDED and len(completer.calls) == 1


async def test_feedback_becomes_few_shot(session_factory, profile) -> None:
    async with session_factory() as session:
        now = now_millis()
        item = NoticeItem(
            title="招新",
            category="other",
            urgency="board_only",
            fingerprint="f",
            group_id=1,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add(item)
        await session.flush()
        session.add(
            Feedback(
                item_id=item.id,
                verdict="irrelevant",
                source_text="篮球社招新",
                expected={"is_relevant": False},
                gmt_create=now_millis(),
            )
        )
        await session.commit()
    completer = ScriptedCompleter([VALID])
    await _service(session_factory, profile, completer).classify(_candidate())
    assert "篮球社招新" in completer.calls[0][0]


def test_cost_estimate() -> None:
    # 100*0.006 + 200*0.3 + 50*1.2 = 120.6 美元/百万 -> 120.6 微美元，向上取整
    assert estimate_cost_micro_usd(completion("")) == 121
