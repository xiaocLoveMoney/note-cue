"""安装令牌的发放与登记：一次性、短时有效、轮换与吊销、并发、审计里不留令牌与来源地址。"""

import asyncio
import json
import logging
import secrets

import pytest
from sqlalchemy import select, update

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.manager.password_hasher import token_digest
from note_cue.model.account_orm import AppUser, AuditLog
from note_cue_hub.app_context import HubContext
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.node_consts import (
    INSTALL_COMMAND_MAX_PER_HOUR,
    INSTALL_TOKEN_TTL_MINUTES,
    NODE_TOKEN_BYTES,
    NodeArch,
)
from note_cue_hub.dao import node_token_dao
from note_cue_hub.model.orm import NodeInstallToken
from note_cue_hub.service.node_errors import InstallCommandLimitedError, NodeNotFoundError, NodeTokenInvalidError
from note_cue_release.consts import ARCHITECTURES
from tests.hub.conftest import MakeHubUser, MakeNode
from tests.hub.node_api_helpers import disable_user, load_node, register_form

CONCURRENCY = 8
RACE_ROUNDS = 5


async def install_tokens(context: HubContext, node_id: int) -> list[NodeInstallToken]:
    async with context.session_factory() as session:
        return list(await session.scalars(select(NodeInstallToken).where(NodeInstallToken.node_id == node_id)))


async def audit_logs(context: HubContext, action: HubAuditAction) -> list[AuditLog]:
    async with context.session_factory() as session:
        return list(await session.scalars(select(AuditLog).where(AuditLog.action == action.value)))


def test_node_arch_matches_release_manifest() -> None:
    assert tuple(arch.value for arch in NodeArch) == ARCHITECTURES


