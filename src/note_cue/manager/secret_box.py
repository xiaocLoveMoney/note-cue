"""设置项里密钥的加密存储。

使用 Fernet（AES-128-CBC + HMAC-SHA256，带完整性校验）。加密密钥由 ``SESSION_SECRET`` 经 HKDF 派生，
不单独落盘：数据库文件被拷走也解不开；反过来，换了 ``SESSION_SECRET`` 之后已保存的密钥需要在看板上重填。
"""

import base64

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from note_cue.consts.setting_consts import FERNET_KEY_BYTES, SECRET_BOX_INFO, SECRET_BOX_SALT


class SecretDecryptError(Exception):
    """密文无法解密：被篡改，或主密钥已更换。"""


class SecretBox:
    """对称加密器。"""

    def __init__(self, master_secret: str) -> None:
        """
        Args:
            master_secret: 主密钥（``SESSION_SECRET``，来自环境变量）。
        """
        derived = HKDF(
            algorithm=hashes.SHA256(), length=FERNET_KEY_BYTES, salt=SECRET_BOX_SALT, info=SECRET_BOX_INFO
        ).derive(master_secret.encode("utf-8"))
        self._fernet = Fernet(base64.urlsafe_b64encode(derived))

    def encrypt(self, plaintext: str) -> str:
        """加密，返回可直接入库的 ASCII 字符串。"""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        """解密。

        Raises:
            SecretDecryptError: 密文无效或主密钥不匹配。
        """
        try:
            return self._fernet.decrypt(token).decode("utf-8")
        except InvalidToken as e:
            raise SecretDecryptError("stored secret cannot be decrypted") from e
