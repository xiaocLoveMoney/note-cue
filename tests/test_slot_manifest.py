"""槽位清单：合法清单逐字段解析，任何一处不合法都整份拒绝；0 号槽位只能由环境变量合成。"""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from note_cue.config import Settings
from note_cue.consts.slot_consts import LEGACY_SLOT_ID, MAX_MANIFEST_BYTES, MAX_SLOT_ID
from note_cue.main import load_slot_specs
from note_cue.manager.slot_manifest import ManifestError, legacy_slot_spec, load_manifest

DATA_ROOT = Path("data/llbot-slots")
EGRESS_ROOT = Path("data/proxy-slots")


def _slot(slot_id: int = 1, **changes: Any) -> dict[str, Any]:
    service = f"slot{slot_id}-llbot"
    entry = {
        "id": slot_id,
        "service": service,
        "webui_url": f"http://{service}:3080",
        "onebot_ws_url": f"ws://{service}:3001",
        "data_dir": f"data/llbot-slots/{slot_id}",
        "egress_dir": f"data/proxy-slots/{slot_id}",
    }
    return {**entry, **changes}


def _load(tmp_path: Path, document: Any):
    path = tmp_path / "slots.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
    return load_manifest(path, data_root=DATA_ROOT, egress_root=EGRESS_ROOT)


def _manifest(*slots: Any) -> dict[str, Any]:
    return {"version": 1, "slots": list(slots)}


def test_valid_manifest_is_parsed_and_sorted(tmp_path: Path) -> None:
    specs = _load(tmp_path, _manifest(_slot(2, egress_dir=None, reclaimable=False), _slot(1)))
    assert [spec.id for spec in specs] == [1, 2]
    first, second = specs
    assert first.service_name == "slot1-llbot" and first.webui_url == "http://slot1-llbot:3080"
    assert first.onebot_ws_url == "ws://slot1-llbot:3001" and first.data_dir == DATA_ROOT / "1"
    assert first.egress_dir == EGRESS_ROOT / "1" and first.has_egress and first.is_reclaimable
    assert second.egress_dir is None and not second.has_egress and not second.is_reclaimable


def test_empty_slot_list_and_max_id_are_valid(tmp_path: Path) -> None:
    assert _load(tmp_path, _manifest()) == []
    assert _load(tmp_path, _manifest(_slot(MAX_SLOT_ID)))[0].id == MAX_SLOT_ID


@pytest.mark.parametrize(
    ("changes", "hint"),
    [
        ({"id": LEGACY_SLOT_ID}, "id"),
        ({"id": MAX_SLOT_ID + 1}, "id"),
        ({"id": -1}, "id"),
        ({"id": True}, "id"),
        ({"id": "1"}, "id"),
        ({"service": "Slot1"}, "service"),
        ({"service": "-slot1"}, "service"),
        ({"service": "slot1\n"}, "service"),
        ({"service": "a" * 64}, "service"),
        ({"service": "llbot", "webui_url": "http://llbot:3080", "onebot_ws_url": "ws://llbot:3001"}, "reserved"),
        ({"webui_url": "https://slot1-llbot:3080"}, "webui_url"),
        ({"webui_url": "http://other:3080"}, "webui_url"),
        ({"webui_url": "http://slot1-llbot"}, "webui_url"),
        ({"webui_url": "http://slot1-llbot:99999"}, "webui_url"),
        ({"webui_url": "http://user@slot1-llbot:3080"}, "webui_url"),
        ({"webui_url": "http://slot1-llbot:3080/path"}, "webui_url"),
        ({"webui_url": "http://slot1-llbot:3080?x=1"}, "webui_url"),
        ({"onebot_ws_url": "wss://slot1-llbot:3001"}, "onebot_ws_url"),
        ({"onebot_ws_url": "ws://slot2-llbot:3001"}, "onebot_ws_url"),
        ({"onebot_ws_url": 3001}, "onebot_ws_url"),
        ({"data_dir": "data/llbot-slots/2"}, "data_dir"),
        ({"data_dir": "data/llbot-slots/../llbot-slots/1"}, "data_dir"),
        ({"data_dir": "/etc"}, "data_dir"),
        ({"data_dir": "data/llbot"}, "data_dir"),
        ({"data_dir": None}, "data_dir"),
        ({"egress_dir": "data/llbot-slots/1"}, "egress_dir"),
        ({"egress_dir": ""}, "egress_dir"),
        ({"reclaimable": "yes"}, "reclaimable"),
        ({"token": "x"}, "token"),
    ],
)
def test_invalid_slot_is_rejected(tmp_path: Path, changes: dict[str, Any], hint: str) -> None:
    with pytest.raises(ManifestError) as caught:
        _load(tmp_path, _manifest(_slot(**changes) if "id" not in changes else {**_slot(), **changes}))
    assert "slots[0]" in str(caught.value) and hint in str(caught.value)


@pytest.mark.parametrize("key", ["id", "service", "webui_url", "onebot_ws_url", "data_dir", "egress_dir"])
def test_missing_key_is_rejected(tmp_path: Path, key: str) -> None:
    entry = copy.deepcopy(_slot())
    del entry[key]
    with pytest.raises(ManifestError, match=key):
        _load(tmp_path, _manifest(entry))


@pytest.mark.parametrize(
    "document",
    [
        "not json",
        "[]",
        "null",
        {"slots": []},
        {"version": 2, "slots": []},
        {"version": True, "slots": []},
        {"version": 1},
        {"version": 1, "slots": {}},
        {"version": 1, "slots": [1]},
        {"version": 1, "slots": [], "extra": 1},
        " " * (MAX_MANIFEST_BYTES + 1),
        "[" * 200_000,
    ],
)
def test_malformed_document_is_rejected(tmp_path: Path, document: Any) -> None:
    with pytest.raises(ManifestError):
        _load(tmp_path, document)


def test_duplicates_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="duplicate id"):
        _load(tmp_path, _manifest(_slot(1), _slot(1)))
    shared = _slot(2, service="slot1-llbot", webui_url="http://slot1-llbot:3080", onebot_ws_url="ws://slot1-llbot:3001")
    with pytest.raises(ManifestError, match="duplicate service"):
        _load(tmp_path, _manifest(_slot(1), shared))


def test_missing_file_is_an_error_not_an_empty_manifest(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="FileNotFoundError"):
        load_manifest(tmp_path / "missing.json", data_root=DATA_ROOT, egress_root=EGRESS_ROOT)


def test_legacy_slot_comes_from_environment() -> None:
    settings = Settings(
        _env_file=None,
        llbot_webui_url="http://llbot:3080",
        onebot_ws_url="ws://llbot:3001",
        llbot_webui_password_file=Path("data/llbot/webui_token.txt"),
    )
    spec = legacy_slot_spec(settings)
    assert spec.id == LEGACY_SLOT_ID and spec.data_dir == Path("data/llbot")
    assert spec.webui_url == "http://llbot:3080" and spec.onebot_ws_url == "ws://llbot:3001"
    assert not spec.is_reclaimable and not spec.has_egress
    # 没配清单时只有 0 号；配了路径而文件不存在则启动失败
    assert load_slot_specs(settings) == [spec]
    with pytest.raises(ManifestError):
        load_slot_specs(settings.model_copy(update={"slot_manifest_path": "missing/slots.json"}))
