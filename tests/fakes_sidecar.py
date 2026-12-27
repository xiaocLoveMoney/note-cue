"""假边车：读 ``egress.conf``，按 ``proxy-slot.md`` §3 的规则写 ``status.json``。

``step()`` 相当于边车的一次轮询；``run()`` 在后台反复调用它。可模拟「不响应」「代理不通」「口令被拒」「停止更新」。
"""

import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

from note_cue.clock import now_millis
from note_cue.consts.slot_consts import MAX_EGRESS_CONFIG_BYTES, SidecarMode, SidecarState
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.manager.egress_sidecar import SidecarStatus

CONFIG_FILE = "egress.conf"
STATUS_FILE = "status.json"
CONFIG_KEYS = frozenset({"mode", "proxy", "allow_private"})
ALLOW_PRIVATE_VALUE = "1"
PROXY_SCHEMES = frozenset({"http", "socks5", "socks5h"})
NO_EGRESS = "none"
NO_EGRESS_STATES = frozenset(
    {
        SidecarState.STARTING,
        SidecarState.PROXY_UNRESOLVABLE,
        SidecarState.PROXY_ADDRESS_BLOCKED,
        SidecarState.FIREWALL_ERROR,
    }
)
"""配置合法但出站仍全断的状态：``mode`` 报 ``none``（``proxy-slot.md`` §3.2）。"""
NO_PROXY_SHOWN_STATES = frozenset({SidecarState.STARTING, SidecarState.FIREWALL_ERROR})
"""其中连所配的代理地址也不给出的状态。"""
POLL_SECONDS = 0.01


class FakeSidecar:
    """一个槽位的假边车。

    Attributes:
        proxy_state: 配了代理时报告的状态，默认 ``active``；设成 ``proxy_unreachable`` 等模拟代理故障。
        is_responding: 为假时不读新配置、也不写状态（边车卡住或没在运行，``checked_at`` 停止更新）。
        applied: 依次生效过的配置原文（内容变化才记）。
    """

    def __init__(self, egress_dir: Path) -> None:
        self.egress_dir = egress_dir
        self.proxy_state = SidecarState.ACTIVE
        self.is_responding = True
        self.applied: list[bytes] = []
        self._state: SidecarState | None = None
        self._since = 0

    def step(self) -> None:
        """轮询一次：读配置、写状态。"""
        if not self.is_responding:
            return
        try:
            raw = (self.egress_dir / CONFIG_FILE).read_bytes()
        except FileNotFoundError:
            self._report(SidecarState.NO_CONFIG, NO_EGRESS, "", "")
            return
        if not self.applied or self.applied[-1] != raw:
            self.applied.append(raw)
        digest = hashlib.sha256(raw).hexdigest()
        try:
            values = parse_egress_config(raw)
        except ValueError as e:
            self._report(SidecarState.INVALID_CONFIG, NO_EGRESS, str(e), digest)
            return
        if values["mode"] == SidecarMode.DIRECT:
            self._report(SidecarState.DIRECT, SidecarMode.DIRECT, "", digest)
            return
        parts = urlsplit(values["proxy"])
        proxy = "" if self.proxy_state in NO_PROXY_SHOWN_STATES else f"{parts.scheme}://{parts.hostname}:{parts.port}"
        mode = NO_EGRESS if self.proxy_state in NO_EGRESS_STATES else SidecarMode.PROXY
        self._report(self.proxy_state, mode, "", digest, proxy)

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncIterator["FakeSidecar"]:
        """在后台持续轮询，退出时停止。"""

        async def poll() -> None:
            while True:
                self.step()
                await asyncio.sleep(POLL_SECONDS)

        task = asyncio.create_task(poll())
        try:
            yield self
        finally:
            task.cancel()
            await asyncio.wait([task])

    def _report(self, state: SidecarState, mode: str, detail: str, digest: str, proxy: str = "") -> None:
        now = now_millis() // MILLIS_PER_SECOND
        if state != self._state:
            self._state, self._since = state, now
        document = {
            "state": state.value,
            "mode": str(mode),
            "detail": detail,
            "proxy": proxy,
            "config_sha256": digest,
            "since": self._since,
            "checked_at": now,
        }
        temporary = self.egress_dir / f"{STATUS_FILE}.tmp"
        temporary.write_text(json.dumps(document), encoding="utf-8")
        temporary.replace(self.egress_dir / STATUS_FILE)


def parse_egress_config(raw: bytes) -> dict[str, str]:
    """按 ``proxy-slot.md`` §3.1 解析 ``egress.conf`` 的键值（代理地址只做基本检查）。

    Raises:
        ValueError: 内容不合规；提示里不含配置内容。
    """
    if len(raw) > MAX_EGRESS_CONFIG_BYTES:
        raise ValueError("config too large")
    text = raw.decode("utf-8")
    if any(ord(char) < 0x20 and char not in "\n\r\t" for char in text):
        raise ValueError("control character")
    values: dict[str, str] = {}
    for line in (item.strip() for item in text.split("\n")):
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or key not in CONFIG_KEYS or key in values:
            raise ValueError("unknown, duplicate or malformed key")
        values[key] = value.strip()
    if values.get("mode") not in (SidecarMode.DIRECT, SidecarMode.PROXY):
        raise ValueError("bad mode")
    if (values["mode"] == SidecarMode.PROXY) != ("proxy" in values):
        raise ValueError("proxy key does not match mode")
    if "allow_private" in values and (
        values["mode"] != SidecarMode.PROXY or values["allow_private"] != ALLOW_PRIVATE_VALUE
    ):
        raise ValueError("bad allow_private")
    if "proxy" in values:
        parts = urlsplit(values["proxy"])
        if parts.scheme not in PROXY_SCHEMES or not parts.hostname or parts.port is None:
            raise ValueError("bad proxy url")
    return values


class StubSlotEgress:
    """``SlotEgressService`` 的替身：只记录调用，不碰文件与 LLBot。给不测出口的用例（例如槽位生命周期）用。

    ``error`` 不为空时，写入类方法抛出它。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.error: Exception | None = None
        self.state = SidecarState.DIRECT

    def _record(self, action: str, target: int) -> None:
        self.calls.append((action, target))
        if self.error is not None:
            raise self.error

    async def on_proxy_changed(self, user_id: int) -> None:
        self._record("on_proxy_changed", user_id)

    async def on_role_changed(self, user_id: int) -> None:
        self._record("on_role_changed", user_id)

    async def sync_saved(self) -> int:
        self._record("sync_saved", 0)
        return 0

    async def write_for_slot(self, slot_id: int, user_id: int) -> SidecarStatus:
        self._record("write_for_slot", slot_id)
        return self._status()

    async def clear_for_slot(self, slot_id: int) -> None:
        self._record("clear_for_slot", slot_id)

    async def apply_builtin_proxy(self, slot_id: int, user_id: int) -> None:
        self._record("apply_builtin_proxy", slot_id)

    async def sidecar_status(self, user_id: int) -> SidecarStatus:
        self.calls.append(("sidecar_status", user_id))
        return self._status()

    async def retry_pending(self) -> int:
        self._record("retry_pending", 0)
        return 0

    def _status(self) -> SidecarStatus:
        now = now_millis()
        return SidecarStatus(self.state, self.state.value, "", "", "", now, now)
