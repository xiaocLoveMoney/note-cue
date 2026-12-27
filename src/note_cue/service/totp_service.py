"""TOTP 二步验证（RFC 6238，PyOTP）：开启、关闭、校验验证码与恢复码。

约定：密钥用 ``SecretBox.for_user`` 加密存进 ``app_user.totp_secret``；同一时间步只能用一次
（``user_dao.advance_totp_step``，带条件的 UPDATE）；恢复码只存摘要（``token_digest``），各用一次
（``user_dao.replace_recovery_codes``，以 ``gmt_modified`` 乐观锁，并发下同一个恢复码不会被用两次）。
"""

import hmac
import logging
import re
import secrets
import time

import pyotp
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import (
    RECOVERY_CODE_BYTES,
    RECOVERY_CODE_COUNT,
    TOTP_DIGITS,
    TOTP_INTERVAL_SECONDS,
    TOTP_ISSUER,
    TOTP_VALID_WINDOW,
    AuditAction,
)
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import token_digest
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.service.audit_service import AuditActor, AuditService
from note_cue.service.errors import ServiceError

logger = logging.getLogger(__name__)

TOTP_CODE_PATTERN = re.compile(r"[0-9]{6}")
"""6 位数字验证码（去掉分隔符后整串匹配）；不是这个形状的输入按恢复码处理。"""
CODE_SEPARATOR_PATTERN = re.compile(r"[\s-]+")
"""用户输入里允许的分隔符：空白与连字符。"""


def normalize_code(code: str) -> str:
    """去掉验证码 / 恢复码里的空白与连字符并转小写（恢复码是小写十六进制，不含这些字符）。"""
    return CODE_SEPARATOR_PATTERN.sub("", code).lower()


def new_recovery_code() -> str:
    """生成一个恢复码明文：十六进制，不含分隔符，用户抄写时加的空格、连字符与大小写都不影响校验。"""
    return secrets.token_hex(RECOVERY_CODE_BYTES)


class TotpAlreadyEnabledError(ServiceError):
    """已经开着 TOTP，不能再开一次（会覆盖密钥与恢复码）。"""


