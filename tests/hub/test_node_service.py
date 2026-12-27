"""用户自己的服务器：数量上限、名字、安装命令、断开与删除、审计。"""

import asyncio
import secrets
import shlex

import pytest
from sqlalchemy import func, select, update

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.model.account_orm import AuditLog
from note_cue.service.user_admin_service import Reauth, ReauthFailedError
from note_cue_hub.app_context import HubContext
from note_cue_hub.config import DEFAULT_NODE_IMAGE_PREFIX, DEFAULT_NODE_RELEASE_BASE_URL, DEFAULT_RELEASE_BASE_URL
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.node_consts import INSTALL_COMMAND_MAX_PER_HOUR, MAX_NODE_NAME_LENGTH, MAX_NODES_PER_USER
from note_cue_hub.consts.release_consts import SHA256_HEX_LENGTH, ReleaseState
from note_cue_hub.model.orm import Node, NodeInstallToken, Release
from note_cue_hub.service.node_errors import InstallCommandLimitedError, NodeNotFoundError, NodeTokenInvalidError
from note_cue_hub.service.node_service import (
    HubAddressMissingError,
    NodeLimitError,
    NodeNameCharacterError,
    NodeNameLengthError,
    NodeService,
    ReleaseUnavailableError,
    clean_node_name,
    enroll_command,
    install_command,
)
from note_cue_hub.service.release_address_service import ReleaseAddresses
from note_cue_hub.service.wizard import WizardStep
from tests.fakes import TestUser
from tests.hub.conftest import HUB_PUBLIC_BASE_URL, MakeHubUser, MakeNode
from tests.hub.node_api_helpers import enroll, load_node, register_form

CONCURRENT_CREATES = 8
VERSION = "v1.4.0"
ADDRESS_OPTIONS = (
    " --release-base-url https://notice.xiaoclab.top/releases --image-prefix notice.xiaoclab.top/xiaoclovemoney"
)
"""契约 §7.4 的字面写法，不从代码的常量推导。"""


async def add_release(context: HubContext, sequence: int = 12, state: ReleaseState = ReleaseState.COMPLETED) -> Release:
    now = now_millis()
    release = Release(
        sequence=sequence,
        version=f"v1.{sequence}.0",
        min_sequence=0,
        security_sequence=0,
        install_sha256=secrets.token_hex(SHA256_HEX_LENGTH // 2),
        state=state,
        created_at=now,
        gmt_create=now,
        gmt_modified=now,
    )
    async with context.session_factory() as session:
        session.add(release)
        await session.commit()
    return release


async def audit_actions(context: HubContext) -> list[tuple[str, int | None, dict[str, object]]]:
    async with context.session_factory() as session:
        logs = await session.scalars(select(AuditLog).order_by(AuditLog.id))
        return [(log.action, log.actor_id, log.detail) for log in logs]


async def count_tokens(context: HubContext) -> int:
    async with context.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(NodeInstallToken)) or 0)


def test_clean_node_name() -> None:
    assert clean_node_name("  书房 1 ") == "书房 1"
    assert clean_node_name("字" * MAX_NODE_NAME_LENGTH)
    for raw in ("", "   ", "字" * (MAX_NODE_NAME_LENGTH + 1)):
        with pytest.raises(NodeNameLengthError):
            clean_node_name(raw)
    for raw in ("a\nb", "a\x00b", "a\u202eb"):
        with pytest.raises(NodeNameCharacterError):
            clean_node_name(raw)


