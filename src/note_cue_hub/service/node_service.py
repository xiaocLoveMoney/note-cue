"""用户管理自己的服务器：登记、改名、生成安装命令、断开、删除。

所有查询都带 ``user_id``；别人的、不存在的、编号格式不对的一律抛 ``NodeNotFoundError``，不区分。
"""

import logging
import re
import shlex
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.account_orm import AppUser
from note_cue.service.audit_service import AuditActor, AuditService
from note_cue.service.errors import InvalidInputError, ServiceError
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import Reauth, verify_reauth
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.node_consts import MAX_NODE_NAME_LENGTH, MAX_NODES_PER_USER, NODE_PUBLIC_ID_REGEX
from note_cue_hub.dao import node_dao, node_token_dao
from note_cue_hub.model.orm import Node, Release, new_public_id
from note_cue_hub.service.node_enroll_service import NodeEnrollService
from note_cue_hub.service.node_errors import NodeNotFoundError
from note_cue_hub.service.release_address_service import ReleaseAddresses, ReleaseAddressService
from note_cue_hub.service.release_service import ReleaseService
from note_cue_hub.service.wizard import WizardState, wizard_step
from note_cue_release.consts import INSTALL_SCRIPT_FILE_NAME
from note_cue_release.source import version_url

logger = logging.getLogger(__name__)

LOCAL_SCRIPT_NAME = "note-cue-install.sh"
ADOPT_OPTION = "--adopt ~/note-cue"
"""接管旧部署的参数。目录不加引号，要由用户自己的 shell 展开成他的主目录。"""
_PUBLIC_ID_PATTERN = re.compile(NODE_PUBLIC_ID_REGEX)


class NodeNameLengthError(InvalidInputError):
    """名字是空的，或太长。"""


class NodeNameCharacterError(InvalidInputError):
    """名字里有换行、控制符一类不可见的字符。"""


class NodeLimitError(ServiceError):
    """这个用户登记的服务器已经到上限。"""


class ReleaseUnavailableError(ServiceError):
    """还没有可以给新服务器安装的版本。"""


class HubAddressMissingError(ServiceError):
    """没有配置 ``PUBLIC_BASE_URL``，拼不出安装命令。"""


@dataclass(frozen=True, slots=True)
class NodeCommand:
    """给用户复制的命令与安装码。"""

    code: str = field(repr=False)
    """安装码明文，只有这一次机会拿到。"""
    install: str
    """安装命令；没有可装的版本时为空串（只会出现在装过的服务器上）。"""
    enroll: str
    """重新接入命令；从没登记过的服务器为空串。登记过的再运行安装命令时，安装脚本会跳过登记，要用这一条。"""
    adopt: str
    """接管命令，给已经在用单用户版的服务器；没有可装的版本时为空串。"""


def clean_node_name(raw: str) -> str:
    """去掉首尾空白并校验名字。

    Raises:
        NodeNameLengthError: 不在 1 到 ``MAX_NODE_NAME_LENGTH`` 个字之间。
        NodeNameCharacterError: 含不可见字符。
    """
    name = raw.strip()
    if not 1 <= len(name) <= MAX_NODE_NAME_LENGTH:
        raise NodeNameLengthError("node name length out of range")
    if not name.isprintable():
        raise NodeNameCharacterError("node name has unprintable characters")
    return name


def install_command(release: Release, addresses: ReleaseAddresses, hub_url: str) -> str:
    """安装命令：下载脚本、核对校验值、运行。

    各部分都来自签过名的清单与校验过的设置，仍逐个加引号，里面有特殊字符时也不会被 shell 解释。

    Args:
        release: 要安装的版本。
        addresses: 发布地址，命令里用给服务器的那两个。
        hub_url: 管理后台对外的地址。
    """
    script_url = f"{version_url(addresses.node_release_base_url, release.version)}/{INSTALL_SCRIPT_FILE_NAME}"
    checksum = f"{release.install_sha256}  {LOCAL_SCRIPT_NAME}"
    return (
        f"curl -fsSL {shlex.quote(script_url)} -o {LOCAL_SCRIPT_NAME}"
        f' && echo "{checksum}" | sha256sum -c -'
        f" && sudo bash {LOCAL_SCRIPT_NAME} {shlex.quote(hub_url)}"
        f" {_address_options(addresses)}"
    )


