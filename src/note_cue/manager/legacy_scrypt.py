"""校验单用户版（PR #8）留下的 scrypt 看板口令哈希。

多用户迁移把 ``app_setting.dashboard_password_hash`` 原样搬到 owner 的 ``password_hash``：哈希不可逆，换算法只能等
本人下次登录。这里只提供校验，不再生成新的 scrypt 哈希；登录成功后由 ``AuthService`` 改存 argon2id。
"""

import base64
import binascii
import hashlib
import hmac

from note_cue.consts.auth_consts import (
    LEGACY_SCRYPT_ALGORITHM,
    LEGACY_SCRYPT_FIELD_COUNT,
    LEGACY_SCRYPT_FIELD_SEPARATOR,
    LEGACY_SCRYPT_MAX_MEMORY_BYTES,
    MAX_LEGACY_SCRYPT_BLOCK_SIZE,
    MAX_LEGACY_SCRYPT_COST,
    MAX_LEGACY_SCRYPT_PARALLELISM,
)

BASE64_BLOCK = 4
BASE64_PAD = "="


def is_scrypt_hash(encoded: str) -> bool:
    """是否为单用户版格式的 scrypt 哈希（只看算法前缀，不校验参数）。"""
    return encoded.startswith(LEGACY_SCRYPT_ALGORITHM + LEGACY_SCRYPT_FIELD_SEPARATOR)


def _decode(text: str) -> bytes:
    """解码无填充的 URL 安全 base64。

    Raises:
        ValueError: 不是合法的 base64。
    """
    padding = BASE64_PAD * (-len(text) % BASE64_BLOCK)
    try:
        return base64.urlsafe_b64decode(text + padding)
    except binascii.Error as e:
        raise ValueError("invalid base64 in password hash") from e


def _derive(plain: str, salt: bytes, cost: int, block_size: int, parallelism: int, key_bytes: int) -> bytes:
    return hashlib.scrypt(
        plain.encode("utf-8"),
        salt=salt,
        n=cost,
        r=block_size,
        p=parallelism,
        maxmem=LEGACY_SCRYPT_MAX_MEMORY_BYTES,
        dklen=key_bytes,
    )


def _parse_parameter(text: str, upper_bound: int) -> int:
    """解析一个正整数参数。

    Raises:
        ValueError: 不是十进制正整数或超过上限。
    """
    if not text.isdigit():
        raise ValueError("invalid scrypt parameter")
    value = int(text)
    if not 0 < value <= upper_bound:
        raise ValueError("scrypt parameter out of range")
    return value


def verify_scrypt(plain: str, encoded: str) -> bool:
    """校验口令与哈希是否匹配。CPU 密集，异步代码里应放到线程池执行。

    哈希格式非法（被改坏、算法不认识、参数离谱）一律按不匹配处理，不抛异常，也不在异常信息里带出任何内容。

    Args:
        plain: 用户输入的口令。
        encoded: 单用户版存下的 ``scrypt$n$r$p$salt$key`` 字符串（salt 与 key 为无填充的 URL 安全 base64）。

    Returns:
        是否匹配。
    """
    parts = encoded.split(LEGACY_SCRYPT_FIELD_SEPARATOR)
    if len(parts) != LEGACY_SCRYPT_FIELD_COUNT or parts[0] != LEGACY_SCRYPT_ALGORITHM:
        return False
    try:
        cost = _parse_parameter(parts[1], MAX_LEGACY_SCRYPT_COST)
        block_size = _parse_parameter(parts[2], MAX_LEGACY_SCRYPT_BLOCK_SIZE)
        parallelism = _parse_parameter(parts[3], MAX_LEGACY_SCRYPT_PARALLELISM)
        salt = _decode(parts[4])
        expected = _decode(parts[5])
        if not salt or not expected:
            return False
        actual = _derive(plain, salt, cost, block_size, parallelism, len(expected))
    except ValueError:
        # 参数非法、n 不是 2 的幂、超出内存上限时 hashlib 都抛 ValueError：哈希本身坏了，按不匹配处理
        return False
    return hmac.compare_digest(actual, expected)
