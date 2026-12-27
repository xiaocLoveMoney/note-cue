"""槽位生成脚本 ``deploy/gen_slots.py``：compose 结构、清单往返、重复运行一致、已有文件保护。不调用 docker。"""

import importlib
import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from note_cue.config import DEFAULT_EGRESS_DATA_ROOT, DEFAULT_SLOT_DATA_ROOT
from note_cue.consts import slot_consts
from note_cue.manager.slot_manifest import load_manifest

DEPLOY_DIR = Path(__file__).parents[1] / "deploy"
EXAMPLE_FILE = DEPLOY_DIR / "compose.slots.example.yaml"
EXAMPLE_COUNT = 2
OTHER_UID = 501

sys.path.insert(0, str(DEPLOY_DIR))
gen_slots = importlib.import_module("gen_slots")


@pytest.fixture
def deploy_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """空的部署目录，并切换为当前目录。"""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _compose(count: int = EXAMPLE_COUNT, *, has_egress: bool = True) -> dict[str, Any]:
    return yaml.safe_load(gen_slots.render_compose(gen_slots.plan_slots(count, has_egress=has_egress)))


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_constants_match_application() -> None:
    assert slot_consts.MANIFEST_VERSION == gen_slots.MANIFEST_VERSION
    assert slot_consts.MAX_SLOT_ID == gen_slots.MAX_SLOT_ID
    assert slot_consts.NODE_SLOT_LIMIT == gen_slots.NODE_SLOT_LIMIT
    assert slot_consts.LEGACY_SLOT_ID + 1 == gen_slots.MIN_SLOT_ID
    assert slot_consts.SLOT_ONEBOT_WS_PORT == gen_slots.ONEBOT_WS_PORT
    assert slot_consts.EGRESS_DIR_MODE == gen_slots.PRIVATE_DIR_MODE
    assert Path(gen_slots.SLOT_DATA_ROOT) == DEFAULT_SLOT_DATA_ROOT
    assert Path(gen_slots.EGRESS_DATA_ROOT) == DEFAULT_EGRESS_DATA_ROOT


def test_llbot_service_is_unprivileged_and_behind_sidecar() -> None:
    llbot = _compose()["services"]["slot1-llbot"]
    assert llbot["user"] == "1000:1000"
    assert llbot["cap_drop"] == ["NET_RAW"]
    assert "cap_add" not in llbot
    assert llbot["build"]["context"] == "./deploy/llbot-slot"
    assert llbot["network_mode"] == "service:slot1-egress"
    assert llbot["depends_on"] == {"slot1-egress": {"condition": "service_healthy", "restart": True}}
    assert llbot["volumes"] == ["./data/llbot-slots/1:/app/llbot/data:rw"]
    # 只有这四个变量，尤其不能有 ONEBOT_WS_TOKEN
    assert llbot["environment"] == {
        "WEBUI_PORT": "3080",
        "NTQQ_MODE": "direct",
        "ONEBOT_WS_HOST": "0.0.0.0",  # noqa: S104 -- 容器内监听地址
        "ONEBOT_WS_PORT": "3001",
    }


def test_sidecar_service() -> None:
    services = _compose()["services"]
    egress, llbot = services["slot2-egress"], services["slot2-llbot"]
    assert egress["cap_drop"] == ["ALL"]
    assert egress["cap_add"] == ["NET_ADMIN", "DAC_OVERRIDE", "SETUID", "SETGID", "KILL"]
    assert egress["security_opt"] == llbot["security_opt"] == ["no-new-privileges:true"]
    assert egress["build"]["context"] == "./deploy/proxy-slot"
    assert "APT_MIRROR" in egress["build"]["args"]
    assert egress["networks"]["default"]["aliases"] == ["slot2-llbot"]
    assert egress["volumes"] == ["./data/proxy-slots/2:/proxy-slot"]


@pytest.mark.parametrize("has_egress", [True, False])
def test_no_service_publishes_ports_or_carries_token(has_egress: bool) -> None:
    services = _compose(has_egress=has_egress)["services"]
    assert len(services) == EXAMPLE_COUNT * (2 if has_egress else 1)
    for service in services.values():
        assert "ports" not in service
        assert service["profiles"] == ["llbot"]
        assert "ONEBOT_WS_TOKEN" not in service.get("environment", {})


def test_no_egress_slot_uses_own_network() -> None:
    llbot = _compose(1, has_egress=False)["services"]["slot1-llbot"]
    assert "network_mode" not in llbot
    assert "depends_on" not in llbot


