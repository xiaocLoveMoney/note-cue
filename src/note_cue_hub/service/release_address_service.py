"""发布地址设置：管理后台自己去哪读新版本，以及写进安装命令的发布页与镜像前缀。

取值顺序是网页保存的非空值、``.env.hub``、代码默认值。这些地址不是信任根：清单与文件仍由验签把关。
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.dao import app_setting_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError
from note_cue.service.totp_service import TotpService
from note_cue.service.user_admin_service import AdminActor, AdminForbiddenError, Reauth, verify_reauth
from note_cue_hub.api.hub_security import load_hub_actor
from note_cue_hub.config import HubSettings, normalize_image_prefix, normalize_release_url
from note_cue_hub.consts.auth_consts import HubAuditAction, HubPermission
from note_cue_hub.consts.setting_consts import HubSettingKey

logger = logging.getLogger(__name__)

NORMALIZERS: dict[HubSettingKey, Callable[[str], str]] = {
    HubSettingKey.RELEASE_SOURCE_URL: normalize_release_url,
    HubSettingKey.NODE_RELEASE_BASE_URL: normalize_release_url,
    HubSettingKey.NODE_IMAGE_PREFIX: normalize_image_prefix,
}
"""三个设置项各自的校验函数，不合格时抛 ``ValueError``。"""


class ReleaseAddressInvalidError(InvalidInputError):
    """有地址不合格，什么都没有保存；``keys`` 是不合格的设置项。"""

    def __init__(self, keys: frozenset[HubSettingKey]) -> None:
        """
        Args:
            keys: 不合格的设置项。
        """
        super().__init__(", ".join(sorted(keys)))
        self.keys = keys


@dataclass(frozen=True, slots=True)
class ReleaseAddresses:
    """一组发布地址。用作表单与网页设置时，空串表示「用兜底值」。"""

    source_url: str
    """管理后台自己去哪读清单。"""
    node_release_base_url: str
    """写进命令、给服务器用的发布页。"""
    node_image_prefix: str
    """写进命令、给服务器用的镜像前缀。"""


@dataclass(frozen=True, slots=True)
class ReleaseAddressView:
    """系统设置页要显示的内容。"""

    saved: ReleaseAddresses
    """网页上保存的值；没保存过或已不合格的为空串。"""
    defaults: ReleaseAddresses
    """兜底值：``.env.hub`` 里的，没有就是代码默认值。"""


class ReleaseAddressService:
    """发布地址设置（单例）。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        audit: AuditService,
        hasher: PasswordHasher,
        totp: TotpService,
        settings: HubSettings,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
            hasher: 口令哈希器（二次验证）。
            totp: 二步验证服务（二次验证）。
            settings: 提供兜底值，已在启动时校验过。
        """
        self._session_factory = session_factory
        self._audit = audit
        self._hasher = hasher
        self._totp = totp
        self._defaults = ReleaseAddresses(
            source_url=settings.release_base_url,
            node_release_base_url=settings.node_release_base_url,
            node_image_prefix=settings.node_image_prefix,
        )

    async def load(self, session: AsyncSession) -> ReleaseAddresses:
        """当前生效的地址；库里的值不合格时用兜底值，并记一条只含键名的警告。

        Args:
            session: 调用方的会话，只读。

        Raises:
            DAOError: 读库失败。
        """
        saved = await _load_saved(session)
        return ReleaseAddresses(
            source_url=saved.source_url or self._defaults.source_url,
            node_release_base_url=saved.node_release_base_url or self._defaults.node_release_base_url,
            node_image_prefix=saved.node_image_prefix or self._defaults.node_image_prefix,
        )

    async def view_for(self, actor: AdminActor) -> ReleaseAddressView | None:
        """系统设置页要显示的地址；没有 ``release.manage`` 的人不显示，返回 None。

        Args:
            actor: 查看的人。

        Raises:
            DAOError: 读库失败。
        """
        try:
            await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_MANAGE)
        except AdminForbiddenError:
            return None
        async with self._session_factory() as session:
            return ReleaseAddressView(saved=await _load_saved(session), defaults=self._defaults)

    async def update(
        self, actor: AdminActor, form: ReleaseAddresses, reauth: Reauth, request: Request | None = None
    ) -> None:
        """三项一起保存，并写审计；某项为空串表示恢复兜底值。

        先校验再做二次验证：填错地址时不会白白用掉一个验证码。

        Args:
            actor: 操作者。
            form: 新的地址。
            reauth: 二次验证，任何改动都要。
            request: 用来取操作者的来源地址，写进审计。

        Raises:
            AdminForbiddenError: 没有 ``release.manage``。
            ReleaseAddressInvalidError: 有地址不合格。
            ReauthFailedError: 二次验证没通过。
            DAOError: 读写库失败。
        """
        actor_row = await load_hub_actor(self._session_factory, actor.id, HubPermission.RELEASE_MANAGE)
        values = _normalize_form(form)
        await verify_reauth(self._hasher, self._totp, actor_row, reauth)
        now = now_millis()
        async with self._session_factory() as session:
            for key, value in values.items():
                await app_setting_dao.upsert_value(session, key, value, now)
            await self._audit.record_in(
                session,
                HubAuditAction.RELEASE_ADDRESS_CHANGE,
                actor=actor_row,
                detail={key.value: value for key, value in values.items()},
                request=request,
            )
            await session.commit()


def _normalize_form(form: ReleaseAddresses) -> dict[HubSettingKey, str]:
    """逐项校验并规整。

    Raises:
        ReleaseAddressInvalidError: 有不合格的；一次给出全部不合格的项。
    """
    raw = {
        HubSettingKey.RELEASE_SOURCE_URL: form.source_url,
        HubSettingKey.NODE_RELEASE_BASE_URL: form.node_release_base_url,
        HubSettingKey.NODE_IMAGE_PREFIX: form.node_image_prefix,
    }
    values: dict[HubSettingKey, str] = {}
    invalid: set[HubSettingKey] = set()
    for key, text in raw.items():
        try:
            values[key] = NORMALIZERS[key](text) if text.strip() else ""
        except ValueError:
            invalid.add(key)
    if invalid:
        raise ReleaseAddressInvalidError(frozenset(invalid))
    return values


async def _load_saved(session: AsyncSession) -> ReleaseAddresses:
    """网页上保存的值；没保存过的、不合格的为空串。"""
    stored = await app_setting_dao.list_values(session, frozenset(NORMALIZERS))
    return ReleaseAddresses(
        source_url=_usable(stored, HubSettingKey.RELEASE_SOURCE_URL),
        node_release_base_url=_usable(stored, HubSettingKey.NODE_RELEASE_BASE_URL),
        node_image_prefix=_usable(stored, HubSettingKey.NODE_IMAGE_PREFIX),
    )


def _usable(stored: dict[str, str], key: HubSettingKey) -> str:
    text = stored.get(key, "")
    if not text:
        return ""
    try:
        return NORMALIZERS[key](text)
    except ValueError:
        logger.warning("stored setting is invalid, using the default: key=%s", key.value)
        return ""
