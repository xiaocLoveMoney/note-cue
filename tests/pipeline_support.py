"""流水线测试（P）共用的组装工具：按用户写画像与群分级、构造按用户的服务。

原来画像与 ``groups.yaml`` 在构造服务时传入；多用户后画像在 ``user_profile``、群分级在 ``group_info``，
这里把测试夹具里的 ``ProfileConfig`` / ``GroupsConfig`` 写进库，让旧测试的写法基本不变。
"""

from collections.abc import Awaitable, Callable
from decimal import Decimal
from zoneinfo import ZoneInfo

from note_cue.clock import now_millis
from note_cue.dao import group_dao, profile_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llm_client import CompleterFactory, JsonCompleter, SharedCompleterFactory
from note_cue.model.schemas import GroupsConfig, ProfileConfig
from note_cue.service.classify_service import ClassifyService
from note_cue.service.ingest_service import IngestService
from note_cue.service.profile_service import ProfileService

TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_BUDGET_USD = "1"


def fixed_budget(value: str = DEFAULT_BUDGET_USD) -> Callable[[int], Awaitable[Decimal]]:
    """所有用户同一个每日费用上限。"""

    async def provider(_user_id: int) -> Decimal:
        return Decimal(value)

    return provider


async def save_profile(session_factory: SessionFactory, user_id: int, profile: ProfileConfig) -> None:
    """把画像写成该用户的 ``user_profile``。"""
    async with session_factory() as session:
        await profile_dao.upsert_profile(session, user_id, profile, now_millis())
        await session.commit()


async def seed_groups(session_factory: SessionFactory, user_id: int, groups_config: GroupsConfig) -> None:
    """把群分级配置写成该用户的 ``group_info``（取代原来的 ``apply_config_rules``）。"""
    now = now_millis()
    async with session_factory() as session:
        for rule in groups_config.groups:
            await group_dao.insert_if_absent(
                session, user_id, rule.group_id, name="", note=rule.note, tier=rule.tier, now=now
            )
        await session.commit()


async def make_ingest(
    session_factory: SessionFactory,
    user_id: int,
    profile: ProfileConfig,
    groups_config: GroupsConfig,
    window_millis: int = 0,
) -> IngestService:
    """写好该用户的画像与群分级，返回为他构造的接入服务。"""
    await save_profile(session_factory, user_id, profile)
    await seed_groups(session_factory, user_id, groups_config)
    return IngestService(session_factory, user_id, ProfileService(session_factory), window_millis)


def make_classify(
    session_factory: SessionFactory,
    completer: JsonCompleter | CompleterFactory,
    budget: str | Callable[[int], Awaitable[Decimal]] = DEFAULT_BUDGET_USD,
    tz: ZoneInfo = TZ,
) -> ClassifyService:
    """构造判断服务：单个假客户端自动包成所有用户共用的工厂。"""
    completers = completer if hasattr(completer, "for_user") else SharedCompleterFactory(completer)
    budget_provider = fixed_budget(budget) if isinstance(budget, str) else budget
    return ClassifyService(session_factory, completers, ProfileService(session_factory), tz, budget_provider)
