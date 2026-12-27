#!/usr/bin/env python3
"""从已验签的发布清单取出本机架构的镜像引用，供 ``deploy/node/steps.sh`` 使用。

清单的签名与格式由更新程序核对过；这里只重新核对会拼进 docker 命令的部分。每行输出「镜像名 完整引用」。
退出码：0 成功；3 清单、版本或镜像前缀不对；4 没有这个架构的镜像。只用标准库，宿主机 Python 3.10 及以上可以运行。
"""

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

IMAGE_NAMES = ("note-cue", "llbot-slot", "proxy-slot", "caddy", "postgres")
MAX_MANIFEST_BYTES = 65536
MAX_PREFIX_LENGTH = 255
DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
PREFIX_PATTERN = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]([a-z0-9._-]*[a-z0-9])?)*")
"""与 ``note_cue_release.manifest`` 的规则相同。"""

EXIT_OK = 0
EXIT_INVALID = 3
EXIT_ARCH_UNSUPPORTED = 4


class InvalidManifestError(Exception):
    """清单不能用于这次部署。"""


class UnsupportedArchError(Exception):
    """清单里没有这个架构的镜像。"""


def image_references(path: Path, commit: str, arch: str, prefix: str) -> dict[str, str]:
    """读清单，返回镜像名到完整引用的映射。

    Raises:
        InvalidManifestError: 清单读不懂、版本不是 ``commit``，或摘要、前缀格式不对。
        UnsupportedArchError: 某个镜像没有 ``arch`` 的版本。
    """
    if len(prefix) > MAX_PREFIX_LENGTH or not PREFIX_PATTERN.fullmatch(prefix):
        raise InvalidManifestError("镜像仓库前缀格式不对")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        document = json.loads(raw) if len(raw) <= MAX_MANIFEST_BYTES else None
        manifest_commit, images = document["commit"], document["images"]
        digests = {name: dict(images[name]) for name in IMAGE_NAMES}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InvalidManifestError(f"清单读不懂：{type(error).__name__}") from error
    if manifest_commit != commit:
        raise InvalidManifestError("清单与要部署的版本不是同一个")
    if any(arch not in by_arch for by_arch in digests.values()):
        raise UnsupportedArchError(f"这个版本没有 {arch} 架构的镜像")
    if not all(DIGEST_PATTERN.fullmatch(str(by_arch[arch])) for by_arch in digests.values()):
        raise InvalidManifestError("镜像摘要格式不对")
    return {name: f"{prefix}/{name}@{by_arch[arch]}" for name, by_arch in digests.items()}


def main(argv: Sequence[str] | None = None) -> int:
    """命令行入口，返回退出码。"""
    parser = argparse.ArgumentParser(description="从发布清单取出镜像引用")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--arch", required=True)
    parser.add_argument("--prefix", required=True)
    args = parser.parse_args(argv)
    try:
        references = image_references(args.manifest, args.commit, args.arch, args.prefix)
    except InvalidManifestError as error:
        print(f"image_refs: {error}", file=sys.stderr)
        return EXIT_INVALID
    except UnsupportedArchError as error:
        print(f"image_refs: {error}", file=sys.stderr)
        return EXIT_ARCH_UNSUPPORTED
    for name, reference in references.items():
        print(name, reference)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
