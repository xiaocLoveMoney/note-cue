"""离线评测：用真实 DeepSeek 跑评测集，输出召回率、准确率与估算费用。

运行：``python -m note_cue.tools.run_eval --profile config/profile.example.yaml``
"""

import argparse
import asyncio
import json
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

from note_cue.clock import day_key, now_millis
from note_cue.config import Settings
from note_cue.config_loader import load_profile
from note_cue.consts.llm_consts import MICRO_USD_PER_USD
from note_cue.dao import llm_usage_dao
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.dao.migration import upgrade_to_head
from note_cue.manager.llm_client import LlmClient, LlmConfig
from note_cue.manager.secret_box import SecretBox
from note_cue.model.orm import Base
from note_cue.model.schemas import Candidate
from note_cue.service.classify_service import ClassifyService
from note_cue.service.settings_service import SettingsService

logger = logging.getLogger(__name__)

DEFAULT_CASES_PATH = Path("tests/eval/cases.jsonl")
DEFAULT_PROFILE_PATH = Path("config/profile.example.yaml")
EVAL_SENDER_ID = 0
EVAL_GROUP_ID = 0
EXIT_MISSING_KEY = "未配置模型 API Key（看板「设置」页或 .env 的 DEEPSEEK_API_KEY），无法运行评测"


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


async def load_llm_config(settings: Settings) -> LlmConfig:
    """读取与主程序相同的模型配置：看板上保存的值优先，否则用环境变量。"""
    await upgrade_to_head(settings.database_url)
    engine = create_engine(settings.database_url)
    try:
        box = SecretBox(settings.session_secret.get_secret_value())
        return await SettingsService(create_session_factory(engine), settings, box).get_llm_config()
    finally:
        await engine.dispose()


async def main(argv: list[str] | None = None) -> int:
    """评测入口，返回进程退出码。"""
    args = parse_args(argv)
    settings = Settings()
    llm_config = await load_llm_config(settings)
    if not llm_config.api_key:
        logger.error(EXIT_MISSING_KEY)
        return 1
    cases = [json.loads(line) for line in args.cases.read_text(encoding="utf-8").splitlines() if line.strip()]
    profile = load_profile(args.profile)
    client = LlmClient(llm_config.api_key, llm_config.base_url, llm_config.model)
    counts = EvalCounts()
    with tempfile.TemporaryDirectory() as tmp:
        engine = create_engine(f"sqlite+aiosqlite:///{Path(tmp) / 'eval.db'}")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        session_factory = create_session_factory(engine)
        service = ClassifyService(session_factory, client, profile, settings.llm_daily_budget_usd, settings.tz)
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
            outcome = await service.classify(candidate)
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
            usage = await llm_usage_dao.summarize_day(session, day_key(now_millis(), settings.tz))
        await engine.dispose()
    await client.close()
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


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(asyncio.run(main()))