@pytest.mark.parametrize("has_egress", [True, False])
def test_manifest_round_trip_through_application_loader(deploy_root: Path, has_egress: bool) -> None:
    arguments = ["--count", "3", "--start", "4"] + ([] if has_egress else ["--no-egress"])
    assert gen_slots.main(arguments) == gen_slots.EXIT_OK

    specs = load_manifest(
        Path(gen_slots.DEFAULT_MANIFEST), data_root=DEFAULT_SLOT_DATA_ROOT, egress_root=DEFAULT_EGRESS_DATA_ROOT
    )
    assert [spec.id for spec in specs] == [4, 5, 6]
    first = specs[0]
    assert first.service_name == "slot4-llbot"
    assert first.webui_url == "http://slot4-llbot:3080"
    assert first.onebot_ws_url == "ws://slot4-llbot:3001"
    assert first.is_reclaimable
    assert all(spec.has_egress is has_egress for spec in specs)

    services = yaml.safe_load(Path(gen_slots.DEFAULT_OUTPUT).read_text(encoding="utf-8"))["services"]
    for spec in specs:
        # 清单里的目录就是 compose 挂载的目录，且已经建好
        assert services[spec.service_name]["volumes"] == [f"./{spec.data_dir}:/app/llbot/data:rw"]
        assert (deploy_root / spec.data_dir).is_dir()
        if spec.egress_dir is not None:
            assert (deploy_root / spec.egress_dir).is_dir()


def test_default_count_and_max_manifest_fit_loader(deploy_root: Path) -> None:
    assert gen_slots.main([]) == gen_slots.EXIT_OK
    manifest = json.loads(Path(gen_slots.DEFAULT_MANIFEST).read_text(encoding="utf-8"))
    assert len(manifest["slots"]) == gen_slots.DEFAULT_SLOT_COUNT
    largest = gen_slots.render_manifest(gen_slots.plan_slots(gen_slots.MAX_SLOT_ID))
    assert len(largest.encode()) <= slot_consts.MAX_MANIFEST_BYTES


def test_directories_are_private_and_egress_conf_absent(deploy_root: Path) -> None:
    egress_dir = deploy_root / "data/proxy-slots/1"
    egress_dir.mkdir(parents=True, mode=0o755)
    assert gen_slots.main(["--count", "1"]) == gen_slots.EXIT_OK
    assert _mode(egress_dir) == gen_slots.PRIVATE_DIR_MODE
    assert _mode(deploy_root / "data/llbot-slots/1") == gen_slots.PRIVATE_DIR_MODE
    assert _mode(deploy_root / gen_slots.DEFAULT_MANIFEST) == gen_slots.GENERATED_FILE_MODE
    assert list(egress_dir.iterdir()) == []


def test_rerun_is_identical_and_keeps_slot_data(deploy_root: Path) -> None:
    outputs = [deploy_root / gen_slots.DEFAULT_OUTPUT, deploy_root / gen_slots.DEFAULT_MANIFEST]
    assert gen_slots.main(["--count", "2"]) == gen_slots.EXIT_OK
    session = deploy_root / "data/llbot-slots/1/session"
    session.write_text("kept", encoding="utf-8")
    before = [path.read_bytes() for path in outputs]
    assert gen_slots.main(["--count", "2"]) == gen_slots.EXIT_OK
    assert [path.read_bytes() for path in outputs] == before
    assert session.read_text(encoding="utf-8") == "kept"


def test_example_file_is_current_output() -> None:
    expected = gen_slots.render_compose(gen_slots.plan_slots(EXAMPLE_COUNT))
    assert EXAMPLE_FILE.read_text(encoding="utf-8") == expected, "重新运行 gen_slots.py 更新示例输出"


def test_dropped_slots_are_warned(deploy_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gen_slots.main(["--count", "3"])
    assert capsys.readouterr().err == ""
    assert gen_slots.main(["--count", "1"]) == gen_slots.EXIT_OK
    assert "2、3" in capsys.readouterr().err
    assert (deploy_root / "data/llbot-slots/3").is_dir()


@pytest.mark.parametrize(("uid", "is_printed"), [(OTHER_UID, True), (gen_slots.SLOT_UID, False)])
def test_chown_command_is_printed_for_other_users(
    deploy_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], uid: int, is_printed: bool
) -> None:
    monkeypatch.setattr(gen_slots.os, "getuid", lambda: uid)
    gen_slots.main(["--count", "1"])
    output = capsys.readouterr().out
    assert ("chown -R 1000:1000 data/llbot-slots data/proxy-slots" in output) is is_printed


@pytest.mark.parametrize(
    "arguments", [["--count", "0"], ["--start", "0"], ["--count", "2", "--start", str(gen_slots.MAX_SLOT_ID)]]
)
def test_out_of_range_ids_are_rejected(deploy_root: Path, arguments: list[str]) -> None:
    assert gen_slots.main(arguments) == gen_slots.EXIT_FAILED
    assert list(deploy_root.iterdir()) == []


