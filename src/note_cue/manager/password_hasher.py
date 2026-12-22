"""口令哈希：argon2id（argon2-cffi 的 ``PasswordHasher``，参数取库的默认值，即 RFC 9106 推荐的低内存档）。

哈希与校验是 CPU / 内存密集的阻塞调用，异步代码里用 ``*_async`` 版本放进线程池执行，不阻塞事件循环。

令牌（邀请码、邮箱验证与重置令牌、日历 token、恢复码）不用 argon2：它们本身是高熵随机串，
只存 SHA-256 摘要即可，见 ``token_digest``。

从单用户版升级来的 owner 带着 scrypt 哈希：照样能校验，``needs_rehash`` 为真，登录成功后改存 argon2id。
"""

import asyncio
import hashlib
import secrets

from argon2 import PasswordHasher as Argon2Hasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from note_cue.manager.legacy_scrypt import is_scrypt_hash, verify_scrypt

DUMMY_PLAINTEXT_BYTES = 16
"""陪跑校验用的随机文本字节数：账号不存在时对它的哈希做一次校验，让耗时与「口令错误」一致。"""


def token_digest(plain: str) -> str:
    """令牌的 SHA-256 十六进制摘要（长度 ``TOKEN_HASH_LENGTH``），入库与按摘要查找都用它。"""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def new_token(byte_count: int) -> str:
    """生成一个 URL 安全的随机令牌明文（``secrets.token_urlsafe``）。明文只在生成时展示一次。"""
    return secrets.token_urlsafe(byte_count)


class PasswordHasher:
    """argon2id 口令哈希器。空串哈希表示「不能用口令登录」，校验一律失败。"""

    def __init__(self, hasher: Argon2Hasher | None = None) -> None:
        """
        Args:
            hasher: 可注入的 argon2 哈希器（测试可用更低的代价参数）；缺省用库的默认参数。
        """
        self._hasher = hasher or Argon2Hasher()
        self._dummy_hash: str | None = None
        """陪跑用的哈希，第一次需要时才计算，构造时不做重活。"""

    def hash(self, password: str) -> str:
        """计算口令的 argon2id 哈希（每次随机盐）。"""
        return self._hasher.hash(password)

    def verify(self, password_hash: str, password: str) -> bool:
        """常量时间校验口令。哈希为空或格式无效时返回 False，不抛异常。"""
        if not password_hash:
            self.burn(password)
            return False
        if is_scrypt_hash(password_hash):
            return verify_scrypt(password, password_hash)
        try:
            return self._hasher.verify(password_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, password_hash: str) -> bool:
        """哈希参数是否已过时（库或本地参数升级后），登录成功时应重新哈希。

        单用户版的 scrypt 哈希一律算过时；空串或无效哈希返回 False。
        """
        if not password_hash:
            return False
        if is_scrypt_hash(password_hash):
            return True
        try:
            return self._hasher.check_needs_rehash(password_hash)
        except InvalidHashError:
            return False

    def burn(self, password: str) -> None:
        """对固定哈希做一次校验并丢弃结果：账号不存在时调用，让耗时与「口令错误」一致，不泄露账号是否存在。"""
        if self._dummy_hash is None:
            self._dummy_hash = self._hasher.hash(secrets.token_urlsafe(DUMMY_PLAINTEXT_BYTES))
        try:
            self._hasher.verify(self._dummy_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return

    async def hash_async(self, password: str) -> str:
        """``hash`` 的线程池版本。"""
        return await asyncio.to_thread(self.hash, password)

    async def verify_async(self, password_hash: str, password: str) -> bool:
        """``verify`` 的线程池版本。"""
        return await asyncio.to_thread(self.verify, password_hash, password)

    async def burn_async(self, password: str) -> None:
        """``burn`` 的线程池版本。"""
        await asyncio.to_thread(self.burn, password)
