"""设置项里密钥的加密存储。

使用 Fernet（AES-128-CBC + HMAC-SHA256，带完整性校验）。加密密钥由 ``SESSION_SECRET`` 经 HKDF 派生，
不单独落盘：数据库文件被拷走也解不开；反过来，换了 ``SESSION_SECRET`` 之后已保存的密钥需要在看板上重填。

多用户：个人密钥（模型 key、Bark key、个人 SMTP 口令、TOTP 密钥、代理地址）一律用 ``for_user(user_id)``
派生出的按用户密钥加解密，一个用户的密文用别人的密钥解不开；全局密钥只用于系统设置。
"""

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from note_cue.consts.setting_consts import (
    FERNET_KEY_BYTES,
    SECRET_BOX_INFO,
    SECRET_BOX_SALT,
    USER_SECRET_BOX_INFO_PREFIX,
)


class SecretDecryptError(Exception):
    """密文无法解密：被篡改，或主密钥已更换，或不是这个用户的密文。"""


def _derive_fernet(master: bytes, info: bytes) -> Fernet:
    derived = HKDF(algorithm=hashes.SHA256(), length=FERNET_KEY_BYTES, salt=SECRET_BOX_SALT, info=info).derive(master)
    return Fernet(base64.urlsafe_b64encode(derived))


class SecretBox:
    """对称加密器。"""

    def __init__(self, master_material: str, *, info: bytes = SECRET_BOX_INFO) -> None:
        """
        Args:
            master_material: 主密钥 (环境变量 SESSION_SECRET 的值)。
            info: HKDF 的上下文信息；缺省为全局（系统设置）用途，按用户的实例由 ``for_user`` 创建。
        """
        self._master = master_material.encode("utf-8")
        self._fernet = _derive_fernet(self._master, info)

    def __repr__(self) -> str:
        """不在 repr 里带任何密钥材料。"""
        return f"{type(self).__name__}()"

    def for_user(self, user_id: int) -> "SecretBox":
        """该用户专用的加密器：同一主密钥、不同的 HKDF 上下文，用户之间的密文互相解不开。

        Args:
            user_id: 用户 id。
        """
        info = USER_SECRET_BOX_INFO_PREFIX + str(user_id).encode("ascii")
        return SecretBox(self._master.decode("utf-8"), info=info)

    def encrypt(self, plaintext: str) -> str:
        """加密，返回可直接入库的 ASCII 字符串。"""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        """解密。

        Raises:
            SecretDecryptError: 密文无效、主密钥不匹配，或不是这个用户的密文。
        """
        try:
            return self._fernet.decrypt(token).decode("utf-8")
        except InvalidToken as e:
            raise SecretDecryptError("stored secret cannot be decrypted") from e
