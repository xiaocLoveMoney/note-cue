"""节点上报：核对节点令牌，记下状态，返回推荐版本。上报内容不可信，只用于显示与灰度。"""

from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import token_digest
from note_cue_hub.dao import node_token_dao
from note_cue_hub.model.node_schemas import NodeReport
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service.node_enroll_service import RateLimiter
from note_cue_hub.service.node_errors import HeartbeatLimitedError, NodeTokenInvalidError


class ReleaseRecommender(Protocol):
    """决定推荐哪个版本：``ReleaseService`` 满足这个协议。"""

    async def recommend_for(self, session: AsyncSession, node: Node, now: int) -> Release | None:
        """在调用方的事务里算出推荐版本，并记下推荐过什么；不提交。"""
        ...


@dataclass(frozen=True, slots=True)
class Recommendation:
    """推荐给节点的版本。"""

    version: str
    sequence: int


def _node_values(report: NodeReport, now: int) -> dict[str, Any]:
    """上报内容对应的列。节点说没有更新记录时一并清空：重装过的服务器不该留着旧结果。"""
    last = report.last_update
    last_at = None
    if last is not None:
        last_at = node_token_dao.recorded_update_time(last.sequence, last.result.value, last.finished_at, now)
    return {
        "arch": report.arch.value,
        "version": report.version,
        "sequence": report.sequence,
        "highest_sequence": report.highest_sequence,
        "update_policy": report.update_policy.value,
        "is_healthy": report.is_healthy,
        "slots_total": report.slots_total,
        "slots_used": report.slots_used,
        "last_update_sequence": last.sequence if last is not None else None,
        "last_update_result": last.result.value if last is not None else "",
        "last_update_error": str(last.error_code) if last is not None else "",
        "last_update_at": last_at,
        "last_seen_at": now,
        "gmt_modified": now,
    }


class HeartbeatService:
    """节点上报服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, recommender: ReleaseRecommender, limiter: RateLimiter) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            recommender: 推荐版本的服务。
            limiter: 上报频控，按令牌计数（键是摘要）。
        """
        self._session_factory = session_factory
        self._recommender = recommender
        self._limiter = limiter

    async def handle(self, token: str, report: NodeReport) -> Recommendation | None:
        """记下一次上报，返回推荐版本。

        Args:
            token: 节点令牌明文。
            report: 已校验的上报内容。

        Returns:
            推荐安装的版本；没有时返回 None。

        Raises:
            NodeTokenInvalidError: 令牌不存在、已吊销，或主人不是启用状态。
            HeartbeatLimitedError: 这个令牌上报得太频繁，状态没有更新。
            DAOError: 读写库失败。
        """
        now = now_millis()
        digest = token_digest(token)
        async with self._session_factory() as session:
            # 先确认令牌有效再计数：随便编的令牌不占频控的名额，也挤不掉别人的记录
            if not await node_token_dao.has_node_token(session, digest):
                raise NodeTokenInvalidError("node token rejected")
            if not self._limiter.try_acquire(digest):
                raise HeartbeatLimitedError("too many heartbeats")
            node = await node_token_dao.update_by_token(session, digest, _node_values(report, now))
            if node is None:
                raise NodeTokenInvalidError("node token rejected")
            release = await self._recommender.recommend_for(session, node, now)
            recommendation = Recommendation(release.version, release.sequence) if release is not None else None
            await session.commit()
        return recommendation