def enroll_command(addresses: ReleaseAddresses, hub_url: str) -> str:
    """在装好的服务器上重新接入的命令；换了发布地址也靠它生效。

    Args:
        addresses: 发布地址，命令里用给服务器的那两个。
        hub_url: 管理后台对外的地址。
    """
    return f"sudo note-cue-node enroll {shlex.quote(hub_url)} {_address_options(addresses)}"


def _address_options(addresses: ReleaseAddresses) -> str:
    return (
        f"--release-base-url {shlex.quote(addresses.node_release_base_url)}"
        f" --image-prefix {shlex.quote(addresses.node_image_prefix)}"
    )


class NodeService:
    """用户自己的服务器（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        audit: AuditService,
        hasher: PasswordHasher,
        totp: TotpService,
        enroll: NodeEnrollService,
        releases: ReleaseService,
        addresses: ReleaseAddressService,
        *,
        public_base_url: str,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
            hasher: 口令哈希器（断开与删除要核对当前口令）。
            totp: 二步验证服务。
            enroll: 发放安装码，频控也在它里面。
            releases: 提供新服务器该装的版本。
            addresses: 提供写进命令的发布地址。
            public_base_url: 管理后台对外的地址；空串时不能生成安装命令。
        """
        self._session_factory = session_factory
        self._audit = audit
        self._hasher = hasher
        self._totp = totp
        self._enroll = enroll
        self._releases = releases
        self._addresses = addresses
        self._public_base_url = public_base_url

    async def load_download_prefix(self) -> str:
        """安装命令里下载地址应有的开头（给服务器用的发布页加斜杠），显示给用户核对。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            addresses = await self._addresses.load(session)
        return f"{addresses.node_release_base_url}/"

    async def list_nodes(self, user_id: int) -> list[Node]:
        """自己的全部服务器，先建的在前。"""
        async with self._session_factory() as session:
            return await node_dao.list_for_user(session, user_id)

    async def get_node(self, user_id: int, public_id: str) -> Node:
        """自己的某台服务器。

        Raises:
            NodeNotFoundError: 不存在，或属于别人。
        """
        async with self._session_factory() as session:
            return await self._get(session, user_id, public_id)

    async def get_wizard(self, user_id: int, public_id: str) -> tuple[Node, WizardState]:
        """某台服务器与它的向导进度。

        Raises:
            NodeNotFoundError: 不存在，或属于别人。
        """
        async with self._session_factory() as session:
            node = await self._get(session, user_id, public_id)
            token = await node_dao.get_latest_install_token(session, node.id)
        return node, wizard_step(node, token, now_millis())

    async def create(self, actor: AuditActor, raw_name: str, request: Request | None = None) -> str:
        """登记一台新服务器，写审计 ``node.create``。

        Returns:
            新服务器的公开标识。

        Raises:
            NodeNameLengthError: 名字长度不对。
            NodeNameCharacterError: 名字含不可见字符。
            NodeLimitError: 已经到每人的上限。
            NodeNotFoundError: 账号刚被禁用或删除。
        """
        name = clean_node_name(raw_name)
        now = now_millis()
        node = Node(public_id=new_public_id(), user_id=actor.id, name=name, gmt_create=now, gmt_modified=now)
        async with self._session_factory() as session:
            await self._lock_user(session, actor.id)
            if not await node_dao.insert_if_below(session, node, MAX_NODES_PER_USER):
                raise NodeLimitError("node limit reached")
            await self._record(session, HubAuditAction.NODE_CREATE, actor, node.public_id, request)
            await session.commit()
        logger.info("node created, node=%s", node.public_id)
        return node.public_id

    async def rename(self, actor: AuditActor, public_id: str, raw_name: str, request: Request | None = None) -> None:
        """改名，写审计 ``node.rename``。

        Raises:
            NodeNotFoundError: 不存在，或属于别人。先于名字的校验，响应不因此区分两者。
            NodeNameLengthError: 名字长度不对。
            NodeNameCharacterError: 名字含不可见字符。
        """
        await self.get_node(actor.id, public_id)
        name = clean_node_name(raw_name)
        async with self._session_factory() as session:
            if not await node_dao.rename_for_user(session, actor.id, public_id, name, now_millis()):
                raise NodeNotFoundError("node not found")
            await self._record(session, HubAuditAction.NODE_RENAME, actor, public_id, request)
            await session.commit()

    async def issue_command(self, user_id: int, public_id: str, request: Request | None = None) -> NodeCommand:
        """生成安装、重新登记、接管三条命令与安装码；先确认有版本可装，免得白白作废上一个安装码。

        Raises:
            NodeNotFoundError: 不存在，或属于别人。
            HubAddressMissingError: 没有配置对外地址。
            ReleaseUnavailableError: 没有可装的版本，而这台服务器也从没装好过。
            InstallCommandLimitedError: 生成得太频繁。
        """
        async with self._session_factory() as session:
            node = await self._get(session, user_id, public_id)
            release = await self._releases.latest_installable(session)
            addresses = await self._addresses.load(session)
        if not self._public_base_url:
            raise HubAddressMissingError("PUBLIC_BASE_URL is not set")
        if release is None and not node.version:
            raise ReleaseUnavailableError("no installable release")
        token = await self._enroll.issue_token(user_id, public_id, request)
        install = "" if release is None else install_command(release, addresses, self._public_base_url)
        return NodeCommand(
            code=token.plain,
            install=install,
            enroll=enroll_command(addresses, self._public_base_url) if node.registered_at else "",
            adopt=f"{install} {ADOPT_OPTION}" if install else "",
        )

    async def revoke(self, actor: AuditActor, public_id: str, reauth: Reauth, request: Request | None = None) -> None:
        """断开：节点令牌立即失效，写审计 ``node.revoke``。已经断开的再断开一次没有效果。

        Raises:
            NodeNotFoundError: 不存在，或属于别人；先于二次验证。
            ReauthFailedError: 口令或验证码不对。
        """
        await self._verify_owner(actor.id, public_id, reauth)
        async with self._session_factory() as session:
            await self._lock_user(session, actor.id)
            node = await self._get(session, actor.id, public_id)
            if not await node_dao.revoke_node(session, node.id, now_millis()):
                return
            await self._record(session, HubAuditAction.NODE_REVOKE, actor, public_id, request)
            await session.commit()
        logger.info("node revoked by its owner, node=%s", public_id)

    async def delete(self, actor: AuditActor, public_id: str, reauth: Reauth, request: Request | None = None) -> None:
        """删除登记，令牌随之失效，写审计 ``node.delete``。

        Raises:
            NodeNotFoundError: 不存在，或属于别人；先于二次验证。
            ReauthFailedError: 口令或验证码不对。
        """
        await self._verify_owner(actor.id, public_id, reauth)
        async with self._session_factory() as session:
            await self._lock_user(session, actor.id)
            node = await node_dao.delete_for_user(session, actor.id, public_id)
            if node is None:
                raise NodeNotFoundError("node not found")
            await self._record(session, HubAuditAction.NODE_DELETE, actor, public_id, request)
            await session.commit()
        self._releases.remember_deleted(node)
        logger.info("node deleted by its owner, node=%s", public_id)

    async def _verify_owner(self, user_id: int, public_id: str, reauth: Reauth) -> None:
        """确认服务器是自己的，再做二次验证。验证码会在别的连接里写库，所以这里先结束自己的会话。"""
        async with self._session_factory() as session:
            await self._get(session, user_id, public_id)
            user = await self._lock_user(session, user_id)
        await verify_reauth(self._hasher, self._totp, user, reauth)

    async def _record(
        self, session: AsyncSession, action: HubAuditAction, actor: AuditActor, public_id: str, request: Request | None
    ) -> None:
        detail = {"node": public_id}
        await self._audit.record_in(
            session, action, actor=actor, target_user_id=actor.id, detail=detail, request=request
        )

    @staticmethod
    async def _lock_user(session: AsyncSession, user_id: int) -> AppUser:
        user = await node_token_dao.lock_user(session, user_id)
        if user is None:
            raise NodeNotFoundError("user is not active")
        return user

    @staticmethod
    async def _get(session: AsyncSession, user_id: int, public_id: str) -> Node:
        if _PUBLIC_ID_PATTERN.fullmatch(public_id) is None:
            raise NodeNotFoundError("node not found")
        node = await node_dao.get_for_user(session, user_id, public_id)
        if node is None:
            raise NodeNotFoundError("node not found")
        return node