async def test_create_writes_defaults_and_audit(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    public_id = await hub_context.nodes.create(user, " 书房 ")
    node = await hub_context.nodes.get_node(user.id, public_id)
    assert (node.name, node.version, node.update_policy, node.is_healthy) == ("书房", "", "manual", False)
    assert (node.token_hash, node.last_seen_at, node.sequence, node.last_update_result) == (None, None, 0, "")
    assert await audit_actions(hub_context) == [(HubAuditAction.NODE_CREATE, user.id, {"node": public_id})]


async def test_limit_is_per_user_and_freed_by_delete(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user, other = await make_hub_user(), await make_hub_user()
    created = [await hub_context.nodes.create(user, f"n{index}") for index in range(MAX_NODES_PER_USER)]
    with pytest.raises(NodeLimitError):
        await hub_context.nodes.create(user, "again")
    await hub_context.nodes.create(other, "mine")
    await hub_context.nodes.delete(user, created[0], Reauth(user.password, ""))
    await hub_context.nodes.create(user, "again")


async def test_concurrent_creates_stay_within_the_limit(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    results = await asyncio.gather(
        *(hub_context.nodes.create(user, f"n{index}") for index in range(CONCURRENT_CREATES)), return_exceptions=True
    )
    assert sum(isinstance(result, str) for result in results) == MAX_NODES_PER_USER
    assert sum(isinstance(result, NodeLimitError) for result in results) == CONCURRENT_CREATES - MAX_NODES_PER_USER
    assert len(await hub_context.nodes.list_nodes(user.id)) == MAX_NODES_PER_USER


async def test_everything_is_scoped_to_the_owner(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    owner, intruder = await make_hub_user(), await make_hub_user()
    node = await make_node(owner, name="书房")
    await add_release(hub_context)
    service = hub_context.nodes
    reauth = Reauth(intruder.password, "")
    for public_id in (node.public_id, secrets.token_hex(16), "not-an-id", "\x00", ""):
        for call in (
            service.get_node(intruder.id, public_id),
            service.get_wizard(intruder.id, public_id),
            service.issue_command(intruder.id, public_id),
            service.rename(intruder, public_id, "mine"),
            service.rename(intruder, public_id, ""),
            service.revoke(intruder, public_id, reauth),
            # 二次验证也不对时，仍然先回答「不存在」
            service.delete(intruder, public_id, Reauth("", "")),
        ):
            with pytest.raises(NodeNotFoundError):
                await call
    kept = await load_node(hub_context, node.id)
    assert (kept.name, kept.token_hash, kept.revoked_at) == ("书房", node.token_hash, None)
    assert await audit_actions(hub_context) == []


async def test_install_command(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    public_id = await hub_context.nodes.create(user, "书房")
    await add_release(hub_context, 11)
    release = await add_release(hub_context, 12)
    await add_release(hub_context, 13, ReleaseState.ROLLING)
    command = await hub_context.nodes.issue_command(user.id, public_id)
    assert command.install == (
        "curl -fsSL https://notice.xiaoclab.top/releases/download/v1.12.0/install.sh -o note-cue-install.sh"
        f' && echo "{release.install_sha256}  note-cue-install.sh" | sha256sum -c -'
        f" && sudo bash note-cue-install.sh {HUB_PUBLIC_BASE_URL}{ADDRESS_OPTIONS}"
    )
    assert command.adopt == f"{command.install} --adopt ~/note-cue"
    assert shlex.split(command.adopt)[-7:] == [
        HUB_PUBLIC_BASE_URL,
        "--release-base-url",
        DEFAULT_NODE_RELEASE_BASE_URL,
        "--image-prefix",
        DEFAULT_NODE_IMAGE_PREFIX,
        "--adopt",
        "~/note-cue",
    ]
    assert command.enroll == ""
    assert command.code not in command.install and command.code not in repr(command)
    assert await hub_context.nodes.load_download_prefix() == "https://notice.xiaoclab.top/releases/"
    assert (await hub_context.nodes.get_wizard(user.id, public_id))[1].step == WizardStep.WAIT
    await hub_context.node_enroll.register(register_form(command.code))


def test_commands_quote_configured_addresses() -> None:
    release = Release(version=VERSION, install_sha256="0" * SHA256_HEX_LENGTH)
    hub_url, base_url, prefix = "https://hub.example.test/$(id);x", "https://mirror.example.test/a b", "a'b/$(id)"
    addresses = ReleaseAddresses(DEFAULT_RELEASE_BASE_URL, base_url, prefix)
    options = [hub_url, "--release-base-url", base_url, "--image-prefix", prefix]
    words = shlex.split(install_command(release, addresses, hub_url))
    assert f"{base_url}/download/{VERSION}/install.sh" in words
    assert words[-7:] == ["bash", "note-cue-install.sh", *options]
    assert shlex.split(enroll_command(addresses, hub_url)) == ["sudo", "note-cue-node", "enroll", *options]


async def test_saved_addresses_are_used_in_every_command(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    owner = await make_hub_user(role=Role.OWNER, totp=False)
    node = await make_node(owner)
    await add_release(hub_context)
    base_url, prefix = "https://mirror.example.test/note/releases", "mirror.example.test:5000/team"
    form = ReleaseAddresses("", base_url, prefix)
    await hub_context.release_addresses.update(owner, form, Reauth(owner.password, ""))
    command = await hub_context.nodes.issue_command(owner.id, node.public_id)
    options = f" {HUB_PUBLIC_BASE_URL} --release-base-url {base_url} --image-prefix {prefix}"
    assert f"curl -fsSL {base_url}/download/v1.12.0/install.sh " in command.install
    assert command.install.endswith(f"note-cue-install.sh{options}")
    assert command.enroll == f"sudo note-cue-node enroll{options}"
    assert await hub_context.nodes.load_download_prefix() == f"{base_url}/"


async def test_no_release_does_not_waste_a_code(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    public_id = await hub_context.nodes.create(user, "书房")
    with pytest.raises(ReleaseUnavailableError):
        await hub_context.nodes.issue_command(user.id, public_id)
    assert await count_tokens(hub_context) == 0


async def test_installed_server_can_reconnect_without_a_release(
    hub_context: HubContext, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    user = await make_hub_user()
    node = await make_node(user, version=VERSION)
    command = await hub_context.nodes.issue_command(user.id, node.public_id)
    assert (command.install, command.adopt) == ("", "")
    assert command.enroll == f"sudo note-cue-node enroll {HUB_PUBLIC_BASE_URL}{ADDRESS_OPTIONS}"


async def test_missing_public_address(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    public_id = await hub_context.nodes.create(user, "书房")
    await add_release(hub_context)
    service = NodeService(
        hub_context.session_factory,
        hub_context.audit,
        hub_context.password_hasher,
        hub_context.totp,
        hub_context.node_enroll,
        hub_context.releases,
        hub_context.release_addresses,
        public_base_url="",
    )
    with pytest.raises(HubAddressMissingError):
        await service.issue_command(user.id, public_id)
    assert await count_tokens(hub_context) == 0


async def test_command_limit(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    public_id = await hub_context.nodes.create(user, "书房")
    await add_release(hub_context)
    for _ in range(INSTALL_COMMAND_MAX_PER_HOUR):
        await hub_context.nodes.issue_command(user.id, public_id)
    with pytest.raises(InstallCommandLimitedError):
        await hub_context.nodes.issue_command(user.id, public_id)


async def a_connected_node(context: HubContext, user: TestUser) -> Node:
    public_id = await context.nodes.create(user, "书房")
    await enroll(context, user.id, public_id)
    return await context.nodes.get_node(user.id, public_id)


async def test_revoke_needs_reauth_and_kills_both_tokens(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    node = await a_connected_node(hub_context, user)
    pending = await hub_context.node_enroll.issue_token(user.id, node.public_id)
    with pytest.raises(ReauthFailedError):
        await hub_context.nodes.revoke(user, node.public_id, Reauth(secrets.token_urlsafe(), ""))
    assert (await load_node(hub_context, node.id)).token_hash is not None

    for _ in range(2):
        await hub_context.nodes.revoke(user, node.public_id, Reauth(user.password, ""))
    revoked = await load_node(hub_context, node.id)
    assert revoked.token_hash is None and revoked.revoked_at is not None
    with pytest.raises(NodeTokenInvalidError):
        await hub_context.node_enroll.register(register_form(pending.plain))
    assert (await hub_context.nodes.get_wizard(user.id, node.public_id))[1].step == WizardStep.COMMAND
    actions = [action for action, _, _ in await audit_actions(hub_context)]
    assert actions.count(HubAuditAction.NODE_REVOKE) == 1

    await enroll(hub_context, user.id, node.public_id)
    assert (await load_node(hub_context, node.id)).revoked_at is None


async def test_delete_removes_tokens_too(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    node = await a_connected_node(hub_context, user)
    with pytest.raises(ReauthFailedError):
        await hub_context.nodes.delete(user, node.public_id, Reauth("", ""))
    await hub_context.nodes.delete(user, node.public_id, Reauth(user.password, ""))
    assert await hub_context.nodes.list_nodes(user.id) == []
    assert await count_tokens(hub_context) == 0
    assert (await audit_actions(hub_context))[-1] == (HubAuditAction.NODE_DELETE, user.id, {"node": node.public_id})


async def test_reports_drive_the_wizard(hub_context: HubContext, make_hub_user: MakeHubUser) -> None:
    user = await make_hub_user()
    node = await a_connected_node(hub_context, user)

    async def step_after(**values: object) -> WizardStep:
        async with hub_context.session_factory() as session:
            await session.execute(update(Node).where(Node.id == node.id).values(**values))
            await session.commit()
        return (await hub_context.nodes.get_wizard(user.id, node.public_id))[1].step

    assert (await hub_context.nodes.get_wizard(user.id, node.public_id))[1].step == WizardStep.WAIT
    assert await step_after(last_seen_at=now_millis()) == WizardStep.DOMAIN
    assert await step_after(version=VERSION, is_healthy=True) == WizardStep.ACCOUNT