async def test_issue_stores_only_digest(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    user = await make_hub_user()
    node = await make_node(user, token_hash=None, registered_at=None)
    before = now_millis()
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    [row] = await install_tokens(hub_context, node.id)
    assert row.token_hash == token_digest(issued.plain)
    assert row.used_at is None
    assert row.expires_at == issued.expires_at >= before + INSTALL_TOKEN_TTL_MINUTES * MILLIS_PER_MINUTE
    [log] = await audit_logs(hub_context, HubAuditAction.NODE_COMMAND_ISSUE)
    assert (log.actor_id, log.target_user_id, log.detail) == (user.id, user.id, {"node": node.public_id})
    assert issued.plain not in caplog.text
    assert issued.plain not in repr(issued)


async def test_issue_for_missing_and_foreign_node_look_the_same(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    other = await make_hub_user(role=Role.ADMIN)
    node = await make_node(other)
    messages = set()
    for public_id in (node.public_id, secrets.token_hex(16)):
        with pytest.raises(NodeNotFoundError) as caught:
            await hub_context.node_enroll.issue_token(user.id, public_id)
        messages.add(str(caught.value))
    assert len(messages) == 1
    assert await install_tokens(hub_context, node.id) == []


async def test_issue_is_limited_per_user(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user, other = await make_hub_user(), await make_hub_user()
    nodes = [await make_node(user), await make_node(user)]
    for index in range(INSTALL_COMMAND_MAX_PER_HOUR):
        await hub_context.node_enroll.issue_token(user.id, nodes[index % len(nodes)].public_id)
    with pytest.raises(InstallCommandLimitedError):
        await hub_context.node_enroll.issue_token(user.id, nodes[0].public_id)
    foreign = await make_node(other)
    assert (await hub_context.node_enroll.issue_token(other.id, foreign.public_id)).plain


async def test_register_swaps_tokens_and_leaves_no_trace(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    user = await make_hub_user()
    node = await make_node(user, token_hash=None, registered_at=None, revoked_at=now_millis())
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    node_token = await hub_context.node_enroll.register(register_form(issued.plain))
    row = await load_node(hub_context, node.id)
    assert row.token_hash == token_digest(node_token)
    assert row.registered_at is not None
    assert row.revoked_at is None
    assert row.arch == NodeArch.ARM64
    [log] = await audit_logs(hub_context, HubAuditAction.NODE_REGISTER)
    assert (log.client_ip, log.actor_id, log.target_user_id) == ("", None, user.id)
    for secret in (issued.plain, node_token, token_digest(issued.plain), token_digest(node_token)):
        assert secret not in caplog.text
        assert secret not in json.dumps(log.detail)
    assert issued.plain not in repr(register_form(issued.plain))


async def test_token_works_once(hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    await hub_context.node_enroll.register(register_form(issued.plain))
    registered = await load_node(hub_context, node.id)
    with pytest.raises(NodeTokenInvalidError):
        await hub_context.node_enroll.register(register_form(issued.plain))
    assert (await load_node(hub_context, node.id)).token_hash == registered.token_hash


async def test_unknown_and_expired_tokens_are_refused(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    async with hub_context.session_factory() as session:
        await session.execute(update(NodeInstallToken).values(expires_at=now_millis()))
        await session.commit()
    for token in (issued.plain, secrets.token_urlsafe(NODE_TOKEN_BYTES)):
        with pytest.raises(NodeTokenInvalidError):
            await hub_context.node_enroll.register(register_form(token))
    assert (await load_node(hub_context, node.id)).token_hash == node.token_hash


async def test_new_token_replaces_unused_one_and_keeps_node_token(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    """轮换中途放弃：只生成了安装令牌，现有的节点令牌不变。"""
    user = await make_hub_user()
    node = await make_node(user)
    sibling = await make_node(user)
    kept = await hub_context.node_enroll.issue_token(user.id, sibling.public_id)
    first = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    second = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    assert (await load_node(hub_context, node.id)).token_hash == node.token_hash
    with pytest.raises(NodeTokenInvalidError):
        await hub_context.node_enroll.register(register_form(first.plain))
    assert await hub_context.node_enroll.register(register_form(second.plain))
    assert await hub_context.node_enroll.register(register_form(kept.plain))


async def test_concurrent_register_has_one_winner(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    results = await asyncio.gather(
        *(hub_context.node_enroll.register(register_form(issued.plain)) for _ in range(CONCURRENCY)),
        return_exceptions=True,
    )
    winners = [result for result in results if isinstance(result, str)]
    assert len(winners) == 1
    assert all(isinstance(result, NodeTokenInvalidError) for result in results if not isinstance(result, str))
    assert (await load_node(hub_context, node.id)).token_hash == token_digest(winners[0])
    assert len(await audit_logs(hub_context, HubAuditAction.NODE_REGISTER)) == 1


async def test_concurrent_issue_leaves_one_usable_token(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    await asyncio.gather(*(hub_context.node_enroll.issue_token(user.id, node.public_id) for _ in range(CONCURRENCY)))
    assert len(await install_tokens(hub_context, node.id)) == 1


async def test_register_failure_rolls_everything_back(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await make_hub_user()
    node = await make_node(user)
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(type(hub_context.audit), "record_in", broken)
        with pytest.raises(RuntimeError):
            await hub_context.node_enroll.register(register_form(issued.plain))
    assert (await load_node(hub_context, node.id)).token_hash == node.token_hash
    assert await hub_context.node_enroll.register(register_form(issued.plain))


@pytest.mark.parametrize("status", [status for status in UserStatus if status != UserStatus.ACTIVE])
async def test_register_needs_active_owner(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode, status: UserStatus
) -> None:
    user = await make_hub_user()
    node = await make_node(user, token_hash=None)
    issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    async with hub_context.session_factory() as session:
        await session.execute(update(AppUser).where(AppUser.id == user.id).values(status=status))
        await session.commit()
    with pytest.raises(NodeTokenInvalidError):
        await hub_context.node_enroll.register(register_form(issued.plain))
    with pytest.raises(NodeNotFoundError):
        await hub_context.node_enroll.issue_token(user.id, node.public_id)
    # 就算绕过前面的加锁检查，消耗语句自己也带着状态条件（SQLite 没有行锁，靠它兜底）
    async with hub_context.session_factory() as session:
        digest = token_digest(issued.plain)
        assert await node_token_dao.consume_install_token(session, digest, now_millis()) is None


async def test_register_racing_with_disable_never_leaves_a_token(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    for _ in range(RACE_ROUNDS):
        user = await make_hub_user()
        node = await make_node(user, token_hash=None)
        issued = await hub_context.node_enroll.issue_token(user.id, node.public_id)
        result, disabled = await asyncio.gather(
            hub_context.node_enroll.register(register_form(issued.plain)),
            disable_user(hub_context, user.id),
            return_exceptions=True,
        )
        assert disabled is None
        assert isinstance(result, str | NodeTokenInvalidError)
        assert (await load_node(hub_context, node.id)).token_hash is None
