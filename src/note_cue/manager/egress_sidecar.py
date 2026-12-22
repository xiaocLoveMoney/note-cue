"""出口边车的配置与状态文件：写 ``egress.conf``、读 ``status.json``。格式以 ``proxy-slot.md`` §3 为准。

``egress.conf`` 含代理口令：只写 0600 的文件、只用原子替换，异常与日志里不出现文件内容。
读写文件的函数都会阻塞，异步代码里经 ``asyncio.to_thread`` 调用。
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from note_cue.clock import now_millis
from note_cue.consts.slot_consts import (
    EGRESS_CONFIG_MODE,
    EGRESS_DIR_MODE,
    EGRESS_STATUS_POLL_SECONDS,
    MAX_EGRESS_CONFIG_BYTES,
    MAX_SIDECAR_STATUS_BYTES,
    SIDECAR_STALE_SECONDS,
    SidecarMode,
    SidecarState,
)
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.manager.egress import InvalidProxyError, ProxyConfig, parse_proxy_url

logger = logging.getLogger(__name__)

EGRESS_CONFIG_NAME = "egress.conf"
EGRESS_TEMP_NAME = "egress.conf.tmp"
"""临时文件用固定名字：进程中途退出留下的残留（含口令）会被下一次写入或删除清掉。"""
SIDECAR_STATUS_NAME = "status.json"
ALLOW_PRIVATE_LINE = "allow_private=1"
SIDECAR_HOST_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
MAX_SIDECAR_HOST_LENGTH = 253
MAX_SIDECAR_CREDENTIAL_BYTES = 255
FIRST_PRINTABLE_CODE = 0x20
DELETE_CODE = 0x7F
IPV6_SEPARATOR = ":"
OPEN_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
OPEN_STATUS_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

IPV6_UNSUPPORTED_MESSAGE = "QQ 槽位的出口不支持 IPv6 代理地址，请改用 IPv4 地址或主机名"
HOST_UNSUPPORTED_MESSAGE = "QQ 槽位的出口只支持由字母、数字、点和连字符组成的代理主机名"
CREDENTIALS_INCOMPLETE_MESSAGE = "QQ 槽位的出口要求代理的用户名和口令要么都填，要么都不填"
CREDENTIALS_UNSUPPORTED_MESSAGE = f"代理的用户名和口令各不能超过 {MAX_SIDECAR_CREDENTIAL_BYTES} 字节，也不能含控制字符"
"""以上几句直接展示给用户，不回显填写的内容。"""

READY_STATES: dict[SidecarMode, SidecarState] = {
    SidecarMode.DIRECT: SidecarState.DIRECT,
    SidecarMode.PROXY: SidecarState.ACTIVE,
}
"""各模式下表示「已生效且可用」的状态。"""


class SidecarConfigError(Exception):
    """代理设置不符合边车的格式要求，或配置文件写不进去；异常信息不含代理口令。"""


@dataclass(frozen=True, slots=True)
class SidecarConfig:
    """要写进 ``egress.conf`` 的内容。``proxy_url`` 可能带口令，不进 repr。

    ``is_private_allowed`` 只能对 owner 为真：允许边车去连内网、本机等受限网段里的代理。
    """

    mode: SidecarMode
    proxy_url: str = field(default="", repr=False)
    is_private_allowed: bool = False


@dataclass(frozen=True, slots=True)
class SidecarStatus:
    """``status.json`` 的内容；时间已从秒换算成毫秒。

    Attributes:
        state: 边车状态；不认识的取值为 None。
        mode: 当前生效的模式（``direct`` / ``proxy`` / ``none``）。
        detail: 非正常状态的原因（边车给出的固定英文短语）。
        proxy_masked: 不含账号口令的代理地址。
        config_sha256: 边车最近一次读到的 ``egress.conf`` 的 SHA-256。
        since_millis: 进入当前状态的时间。
        checked_at_millis: 最近一次检查的时间。
    """

    state: SidecarState | None
    mode: str
    detail: str
    proxy_masked: str
    config_sha256: str
    since_millis: int
    checked_at_millis: int

    def is_stale(self, now_millis: int) -> bool:
        """``checked_at`` 超过 ``SIDECAR_STALE_SECONDS`` 没更新：边车不在运行。"""
        return now_millis - self.checked_at_millis > SIDECAR_STALE_SECONDS * MILLIS_PER_SECOND

    def is_ready(self, mode: SidecarMode) -> bool:
        """是否已按给定模式生效且可用：``direct`` 对应 ``direct``，``proxy`` 对应 ``active``。"""
        return self.state == READY_STATES[mode]


def check_sidecar_compatible(config: ProxyConfig) -> None:
    """按 ``proxy-slot.md`` §3.1 检查代理地址能否写给边车。

    协议与端口范围已由 ``parse_proxy_url`` 保证。

    Raises:
        SidecarConfigError: 不兼容，例如 IPv6 主机、只有用户名没有口令；``str(e)`` 可直接展示。
    """
    if IPV6_SEPARATOR in config.host:
        raise SidecarConfigError(IPV6_UNSUPPORTED_MESSAGE)
    if len(config.host) > MAX_SIDECAR_HOST_LENGTH or SIDECAR_HOST_PATTERN.fullmatch(config.host) is None:
        raise SidecarConfigError(HOST_UNSUPPORTED_MESSAGE)
    if bool(config.username) != bool(config.password):
        raise SidecarConfigError(CREDENTIALS_INCOMPLETE_MESSAGE)
    if not all(_is_credential_supported(value) for value in (config.username, config.password)):
        raise SidecarConfigError(CREDENTIALS_UNSUPPORTED_MESSAGE)


def _is_credential_supported(value: str) -> bool:
    if any(ord(char) < FIRST_PRINTABLE_CODE or ord(char) == DELETE_CODE for char in value):
        return False
    try:
        return len(value.encode("utf-8")) <= MAX_SIDECAR_CREDENTIAL_BYTES
    except UnicodeEncodeError:
        return False


def build_proxy_url(config: ProxyConfig) -> str:
    """拼出带认证信息的代理地址，账号口令按 RFC 3986 百分号编码；结果含口令，不得写日志。"""
    if not config.username and not config.password:
        return config.masked
    credentials = f"{quote(config.username, safe='')}:{quote(config.password, safe='')}@"
    return config.masked.replace("://", f"://{credentials}", 1)


def render_config(config: SidecarConfig) -> bytes:
    """校验后生成 ``egress.conf`` 的内容，账号口令按百分号编码。

    Raises:
        SidecarConfigError: 不兼容或超过 ``MAX_EGRESS_CONFIG_BYTES``。
    """
    lines = [f"mode={config.mode.value}"]
    if config.mode == SidecarMode.PROXY:
        try:
            proxy = parse_proxy_url(config.proxy_url)
        except InvalidProxyError as e:
            # 原始的解析错误可能带着地址片段，不接进异常链
            raise SidecarConfigError(str(e)) from None
        check_sidecar_compatible(proxy)
        lines.append(f"proxy={build_proxy_url(proxy)}")
        if config.is_private_allowed:
            lines.append(ALLOW_PRIVATE_LINE)
    elif config.proxy_url:
        raise SidecarConfigError("direct mode must not carry a proxy")
    content = ("\n".join(lines) + "\n").encode("utf-8")
    if len(content) > MAX_EGRESS_CONFIG_BYTES:
        raise SidecarConfigError("egress config is too large")
    return content


def write_config(egress_dir: Path, config: SidecarConfig) -> str:
    """原子写入 ``egress.conf``（0600），返回内容的 SHA-256 十六进制。失败时原来的文件保持不变。

    同一个目录的写入与删除由调用方串行化。

    Raises:
        SidecarConfigError: 内容不合规、目标是符号链接或写入失败。
    """
    content = render_config(config)
    target, temporary = egress_dir / EGRESS_CONFIG_NAME, egress_dir / EGRESS_TEMP_NAME
    try:
        _secure_dir(egress_dir)
        if target.is_symlink():
            raise SidecarConfigError("egress config is a symlink, refusing to write")
        temporary.unlink(missing_ok=True)
        try:
            _write_private(temporary, content)
            os.replace(temporary, target)
        finally:
            # 替换成功后已不存在；失败时不能把口令留在临时文件里
            temporary.unlink(missing_ok=True)
        _fsync_dir(egress_dir)
    except OSError as e:
        raise SidecarConfigError(f"cannot write egress config: {type(e).__name__}") from e
    return hashlib.sha256(content).hexdigest()


def read_config(egress_dir: Path) -> bytes | None:
    """读 ``egress.conf`` 原文，用来判断要不要重写；内容含口令，不能进日志。

    没有文件、不是普通文件、过大或读不了时返回 None。
    """
    try:
        descriptor = os.open(egress_dir / EGRESS_CONFIG_NAME, OPEN_STATUS_FLAGS)
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return None
            content = file.read(MAX_EGRESS_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning("cannot read egress config, error=%s", type(e).__name__)
        return None
    return content if len(content) <= MAX_EGRESS_CONFIG_BYTES else None


def _secure_dir(egress_dir: Path) -> None:
    """目录必须是真实目录，权限统一成 ``EGRESS_DIR_MODE``。"""
    info = os.lstat(egress_dir)
    if not stat.S_ISDIR(info.st_mode):
        raise SidecarConfigError("egress dir is not a directory")
    if stat.S_IMODE(info.st_mode) != EGRESS_DIR_MODE:
        os.chmod(egress_dir, EGRESS_DIR_MODE)


def _write_private(path: Path, content: bytes) -> None:
    descriptor = os.open(path, OPEN_TEMP_FLAGS, EGRESS_CONFIG_MODE)
    with os.fdopen(descriptor, "wb") as file:
        os.fchmod(file.fileno(), EGRESS_CONFIG_MODE)
        file.write(content)
        file.flush()
        os.fsync(file.fileno())


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def remove_config(egress_dir: Path) -> None:
    """删除 ``egress.conf`` 与残留的临时文件，槽位随之断网；文件本来就没有也算成功。

    ``egress.conf`` 是符号链接时只删链接本身。

    Raises:
        SidecarConfigError: 删除失败。
    """
    try:
        (egress_dir / EGRESS_CONFIG_NAME).unlink(missing_ok=True)
        (egress_dir / EGRESS_TEMP_NAME).unlink(missing_ok=True)
    except OSError as e:
        raise SidecarConfigError(f"cannot remove egress config: {type(e).__name__}") from e


def read_status(egress_dir: Path) -> SidecarStatus | None:
    """读 ``status.json``；不存在、读不了、过大或不是合法 JSON 对象时返回 None。"""
    try:
        descriptor = os.open(egress_dir / SIDECAR_STATUS_NAME, OPEN_STATUS_FLAGS)
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                logger.warning("sidecar status is not a regular file")
                return None
            raw = file.read(MAX_SIDECAR_STATUS_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as e:
        logger.warning("cannot read sidecar status, error=%s", type(e).__name__)
        return None
    if len(raw) > MAX_SIDECAR_STATUS_BYTES:
        logger.warning("sidecar status is too large")
        return None
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError) as e:
        logger.warning("sidecar status is not valid json, error=%s", type(e).__name__)
        return None
    return _parse_status(document) if isinstance(document, dict) else None


def _parse_status(document: dict[str, Any]) -> SidecarStatus:
    state = _text(document, "state")
    return SidecarStatus(
        state=SidecarState(state) if state in set(SidecarState) else None,
        mode=_text(document, "mode"),
        detail=_text(document, "detail"),
        proxy_masked=_text(document, "proxy"),
        config_sha256=_text(document, "config_sha256"),
        since_millis=_seconds_to_millis(document, "since"),
        checked_at_millis=_seconds_to_millis(document, "checked_at"),
    )


def _text(document: dict[str, Any], key: str) -> str:
    value = document.get(key)
    return value if isinstance(value, str) else ""


def _seconds_to_millis(document: dict[str, Any], key: str) -> int:
    value = document.get(key)
    is_seconds = isinstance(value, int) and not isinstance(value, bool)
    return value * MILLIS_PER_SECOND if is_seconds else 0


async def wait_applied(egress_dir: Path, config_sha256: str, timeout_seconds: float) -> SidecarStatus:
    """等边车读到指定内容：摘要相等且状态不是 ``starting`` 即返回，不要求代理可用。

    ``checked_at`` 已经过期的状态不算数：边车停了之后，旧文件里的摘要也可能恰好相等。

    Raises:
        TimeoutError: 超时仍没生效。
    """
    async with asyncio.timeout(timeout_seconds):
        while True:
            status = await asyncio.to_thread(read_status, egress_dir)
            if status is not None and _is_applied(status, config_sha256):
                return status
            await asyncio.sleep(EGRESS_STATUS_POLL_SECONDS)


def _is_applied(status: SidecarStatus, config_sha256: str) -> bool:
    is_same_config = status.config_sha256 == config_sha256
    return is_same_config and status.state != SidecarState.STARTING and not status.is_stale(now_millis())