def test_foreign_files_are_not_overwritten(deploy_root: Path) -> None:
    compose = deploy_root / "compose.yaml"
    compose.write_text("services: {}\n", encoding="utf-8")
    assert gen_slots.main(["--output", "compose.yaml"]) == gen_slots.EXIT_FAILED
    assert compose.read_text(encoding="utf-8") == "services: {}\n"

    other = deploy_root / "other.json"
    other.write_text("[]", encoding="utf-8")
    assert gen_slots.main(["--manifest", "other.json"]) == gen_slots.EXIT_FAILED
    assert other.read_text(encoding="utf-8") == "[]"
    assert not (deploy_root / gen_slots.DEFAULT_OUTPUT).exists()


def test_symlinked_slot_directory_is_rejected(deploy_root: Path) -> None:
    target = deploy_root / "elsewhere"
    target.mkdir(mode=0o755)
    (deploy_root / "data/proxy-slots").mkdir(parents=True)
    (deploy_root / "data/proxy-slots/1").symlink_to(target)
    assert gen_slots.main(["--count", "1"]) == gen_slots.EXIT_FAILED
    assert _mode(target) != gen_slots.PRIVATE_DIR_MODE


def _snapshot(directory: Path) -> dict[str, tuple[int, bytes]]:
    return {
        str(path): (_mode(path), path.read_bytes() if path.is_file() else b"") for path in sorted(directory.rglob("*"))
    }


@pytest.mark.parametrize(
    "link",
    ["data/llbot-slots/slots.json", "data/llbot-slots/slots.json.tmp", "data/llbot-slots", "data/proxy-slots"],
)
@pytest.mark.parametrize("is_target_directory", [False, True], ids=["to-file", "to-directory"])
def test_planted_links_do_not_lead_outside(deploy_root: Path, link: str, is_target_directory: bool) -> None:
    """``data`` 归容器的用户所有，脚本以 root 运行：预先放好的链接不能让它写到别处。"""
    outside = deploy_root / "outside"
    outside.mkdir()
    (outside / "victim").write_text("keep", encoding="utf-8")
    (outside / "victim").chmod(0o600)
    before = _snapshot(outside)
    path = deploy_root / link
    path.parent.mkdir(parents=True)
    path.symlink_to(outside if is_target_directory else outside / "victim")
    # 旧版本用过的临时文件名没有特殊含义；其余位置是链接时直接拒绝
    expected = gen_slots.EXIT_OK if link.endswith(".tmp") else gen_slots.EXIT_FAILED
    assert gen_slots.main(["--node"]) == expected
    assert _snapshot(outside) == before


def test_data_may_live_on_another_disk(deploy_root: Path) -> None:
    (deploy_root / "disk").mkdir()
    (deploy_root / "data").symlink_to(deploy_root / "disk")
    assert gen_slots.main(["--count", "1"]) == gen_slots.EXIT_OK
    assert (deploy_root / "disk/llbot-slots/slots.json").is_file()


def test_no_temporary_file_is_left(deploy_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise PermissionError

    monkeypatch.setattr(gen_slots.os, "replace", refuse)
    assert gen_slots.main(["--count", "1"]) == gen_slots.EXIT_FAILED
    assert [path for path in deploy_root.rglob("*") if path.is_file()] == []


# ---------------------------------------------------------------- 节点模式


def test_node_mode_rejects_more_than_limit(deploy_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    too_many = str(gen_slots.NODE_SLOT_LIMIT + 1)
    assert gen_slots.main(["--node", "--count", too_many]) == gen_slots.EXIT_FAILED
    assert "最多 3 个槽位" in capsys.readouterr().err
    assert list(deploy_root.iterdir()) == []
    # 不带 --node 不受限
    assert gen_slots.main(["--count", too_many]) == gen_slots.EXIT_OK
    assert len(gen_slots.read_manifest_ids(Path(gen_slots.DEFAULT_MANIFEST))) == gen_slots.NODE_SLOT_LIMIT + 1


@pytest.mark.parametrize(("arguments", "ids"), [([], {1, 2, 3}), (["--count", "2"], {1, 2})])
def test_node_mode_generates_up_to_limit(deploy_root: Path, arguments: list[str], ids: set[int]) -> None:
    assert gen_slots.main(["--node", *arguments]) == gen_slots.EXIT_OK
    assert gen_slots.read_manifest_ids(Path(gen_slots.DEFAULT_MANIFEST)) == ids
    # 文件头记下参数，照着重新运行时上限仍然生效
    header = Path(gen_slots.DEFAULT_OUTPUT).read_text(encoding="utf-8").split("services:")[0]
    assert f"--count {len(ids)} --start 1 --node\n" in header