class TotpService:
    """TOTP 服务（单例）。下文的 ``seed`` 指 base32 编码的 TOTP 密钥明文。"""

    def __init__(
        self, session_factory: SessionFactory, box: SecretBox, audit: AuditService, *, issuer: str = TOTP_ISSUER
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            box: 全局 ``SecretBox``，按用户加解密用 ``box.for_user(user_id)``。
            audit: 审计服务（开启、关闭 TOTP 与写库同一事务记审计）。
            issuer: 显示在认证器里的站点名；同一个人在前台与管理后台各有账号时靠它区分。
        """
        self._session_factory = session_factory
        self._box = box
        self._audit = audit
        self._issuer = issuer

    # ---------- 开启前：生成密钥与绑定地址 ----------

    @staticmethod
    def new_seed() -> str:
        """生成新的 TOTP 密钥（base32 明文），只在开启流程里展示给用户。"""
        return pyotp.random_base32()

    def provisioning_uri(self, seed: str, account_name: str) -> str:
        """认证器 App 的 ``otpauth://`` 绑定地址。

        Args:
            seed: base32 密钥明文。
            account_name: 显示在认证器里的账号名（用户名）。
        """
        totp = pyotp.TOTP(seed, digits=TOTP_DIGITS, interval=TOTP_INTERVAL_SECONDS)
        return totp.provisioning_uri(name=account_name, issuer_name=self._issuer)

    def seal_pending_seed(self, user_id: int, seed: str) -> str:
        """把开启流程中尚未确认的密钥加密（放在会话里，确认前不入库）。"""
        return self._box.for_user(user_id).encrypt(seed)

    def open_pending_seed(self, user_id: int, sealed: str) -> str | None:
        """解开 ``seal_pending_seed`` 的结果；被篡改或不是这个用户的返回 None。"""
        try:
            return self._box.for_user(user_id).decrypt(sealed)
        except SecretDecryptError:
            return None

    # ---------- 开启与关闭 ----------

    async def enable(self, actor: AuditActor, seed: str, code: str, request: Request | None = None) -> list[str] | None:
        """用户输入认证器上的验证码确认绑定后开启 TOTP，写审计 ``totp.enable``。

        Args:
            actor: 当前用户（只能给自己开）。
            seed: 开启流程里生成的密钥明文。
            code: 用户输入的 6 位验证码。
            request: 用来取来源 IP 写审计。

        Returns:
            新生成的恢复码明文（只展示这一次）；验证码不对时返回 None，什么都不写。

        Raises:
            TotpAlreadyEnabledError: 已经开着 TOTP（要换认证器须先关闭，关闭要当前口令）。
            DAOError: 写库失败。
        """
        step = _matching_step(seed, normalize_code(code))
        if step is None:
            return None
        user_id = actor.id
        codes = [new_recovery_code() for _ in range(RECOVERY_CODE_COUNT)]
        cipher = self._box.for_user(user_id).encrypt(seed)
        now = now_millis()
        async with self._session_factory() as session:
            is_set = await user_dao.set_totp(
                session, user_id, cipher=cipher, recovery_code_hashes=[token_digest(c) for c in codes], now=now
            )
            if not is_set:
                raise TotpAlreadyEnabledError("totp is already enabled")
            # 开关 TOTP 都吊销其他会话：拿着别处旧会话的人不能接着用（调用方为当前请求换新会话）
            await user_dao.bump_session_version(session, user_id, now)
            # 开启时用过的验证码也不能再拿来登录
            await user_dao.advance_totp_step(session, user_id, step, now)
            await self._audit.record_in(
                session, AuditAction.TOTP_ENABLE, actor=actor, target_user_id=user_id, request=request
            )
            await session.commit()
        return codes

    async def disable(self, actor: AuditActor, request: Request | None = None) -> None:
        """关闭自己的 TOTP：清掉密钥、恢复码与最近使用的时间步（调用方已校验当前口令），写审计 ``totp.disable``。
        会话版本号加一，其他设备全部下线（调用方为当前请求换新会话）。

        Raises:
            DAOError: 写库失败。
        """
        now = now_millis()
        async with self._session_factory() as session:
            await user_dao.set_totp(session, actor.id, cipher=None, recovery_code_hashes=[], now=now)
            await user_dao.bump_session_version(session, actor.id, now)
            await self._audit.record_in(
                session, AuditAction.TOTP_DISABLE, actor=actor, target_user_id=actor.id, request=request
            )
            await session.commit()

    # ---------- 校验 ----------

    async def verify(self, user_id: int, code: str) -> bool:
        """校验 6 位验证码或恢复码（含防重放）。

        验证码：前后各容忍 ``TOTP_VALID_WINDOW`` 个时间窗，同一时间步只能用一次。恢复码：用掉即作废。
        用户不存在、没开 TOTP 或密钥解不开时返回 False。

        Args:
            user_id: 要校验的用户。
            code: 用户输入（可带空格或连字符）。

        Returns:
            通过返回 True。

        Raises:
            DAOError: 读写库失败。
        """
        normalized = normalize_code(code)
        if not normalized:
            return False
        async with self._session_factory() as session:
            row = await user_dao.get_user(session, user_id)
            if row is None or row.totp_secret is None:
                return False
            if TOTP_CODE_PATTERN.fullmatch(normalized):
                seed = self._decrypt(user_id, row.totp_secret)
                step = None if seed is None else _matching_step(seed, normalized)
                if step is None:
                    return False
                is_fresh = await user_dao.advance_totp_step(session, user_id, step, now_millis())
                await session.commit()
                return is_fresh
            digest = token_digest(normalized)
            hashes = list(row.recovery_code_hashes or [])
            matched = next((h for h in hashes if hmac.compare_digest(h, digest)), None)
            if matched is None:
                return False
            hashes.remove(matched)
            is_written = await user_dao.replace_recovery_codes(
                session, user_id, hashes, expected_modified=row.gmt_modified, now=_next_modified(row.gmt_modified)
            )
            await session.commit()
            return is_written

    async def remaining_recovery_codes(self, user_id: int) -> int:
        """还没用掉的恢复码个数（账号页显示）。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            row = await user_dao.get_user(session, user_id)
        return 0 if row is None else len(row.recovery_code_hashes or [])

    def _decrypt(self, user_id: int, cipher: str) -> str | None:
        try:
            return self._box.for_user(user_id).decrypt(cipher)
        except SecretDecryptError:
            logger.error("totp seed unreadable, user_id=%s", user_id)
            return None


def _matching_step(seed: str, code: str) -> int | None:
    """验证码对应的时间步；前后各容忍一个时间窗，都不匹配返回 None。比较用常量时间。"""
    if not TOTP_CODE_PATTERN.fullmatch(code):
        return None
    totp = pyotp.TOTP(seed, digits=TOTP_DIGITS, interval=TOTP_INTERVAL_SECONDS)
    current = totp.timecode(time.time())
    matched: int | None = None
    for offset in range(-TOTP_VALID_WINDOW, TOTP_VALID_WINDOW + 1):
        step = current + offset
        # 不提前退出：每个窗口都比较一次，耗时与命中位置无关
        if hmac.compare_digest(totp.generate_otp(step), code):
            matched = step
    return matched


def _next_modified(previous: int) -> int:
    """恢复码乐观锁的新版本号：取当前毫秒，且严格大于旧值（同一毫秒内连用两次也能区分）。"""
    return max(now_millis(), previous + 1)
