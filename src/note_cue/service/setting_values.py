"""设置项的取值与修改：系统设置（``core_system_settings``）与个人设置（``user_settings_service``）共用。"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import TypeVar

from note_cue.consts.notify_consts import SmtpSecurity
from note_cue.consts.setting_consts import SETTING_TRUE, SecretSource
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.service.errors import InvalidInputError

logger = logging.getLogger(__name__)

EnumT = TypeVar("EnumT", bound=StrEnum)


class SecretReentryRequiredError(InvalidInputError):
    """服务地址变了而密钥栏留空：旧密钥不能跟着发往新地址，需要重新填写。"""


@dataclass(frozen=True, slots=True)
class SecretUpdate:
    """密钥类字段的修改。

    ``should_clear`` 为真则清空，之后也不再回退到环境变量；否则 ``value`` 非空时替换，为空时保持不变。
    """

    value: str = ""
    should_clear: bool = False


KeyEdit = SecretUpdate
"""``SecretUpdate`` 的短别名，仅用于字段注解（避免被提交前的密钥扫描误判）。"""


def require_reentry(is_endpoint_changed: bool, current_secret: str, update: SecretUpdate) -> None:
    """地址变了、原来有密钥、这次既没填新密钥也没勾选清除时拒绝保存。

    Raises:
        SecretReentryRequiredError: 需要重新填写密钥。
    """
    if is_endpoint_changed and current_secret and not update.value and not update.should_clear:
        raise SecretReentryRequiredError("endpoint changed, secret must be re-entered")


@dataclass(frozen=True, slots=True)
class SmtpSettingsUpdate:
    """SMTP 设置的修改（已由 Web 层校验格式）。主机为空表示不用这套 SMTP。"""

    host: str
    port: int
    security: SmtpSecurity
    user: str
    password: KeyEdit


class StoredSettings:
    """一次读库得到的设置项；取值时给出回落值。系统设置与个人设置共用。"""

    def __init__(self, stored: dict[str, str], box: SecretBox) -> None:
        """
        Args:
            stored: 键到库里原值的映射（密钥是密文）。
            box: 解密用的 ``SecretBox``（个人设置用 ``for_user`` 派生的）。
        """
        self._stored = stored
        self._box = box

    def text(self, key: str, default: str) -> str:
        """普通设置项的生效值；没保存过时用 ``default``。"""
        return self._stored.get(key, default)

    def flag(self, key: str, default: bool) -> bool:
        """布尔设置项；没保存过时用 ``default``。"""
        value = self._stored.get(key)
        return default if value is None else value == SETTING_TRUE

    def secret(self, key: str, default: str) -> tuple[str, SecretSource]:
        """密钥类设置项的明文与来源；库里的密文解不开时按未设置处理并记警告。"""
        if key not in self._stored:
            return (default, SecretSource.ENV) if default else ("", SecretSource.UNSET)
        token = self._stored[key]
        if not token:
            return "", SecretSource.UNSET
        try:
            return self._box.decrypt(token), SecretSource.DASHBOARD
        except SecretDecryptError:
            logger.warning("stored secret cannot be decrypted, key=%s; re-enter it on the settings page", key)
            return "", SecretSource.UNREADABLE

    def integer(self, key: str, default: int) -> int:
        """整数设置项；库里的值无效时回落 ``default``。"""
        value = self._stored.get(key)
        if value is None:
            return default
        try:
            return int(value)
        except ValueError:
            logger.warning("invalid stored integer setting, key=%s, falling back", key)
            return default

    def decimal(self, key: str, default: Decimal) -> Decimal:
        """小数设置项；库里的值无效时回落 ``default``。"""
        value = self._stored.get(key)
        if value is None:
            return default
        try:
            return Decimal(value)
        except InvalidOperation:
            logger.warning("invalid stored decimal setting, key=%s, falling back", key)
            return default

    def choice(self, key: str, enum_type: type[EnumT], default: EnumT) -> EnumT:
        """枚举设置项；库里的值无效时回落 ``default``。"""
        value = self._stored.get(key)
        if value is None:
            return default
        try:
            return enum_type(value)
        except ValueError:
            logger.warning("invalid stored enum setting, key=%s, falling back", key)
            return default
