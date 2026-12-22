import json
from datetime import datetime
from zoneinfo import ZoneInfo

from note_cue.clock import day_key, now_millis
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao import llm_usage_dao
from note_cue.model.orm import Feedback, NoticeItem
from note_cue.model.schemas import Candidate, DiscussionLine
from note_cue.service.aggregate_service import render_discussion
from note_cue.service.classify_service import (
    FAILURE_BUDGET_EXCEEDED,
    FAILURE_INVALID_OUTPUT,
    FAILURE_REQUEST,
    ClassifyService,
    build_system_prompt,
    build_user_prompt,
    estimate_cost_micro_usd,
)
from tests.fakes import DEFAULT_JUDGEMENT, LlmError, ScriptedCompleter, TestUser, completion
from tests.pipeline_support import make_classify, save_profile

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


async def _service(session_factory, owner: TestUser, profile, completer, budget="1") -> ClassifyService:
    await save_profile(session_factory, owner.id, profile)
    return make_classify(session_factory, completer, budget, TZ)


async def test_blank_then_valid_retries(session_factory, owner_user, profile) -> None:
    completer = ScriptedCompleter(["   ", "{not json", VALID])
    service = await _service(session_factory, owner_user, profile, completer)
    outcome = await service.classify(owner_user.id, _candidate())
    assert outcome.judgement is not None and outcome.judgement.title == "班会"
    assert len(completer.calls) == 3
    system_prompt, user_prompt = completer.calls[0]
    assert "json" in system_prompt and "软件工程 3 班" in system_prompt
    assert "奖学金" not in system_prompt  # 直通关键词不发给模型
    assert "13812345678" not in user_prompt and "1**********" in user_prompt


async def test_invalid_output_degrades(session_factory, owner_user, profile) -> None:
    bad = json.dumps({**DEFAULT_JUDGEMENT, "confidence": 3})
    service = await _service(session_factory, owner_user, profile, ScriptedCompleter([bad]))
    outcome = await service.classify(owner_user.id, _candidate())
    assert outcome.judgement is None and outcome.failure_reason == FAILURE_INVALID_OUTPUT


async def test_request_error_degrades(session_factory, owner_user, profile) -> None:
    completer = ScriptedCompleter([LlmError("down")])
    service = await _service(session_factory, owner_user, profile, completer)
    outcome = await service.classify(owner_user.id, _candidate())
    assert outcome.failure_reason == FAILURE_REQUEST


async def test_budget_circuit_breaker(session_factory, owner_user, profile) -> None:
    completer = ScriptedCompleter([VALID])
    service = await _service(session_factory, owner_user, profile, completer, budget="0.0001")
    assert (await service.classify(owner_user.id, _candidate())).judgement is not None
    async with session_factory() as session:
        summary = await llm_usage_dao.summarize_day(session, owner_user.id, day_key(now_millis(), TZ))
    assert summary.calls == 1 and summary.cost_micro_usd > 0
    outcome = await service.classify(owner_user.id, _candidate())
    assert outcome.failure_reason == FAILURE_BUDGET_EXCEEDED and len(completer.calls) == 1


async def test_feedback_becomes_few_shot(session_factory, owner_user, profile) -> None:
    async with session_factory() as session:
        now = now_millis()
        item = NoticeItem(
            user_id=owner_user.id,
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
                user_id=owner_user.id,
                item_id=item.id,
                verdict="irrelevant",
                source_text="篮球社招新",
                expected={"is_relevant": False},
                gmt_create=now_millis(),
            )
        )
        await session.commit()
    completer = ScriptedCompleter([VALID])
    service = await _service(session_factory, owner_user, profile, completer)
    await service.classify(owner_user.id, _candidate())
    assert "篮球社招新" in completer.calls[0][0]


def test_cost_estimate() -> None:
    # 100*0.006 + 200*0.3 + 50*1.2 = 120.6 美元/百万 -> 120.6 微美元，向上取整
    assert estimate_cost_micro_usd(completion("")) == 121


def _local_millis(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp() * MILLIS_PER_SECOND)


def test_system_prompt_anchors_relative_time_to_sent_at(profile) -> None:
    prompt = build_system_prompt(profile, [])
    assert "一律以「消息发出时间」为基准" in prompt
    assert "「当前时间」只用来判断事情是否已经过去，不作换算基准" in prompt
    assert "日期取消息发出当天" in prompt and "取发出后的下一天" in prompt
    assert "不得凭空编造日期" in prompt
    assert "以该行的发言时间为基准" in prompt and "[月-日 时:分]" in prompt
    assert "结合用户给出的当前时间换算" not in prompt


def test_user_prompt_uses_sent_at_with_weekday_and_dates_cross_day_discussion() -> None:
    sent_at = _local_millis(2026, 12, 18, 20, 30)
    now = _local_millis(2026, 12, 21, 9, 0)
    candidate = Candidate(
        group_id=1,
        sender_id=2,
        raw_message_ids=[1],
        text="明天下午3点开会",
        first_sent_at=sent_at,
        last_sent_at=sent_at,
        is_direct=True,
        is_at_me=False,
        discussion=[
            DiscussionLine(2, "成员A", _local_millis(2026, 12, 18, 21, 5), "几点？"),
            DiscussionLine(3, "小王（发起人）", _local_millis(2026, 12, 19, 9, 5), "改到明天上午"),
        ],
    )
    payload = json.loads(build_user_prompt(candidate, now, TZ))
    assert payload["消息发出时间"] == "2026-12-18 20:30 Friday"
    assert payload["当前时间"] == "2026-12-21 09:00 Monday"
    assert payload["群内讨论"].splitlines() == ["[21:05] 成员A: 几点？", "[12-19 09:05] 小王（发起人）: 改到明天上午"]


def test_discussion_line_in_other_year_carries_full_date() -> None:
    sent_at = _local_millis(2026, 12, 31, 23, 0)
    lines = [DiscussionLine(2, "成员A", _local_millis(2027, 1, 1, 0, 10), "新年快乐")]
    assert render_discussion(lines, sent_at, TZ) == "[2027-01-01 00:10] 成员A: 新年快乐"
