"""槽位清单：读取并严格校验 ``deploy/gen_slots.py`` 生成的 JSON，合成 0 号槽位。

整个文件有任何一处不合法就抛 ``ManifestError``、启动失败：当作空清单处理会把已分配的槽位都标成异常。
清单不含密钥，错误信息可以带出其中的取值。
"""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from note_cue.config import Settings
from note_cue.consts.slot_consts import (
    LEGACY_SLOT_ID,
    LEGACY_SLOT_SERVICE,
    MANIFEST_VERSION,
    MAX_MANIFEST_BYTES,
    MAX_SLOT_ID,
    MAX_SLOT_PATH_LENGTH,
    MAX_SLOT_URL_LENGTH,
)

SERVICE_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
"""compose 服务名必须整串匹配，用 ``fullmatch``。"""
WEBUI_SCHEME = "http"
ONEBOT_SCHEME = "ws"
PARENT_SEGMENT = ".."
ROOT_PATHS = frozenset({"", "/"})
MANIFEST_KEYS = frozenset({"version", "slots"})
REQUIRED_SLOT_KEYS = frozenset({"id", "service", "webui_url", "onebot_ws_url", "data_dir", "egress_dir"})
SLOT_KEYS = REQUIRED_SLOT_KEYS | {"reclaimable"}


class ManifestError(Exception):
    """槽位清单读不了或不合法；``str(e)`` 指出第一处错误。"""


@dataclass(frozen=True, slots=True)
class SlotSpec:
    """一个槽位的静态描述。

    Attributes:
        id: 槽位编号，0 是 owner 原有的 llbot。
        service_name: compose 服务名。
        webui_url: LLBot WebUI 地址。
        onebot_ws_url: OneBot 正向 WebSocket 地址。
        data_dir: LLBot 数据目录。
        egress_dir: 边车配置目录；None 表示不带边车。
        is_reclaimable: 是否可回收。
    """

    id: int
    service_name: str
    webui_url: str
    onebot_ws_url: str
    data_dir: Path
    egress_dir: Path | None
    is_reclaimable: bool = True

    @property
    def has_egress(self) -> bool:
        """是否带边车。"""
        return self.egress_dir is not None


def legacy_slot_spec(settings: Settings) -> SlotSpec:
    """0 号槽位：地址来自 ``LLBOT_WEBUI_URL`` / ``ONEBOT_WS_URL``，数据目录取口令文件所在目录，不可回收。"""
    return SlotSpec(
        id=LEGACY_SLOT_ID,
        service_name=LEGACY_SLOT_SERVICE,
        webui_url=settings.llbot_webui_url,
        onebot_ws_url=settings.onebot_ws_url,
        data_dir=settings.llbot_webui_password_file.parent,
        egress_dir=None,
        is_reclaimable=False,
    )


def load_manifest(path: Path, *, data_root: Path, egress_root: Path, max_slots: int | None = None) -> list[SlotSpec]:
    """读取并校验槽位清单（阻塞读文件，只在启动时调用一次）。

    Args:
        path: 清单路径。
        data_root: 各槽位的 ``data_dir`` 必须是它下面以编号命名的目录。
        egress_root: 各槽位的 ``egress_dir`` 必须是它下面以编号命名的目录。
        max_slots: 最多几个槽位，节点模式传 ``NODE_SLOT_LIMIT``；None 表示不限。

    Returns:
        按编号升序的槽位；不含 0 号。

    Raises:
        ManifestError: 文件不存在、读不了、过大、不是合法 JSON、槽位太多，或任何一个字段不合规。
    """
    document = _read_json(path)
    _check_keys(document, MANIFEST_KEYS, MANIFEST_KEYS, "manifest")
    if type(document["version"]) is not int or document["version"] != MANIFEST_VERSION:
        raise ManifestError(f"unsupported manifest version {document['version']!r}, expected {MANIFEST_VERSION}")
    entries = document["slots"]
    if not isinstance(entries, list):
        raise ManifestError("manifest: 'slots' must be a list")
    if max_slots is not None and len(entries) > max_slots:
        raise ManifestError(f"manifest: at most {max_slots} slots are allowed in node mode, got {len(entries)}")
    specs: dict[int, SlotSpec] = {}
    services: set[str] = set()
    for index, entry in enumerate(entries):
        spec = _parse_slot(entry, f"slots[{index}]", data_root, egress_root)
        if spec.id in specs:
            raise ManifestError(f"slots[{index}]: duplicate id {spec.id}")
        if spec.service_name in services:
            raise ManifestError(f"slots[{index}]: duplicate service {spec.service_name!r}")
        specs[spec.id] = spec
        services.add(spec.service_name)
    return [specs[slot_id] for slot_id in sorted(specs)]


