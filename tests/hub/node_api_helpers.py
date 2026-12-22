"""节点接口测试共用：合法的上报内容、登记一步到位、推荐服务的替身。"""

import json
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.auth_consts import UserStatus
from note_cue.model.account_orm import AppUser
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.node_consts import NodeArch
from note_cue_hub.model.node_schemas import RegisterForm
from note_cue_hub.model.orm import Node, Release
from note_cue_hub.service.account_hooks import HubAccountHooks


def report_body(**overrides: Any) -> dict[str, Any]:
    """一份合法的上报内容，``overrides`` 覆盖或增加顶层字段。"""
    return {
        "protocol": 1,
        "arch": "amd64",
        "version": "v1.3.0",
        "sequence": 6,
        "highest_sequence": 7,
        "update_policy": "manual",
        "is_healthy": True,
        "slots_total": 3,
        "slots_used": 1,
        "last_update": None,
        **overrides,
    }


def report_json(**overrides: Any) -> bytes:
    """``report_body`` 编码后的正文。"""
    return json.dumps(report_body(**overrides)).encode("utf-8")


async def enroll(context: HubContext, user_id: int, public_id: str) -> str:
    """生成安装令牌并登记，返回节点令牌明文。"""
    issued = await context.node_enroll.issue_token(user_id, public_id)
    return await context.node_enroll.register(register_form(issued.plain))


def register_form(token: str) -> RegisterForm:
    """合法的登记请求。"""
    return RegisterForm(token=token, arch=NodeArch.ARM64)


async def load_node(context: HubContext, node_id: int) -> Node:
    """重新读出节点。"""
    async with context.session_factory() as session:
        node = await session.get(Node, node_id)
    assert node is not None
    return node


async def disable_user(context: HubContext, user_id: int) -> None:
    """与 ``UserAdminService`` 相同的顺序：先改状态，再在同一事务里撤下节点令牌。"""
    async with context.session_factory() as session:
        await session.execute(update(AppUser).where(AppUser.id == user_id).values(status=UserStatus.DISABLED))
        await HubAccountHooks().on_user_disabling(session, user_id)
        await session.commit()


class StubRecommender:
    """推荐服务的替身：返回预设的版本，并像真的那样在节点上记下推荐过什么。"""

    def __init__(self) -> None:
        self.release: Release | None = None
        self.seen_versions: list[str] = []

    async def recommend_for(self, _session: AsyncSession, node: Node, now: int) -> Release | None:
        """返回 ``release``。"""
        self.seen_versions.append(node.version)
        if self.release is not None:
            node.offered_sequence = self.release.sequence
            node.offered_at = now
        return self.release
