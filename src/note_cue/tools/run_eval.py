"""离线评测：用真实 DeepSeek 跑评测集，输出召回率、准确率与估算费用。

运行：``python -m note_cue.tools.run_eval --profile config/profile.example.yaml``
"""

import argparse
import asyncio
import json
import logging
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.clock import day_key, now_millis
from note_cue.config import Settings
from note_cue.config_loader import load_profile
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.llm_consts import MICRO_USD_PER_USD
from note_cue.dao import llm_usage_dao, profile_dao, user_dao
from note_cue.dao.database import SessionFactory, create_engine, create_session_factory
from note_cue.dao.migration import upgrade_to_head
from note_cue.manager.egress import EgressPolicy, UserHttpClients
from note_cue.manager.llm_client import LlmConfig, UserLlmClients
from note_cue.manager.secret_box import SecretBox
from note_cue.model.orm import AppUser, Base
from note_cue.model.schemas import Candidate, ProfileConfig
from note_cue.service.classify_service import ClassifyService
from note_cue.service.profile_service import ProfileService
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.user_settings_service import UserSettingsService

logger = logging.getLogger(__name__)

DEFAULT_CASES_PATH = Path("tests/eval/cases.jsonl")
DEFAULT_PROFILE_PATH = Path("config/profile.example.yaml")
EVAL_SENDER_ID = 0
EVAL_GROUP_ID = 0
EXIT_MISSING_KEY = "未配置模型 API Key（owner 的看板「设置」页或 .env 的 DEEPSEEK_API_KEY），无法运行评测"
EXIT_MISSING_OWNER = "数据库里没有 owner 账号，先启动一次主程序完成初始化"
EVAL_USERNAME = "eval"
EVAL_EMAIL = "eval@localhost.invalid"
"""评测临时库里的用户：用量、画像都挂在它名下；评测库用完即删。"""


@dataclass(slots=True)
class EvalCounts:
    """混淆矩阵计数。"""

    true_positive: int = 0
    false_positive: int = 0
    false_negative: int = 0
    true_negative: int = 0
    failed: int = 0

    def record(self, expected: bool, predicted: bool | None) -> None:
        """记录一条结果；predicted 为 None 表示模型失败（按「进看板待确认」计为判相关）。"""
        if predicted is None:
            self.failed += 1
            predicted = True
        if expected and predicted:
            self.true_positive += 1
        elif expected:
            self.false_negative += 1
        elif predicted:
            self.false_positive += 1
        else:
            self.true_negative += 1

    @property
    def recall(self) -> float:
        """召回率。"""
        positives = self.true_positive + self.false_negative
        return self.true_positive / positives if positives else 0.0

    @property
    def precision(self) -> float:
        """准确率（精确率）。"""
        predicted = self.true_positive + self.false_positive
        return self.true_positive / predicted if predicted else 0.0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="用 DeepSeek 跑评测集")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_PATH)
    return parser.parse_args(argv)


async def _create_eval_user(session_factory: SessionFactory, profile: ProfileConfig) -> int:
    """在评测临时库里建一个用户并写入画像，返回它的 id。"""
    now = now_millis()
    async with session_factory() as session:
        user = await user_dao.insert_user(
            session,
            AppUser(
                username=EVAL_USERNAME,
                email=EVAL_EMAIL,
                role=Role.OWNER,
                status=UserStatus.ACTIVE,
                gmt_create=now,
                gmt_modified=now,
            ),
        )
        await profile_dao.upsert_profile(session, user.id, profile, now)
        await session.commit()
        return user.id


