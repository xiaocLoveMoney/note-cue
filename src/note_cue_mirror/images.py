"""把镜像按摘要从上游复制进常驻仓库，以及查询与删除。

复制交给 ``skopeo``：普通账号就能运行，不需要 Docker 权限；摘要保不住时它会直接失败。
"""

import subprocess
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException
from typing import Any

from note_cue_mirror.consts import IMAGE_COPY_RETRIES, IMAGE_COPY_TIMEOUT_SECONDS, REGISTRY_TIMEOUT_SECONDS
from note_cue_mirror.errors import ImageCopyError, RegistryError
from note_cue_release.consts import IMAGE_NAMES
from note_cue_release.patterns import IMAGE_DIGEST_PATTERN

_SKOPEO = "skopeo"
_MAX_STDERR_LENGTH = 500
_HTTP_OK = 200
_HTTP_ACCEPTED = 202
_HTTP_NOT_FOUND = 404
# 不带这些类型时，仓库会对 OCI 格式的清单返回 404，把已有的镜像说成没有
_MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    )
)


class ImageRegistry:
    """常驻仓库，以及往里复制镜像的来源。

    Args:
        upstream_prefix: 上游的镜像前缀，如 ``ghcr.io/example``。
        pinned_prefix: 常驻仓库的镜像前缀，如 ``127.0.0.1:5010/example``，只走 HTTP。
        run: 运行外部命令的函数，参数同 ``subprocess.run``。
    """

    def __init__(self, upstream_prefix: str, pinned_prefix: str, run: Callable[..., Any] = subprocess.run) -> None:
        self._upstream_prefix = upstream_prefix
        self._pinned_prefix = pinned_prefix
        self._address, _, self._repository = pinned_prefix.partition("/")
        self._run = run

    def has(self, name: str, digest: str) -> bool:
        """常驻仓库里有没有这个镜像。

        Raises:
            RegistryError: 连不上，或返回 200、404 之外的状态。
        """
        status = self._request("HEAD", name, digest)
        if status not in (_HTTP_OK, _HTTP_NOT_FOUND):
            raise RegistryError(f"常驻仓库查询 {name}@{digest} 时返回 HTTP {status}")
        return status == _HTTP_OK

    def copy(self, name: str, digest: str) -> None:
        """从上游复制一个镜像，摘要不变。

        Raises:
            ImageCopyError: ``skopeo`` 缺失、超时或失败。
        """
        _require_known(name, digest)
        command = [
            *(_SKOPEO, "--insecure-policy", "copy", "--preserve-digests"),
            *("--src-no-creds", "--dest-no-creds", "--dest-tls-verify=false"),
            *("--retry-times", str(IMAGE_COPY_RETRIES)),
            f"docker://{self._upstream_prefix}/{name}@{digest}",
            f"docker://{self._pinned_prefix}/{name}@{digest}",
        ]
        try:
            result = self._run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=IMAGE_COPY_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ImageCopyError(f"复制 {name}@{digest} 超过 {IMAGE_COPY_TIMEOUT_SECONDS} 秒") from error
        except OSError as error:
            raise ImageCopyError(f"无法运行 {_SKOPEO}：{error}") from error
        if result.returncode != 0:
            # 原因在最后几行；外来内容转义后再进日志
            detail = ascii(result.stderr.decode("utf-8", errors="replace").strip()[-_MAX_STDERR_LENGTH:])
            raise ImageCopyError(f"复制 {name}@{digest} 失败（{_SKOPEO} 退出码 {result.returncode}）：{detail}")

    def delete(self, name: str, digest: str) -> None:
        """从常驻仓库删除一个镜像；本来就没有也算成功。占用的磁盘要等垃圾回收才释放。

        Raises:
            RegistryError: 连不上，或仓库拒绝删除。
        """
        status = self._request("DELETE", name, digest)
        if status not in (_HTTP_ACCEPTED, _HTTP_NOT_FOUND):
            raise RegistryError(f"常驻仓库删除 {name}@{digest} 时返回 HTTP {status}")

    def _request(self, method: str, name: str, digest: str) -> int:
        """对一份镜像清单发请求，返回状态码。直接连接，不读代理设置，也不跟随跳转。"""
        _require_known(name, digest)
        connection = HTTPConnection(self._address, timeout=REGISTRY_TIMEOUT_SECONDS)
        try:
            path = f"/v2/{self._repository}/{name}/manifests/{digest}"
            connection.request(method, path, headers={"Accept": _MANIFEST_TYPES})
            return connection.getresponse().status
        except (OSError, HTTPException) as error:
            raise RegistryError(f"连不上常驻仓库 {self._address}：{type(error).__name__}") from error
        finally:
            connection.close()


def _require_known(name: str, digest: str) -> None:
    """名字与摘要会拼进网址与命令行，用之前再核对一次。"""
    if name not in IMAGE_NAMES or not IMAGE_DIGEST_PATTERN.fullmatch(digest):
        raise ValueError(f"镜像名或摘要不对：{ascii(name)} {ascii(digest)}")