def _read_json(path: Path) -> Any:
    try:
        with open(path, "rb") as file:
            raw = file.read(MAX_MANIFEST_BYTES + 1)
    except OSError as e:
        raise ManifestError(f"cannot read slot manifest {path}: {type(e).__name__}") from e
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"slot manifest {path} is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise ManifestError(f"slot manifest {path} is not valid UTF-8 JSON") from e


def _check_keys(value: Any, required: frozenset[str], allowed: frozenset[str], where: str) -> None:
    if not isinstance(value, dict):
        raise ManifestError(f"{where}: must be an object")
    missing = sorted(required - value.keys())
    if missing:
        raise ManifestError(f"{where}: missing key {missing[0]!r}")
    unknown = sorted(value.keys() - allowed)
    if unknown:
        raise ManifestError(f"{where}: unknown key {unknown[0]!r}")


def _parse_slot(entry: Any, where: str, data_root: Path, egress_root: Path) -> SlotSpec:
    _check_keys(entry, REQUIRED_SLOT_KEYS, SLOT_KEYS, where)
    slot_id = entry["id"]
    # bool 是 int 的子类，用 type 排除 true / false
    if type(slot_id) is not int or not LEGACY_SLOT_ID < slot_id <= MAX_SLOT_ID:
        raise ManifestError(f"{where}: id must be an integer between 1 and {MAX_SLOT_ID}, got {slot_id!r}")
    service = _text(entry, "service", where)
    if SERVICE_PATTERN.fullmatch(service) is None:
        raise ManifestError(f"{where}: invalid service name {service!r}")
    if service == LEGACY_SLOT_SERVICE:
        # 指到 owner 的容器上会让别的用户接管 owner 的 QQ
        raise ManifestError(f"{where}: service {service!r} is reserved for slot {LEGACY_SLOT_ID}")
    is_reclaimable = entry.get("reclaimable", True)
    if not isinstance(is_reclaimable, bool):
        raise ManifestError(f"{where}: 'reclaimable' must be a boolean")
    has_egress = entry["egress_dir"] is not None
    return SlotSpec(
        id=slot_id,
        service_name=service,
        webui_url=_url(entry, "webui_url", WEBUI_SCHEME, service, where),
        onebot_ws_url=_url(entry, "onebot_ws_url", ONEBOT_SCHEME, service, where),
        data_dir=_directory(entry, "data_dir", data_root, slot_id, where),
        egress_dir=_directory(entry, "egress_dir", egress_root, slot_id, where) if has_egress else None,
        is_reclaimable=is_reclaimable,
    )


def _text(entry: Mapping[str, Any], key: str, where: str) -> str:
    value = entry[key]
    if not isinstance(value, str) or not value:
        raise ManifestError(f"{where}: {key!r} must be a non-empty string")
    return value


def _url(entry: Mapping[str, Any], key: str, scheme: str, service: str, where: str) -> str:
    """地址只能是 ``<scheme>://<service>:<port>``：主机等于服务名，不带账号、路径、查询串与片段。"""
    value = _text(entry, key, where)
    if len(value) > MAX_SLOT_URL_LENGTH:
        raise ManifestError(f"{where}: {key!r} is too long")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as e:
        raise ManifestError(f"{where}: {key!r} is not a valid URL") from e
    if parts.scheme != scheme:
        raise ManifestError(f"{where}: {key!r} must use {scheme}://")
    if port is None or parts.netloc != f"{service}:{port}":
        raise ManifestError(f"{where}: {key!r} must point to {service}:<port>")
    if value.rstrip("/") != f"{scheme}://{service}:{port}" or parts.path not in ROOT_PATHS:
        raise ManifestError(f"{where}: {key!r} must not contain a path, query or fragment")
    return value.rstrip("/")


def _directory(entry: Mapping[str, Any], key: str, root: Path, slot_id: int, where: str) -> Path:
    """目录必须正好是 ``<root>/<编号>``；写法里不许出现 ``..``。"""
    value = _text(entry, key, where)
    path = Path(value)
    expected = root / str(slot_id)
    if len(value) > MAX_SLOT_PATH_LENGTH or PARENT_SEGMENT in path.parts or path != expected:
        raise ManifestError(f"{where}: {key!r} must be {expected.as_posix()!r}")
    return path