async def main(argv: list[str] | None = None) -> int:
    """评测入口，返回进程退出码。

    模型配置与出口代理用主库里 owner 的设置（看板上保存的值优先，否则环境变量）；
    用量与画像写在临时库里，不污染主库。
    """
    args = parse_args(argv)
    settings = Settings()
    cases = [json.loads(line) for line in args.cases.read_text(encoding="utf-8").splitlines() if line.strip()]
    profile = load_profile(args.profile)
    await upgrade_to_head(settings.database_url)
    main_engine = create_engine(settings.database_url)
    main_sessions = create_session_factory(main_engine)
    box = SecretBox(settings.session_secret.get_secret_value())
    egress = EgressPolicy()
    user_settings = UserSettingsService(
        main_sessions, settings, box, SystemSettingsService(main_sessions, settings, box), egress
    )
    http_clients = UserHttpClients(user_settings.get_egress_profile, egress)
    try:
        async with main_sessions() as session:
            owner = await user_dao.get_owner(session)
        if owner is None:
            logger.error(EXIT_MISSING_OWNER)
            return 1
        owner_id = owner.id
        if not (await user_settings.get_llm_config(owner_id)).api_key:
            logger.error(EXIT_MISSING_KEY)
            return 1
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine(f"sqlite+aiosqlite:///{Path(tmp) / 'eval.db'}")
            try:
                counts, usage = await _run_cases(
                    engine, settings, cases, profile, user_settings, http_clients, egress, owner_id
                )
            finally:
                await engine.dispose()
    finally:
        await http_clients.aclose()
        await main_engine.dispose()
    logger.info(
        "cases=%d recall=%.2f precision=%.2f failed=%d calls=%d cache_hit_tokens=%d cost_usd=%.4f per_case_usd=%.5f",
        len(cases),
        counts.recall,
        counts.precision,
        counts.failed,
        usage.calls,
        usage.cache_hit_tokens,
        usage.cost_micro_usd / MICRO_USD_PER_USD,
        usage.cost_micro_usd / MICRO_USD_PER_USD / max(len(cases), 1),
    )
    return 0


async def _run_cases(
    engine: AsyncEngine,
    settings: Settings,
    cases: list[dict[str, Any]],
    profile: ProfileConfig,
    user_settings: UserSettingsService,
    http_clients: UserHttpClients,
    egress: EgressPolicy,
    owner_id: int,
) -> tuple[EvalCounts, llm_usage_dao.UsageSummary]:
    """在临时库上逐条判断评测用例，返回混淆矩阵与用量。"""
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    session_factory = create_session_factory(engine)
    eval_user_id = await _create_eval_user(session_factory, profile)

    async def owner_config(_: int) -> LlmConfig:
        return await user_settings.get_llm_config(owner_id)

    async def owner_trusted(_: int) -> bool:
        return True

    async def eval_budget(_: int) -> Decimal:
        return settings.llm_daily_budget_usd

    async def owner_http_client(_: int) -> httpx.AsyncClient:
        return await http_clients.for_user(owner_id)

    completers = UserLlmClients(owner_config, owner_http_client, egress, owner_trusted)
    service = ClassifyService(session_factory, completers, ProfileService(session_factory), settings.tz, eval_budget)
    counts = EvalCounts()
    for case in cases:
        now = now_millis()
        candidate = Candidate(
            group_id=EVAL_GROUP_ID,
            sender_id=EVAL_SENDER_ID,
            raw_message_ids=[],
            text=case["text"],
            first_sent_at=now,
            last_sent_at=now,
            is_direct=case["is_direct"],
            is_at_me=case["is_at_me"],
            group_note=case["group_note"],
        )
        outcome = await service.classify(eval_user_id, candidate)
        predicted = outcome.judgement.is_relevant if outcome.judgement else None
        counts.record(case["expected_relevant"], predicted)
        mark = "OK " if predicted == case["expected_relevant"] else "ERR"
        title = outcome.judgement.title if outcome.judgement else outcome.failure_reason
        logger.info(
            "%s case=%02d expected=%s predicted=%s title=%s",
            mark,
            case["id"],
            case["expected_relevant"],
            predicted,
            title,
        )
    async with session_factory() as session:
        usage = await llm_usage_dao.summarize_day(session, eval_user_id, day_key(now_millis(), settings.tz))
    return counts, usage


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(asyncio.run(main()))
