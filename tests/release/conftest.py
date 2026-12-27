"""发布清单与签名测试的公共夹具。要能在 Python 3.10 下单独运行，只依赖标准库、pytest 与 ``note_cue_release``。"""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from note_cue_release.consts import ARCHITECTURES, IMAGE_NAMES, SIGNATURE_NAMESPACE, SIGNER_IDENTITY

DIGEST_HEX_LENGTH = 64
COMMIT_HEX_LENGTH = 40
KEYGEN_TIMEOUT_SECONDS = 30


def make_document() -> dict[str, Any]:
    """一份合法的清单内容；每个镜像的摘要各不相同，取错架构或名字时测试能发现。"""
    digits = iter("0123456789")
    return {
        "format": 1,
        "version": "v1.4.0",
        "sequence": 12,
        "min_sequence": 5,
        "security_sequence": 11,
        "commit": "a" * COMMIT_HEX_LENGTH,
        "created_at": "2027-01-10T08:00:00Z",
        "images": {
            name: {arch: f"sha256:{next(digits) * DIGEST_HEX_LENGTH}" for arch in ARCHITECTURES} for name in IMAGE_NAMES
        },
        "files": {
            "bundle.tar.gz": {"sha256": "b" * DIGEST_HEX_LENGTH, "size": 123456},
            "install.sh": {"sha256": "c" * DIGEST_HEX_LENGTH, "size": 23456},
        },
        "notes": "修复若干问题。\n新增「系统更新」页。",
    }


def encode(document: Any) -> bytes:
    """按 UTF-8 JSON 编码。"""
    return json.dumps(document, ensure_ascii=False).encode()


class SigningKey:
    """临时生成的签名密钥对。"""

    def __init__(self, directory: Path, name: str, passphrase: str = "") -> None:
        self.path = directory / name
        subprocess.run(  # noqa: S603
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", passphrase, "-C", name, "-f", str(self.path)],  # noqa: S607
            check=True,
            capture_output=True,
            timeout=KEYGEN_TIMEOUT_SECONDS,
        )
        key_type, key_data = self.path.with_suffix(".pub").read_text(encoding="utf-8").split()[:2]
        self.public_key = f"{key_type} {key_data}"

    def allowed_line(self, identity: str = SIGNER_IDENTITY) -> str:
        """``allowed_signers`` 里的一行，格式与 ``deploy/node/allowed_signers`` 相同。"""
        return f'{identity} namespaces="{SIGNATURE_NAMESPACE}" {self.public_key}\n'


@pytest.fixture
def document() -> dict[str, Any]:
    """可随意改动的清单内容。"""
    return make_document()


@pytest.fixture(scope="session")
def signing_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    """当前使用的签名密钥。"""
    return SigningKey(tmp_path_factory.mktemp("key"), "current")


@pytest.fixture(scope="session")
def other_key(tmp_path_factory: pytest.TempPathFactory) -> SigningKey:
    """另一把签名密钥。"""
    return SigningKey(tmp_path_factory.mktemp("key"), "other")
