"""边车的受限网段清单与 note-cue 的 ``is_blocked_ip`` 保持一致；边车的解析脚本按清单判断。不联网。"""

import ipaddress
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from note_cue.consts.egress_consts import BLOCKED_NETWORKS
from note_cue.manager.egress import IpAddress, is_blocked_ip

PROXY_SLOT_DIR = Path(__file__).parents[1] / "deploy" / "proxy-slot"
NETWORKS_FILE = PROXY_SLOT_DIR / "blocked-networks.txt"
RESOLVE_SCRIPT = PROXY_SLOT_DIR / "resolve-proxy-host.pl"
RANDOM_SEED = 20261222
RANDOM_SAMPLES = 20000
GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
STRICTER_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "192.0.0.9/32",
        "192.0.0.10/32",
        "2001::/23",
        "2002::/16",
        "fec0::/10",
    )
)
"""边车整段拒绝、而 ``is_blocked_ip`` 只拒绝其中一部分的网段：特殊用途地址，不会有正常的代理。"""


def _load_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    lines = (line.split("#", 1)[0].strip() for line in NETWORKS_FILE.read_text(encoding="utf-8").splitlines())
    return [ipaddress.ip_network(line) for line in lines if line]


NETWORKS = _load_networks()


def _is_in(ip: IpAddress, networks: list | tuple) -> bool:
    return any(ip in network for network in networks if network.version == ip.version)


def _samples() -> set[IpAddress]:
    """两份清单里每个网段的首尾及其相邻地址，再加随机地址。"""
    samples: set[IpAddress] = set()
    for network in (*NETWORKS, *BLOCKED_NETWORKS, *STRICTER_NETWORKS):
        factory = type(network.network_address)
        first, last = int(network.network_address), int(network.broadcast_address)
        limit = 2**network.max_prefixlen
        samples |= {factory(value) for value in (first - 1, first, last, last + 1) if 0 <= value < limit}
    rng = random.Random(RANDOM_SEED)  # noqa: S311 只用于取样
    samples |= {ipaddress.IPv4Address(rng.getrandbits(32)) for _ in range(RANDOM_SAMPLES)}
    samples |= {ipaddress.IPv6Address(rng.getrandbits(128)) for _ in range(RANDOM_SAMPLES)}
    base = int(GLOBAL_UNICAST.network_address)
    samples |= {ipaddress.IPv6Address(base | rng.getrandbits(125)) for _ in range(RANDOM_SAMPLES)}
    return samples


def test_sidecar_list_matches_egress_policy() -> None:
    samples = _samples()
    missing = [ip for ip in samples if is_blocked_ip(ip) and not _is_in(ip, NETWORKS)]
    assert missing == [], "note-cue 拒绝而边车放行"
    extra = [
        ip for ip in samples if _is_in(ip, NETWORKS) and not is_blocked_ip(ip) and not _is_in(ip, STRICTER_NETWORKS)
    ]
    assert extra == [], "边车拒绝而 note-cue 放行"


@pytest.mark.skipif(shutil.which("perl") is None, reason="needs perl")
@pytest.mark.parametrize(
    ("host", "allow_private", "expected"),
    [
        ("127.0.0.1", "0", "blocked"),
        ("169.254.169.254", "0", "blocked"),
        ("10.0.0.1", "0", "blocked"),
        ("172.31.255.255", "0", "blocked"),
        ("172.32.0.0", "0", "ok 172.32.0.0"),
        ("192.168.0.1", "0", "blocked"),
        ("100.127.255.255", "0", "blocked"),
        ("100.128.0.0", "0", "ok 100.128.0.0"),
        ("198.19.0.1", "0", "blocked"),
        ("8.8.8.8", "0", "ok 8.8.8.8"),
        ("::1", "0", "blocked"),
        ("fd00::1", "0", "blocked"),
        ("::ffff:8.8.8.8", "0", "blocked"),
        ("64:ff9b::808:808", "0", "blocked"),
        # 不受限，但边车只能连 IPv4
        ("2606:4700::1111", "0", "unresolved"),
        ("10.0.0.1", "1", "ok 10.0.0.1"),
        # 只认 1，其他值一律不放行
        ("10.0.0.1", "true", "blocked"),
    ],
)
def test_resolve_script(host: str, allow_private: str, expected: str) -> None:
    command = ["perl", str(RESOLVE_SCRIPT), str(NETWORKS_FILE), host, allow_private]
    completed = subprocess.run(command, capture_output=True, text=True, check=True)  # noqa: S603 固定命令
    assert completed.stdout.strip() == expected


@pytest.mark.skipif(shutil.which("perl") is None, reason="needs perl")
@pytest.mark.parametrize("content", [None, "", "# only comments\n", "10.0.0.0/8\nnot a network\n", "10.0.0.0/33\n"])
def test_resolve_script_fails_on_broken_list(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "networks.txt"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    command = ["perl", str(RESOLVE_SCRIPT), str(path), "8.8.8.8", "0"]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603 固定命令
    assert completed.returncode != 0 and completed.stdout == ""
