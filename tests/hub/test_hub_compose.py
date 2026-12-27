"""管理后台的部署文件：compose 能展开、端口与网络收得紧、镜像内容、环境变量示例。

用真的 ``docker compose config`` 展开，它只解析文件，不需要 Docker 守护进程，也不创建任何东西；
``--project-directory`` 指到临时目录，不读仓库里真实的 ``.env.hub``。
"""

import json
import re
import secrets
import shutil
import subprocess
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any

import pytest
import yaml

from note_cue_hub.config import DEFAULT_HUB_DATABASE_URL, HUB_DATABASE_URL_ENV_VAR, HubSettings

ROOT = Path(__file__).parent.parent.parent
HUB_DEPLOY = ROOT / "deploy" / "hub"
COMPOSE_FILE = HUB_DEPLOY / "compose.hub.yaml"
ENV_EXAMPLE = HUB_DEPLOY / "env.hub.example"
COMPOSE_TIMEOUT_SECONDS = 60
SECRET_BYTES = 24
LOOPBACK = "127.0.0.1"
COPY_PATTERN = re.compile(r"^COPY\s+(.+?)\s+\S+$", re.MULTILINE)
COMPOSE_ONLY_VARIABLES = {"HUB_DOMAIN", "HUB_PORT", "POSTGRES_PASSWORD", "PIP_MIRROR"}
"""只给 compose 替换用、应用自己不读的变量。"""
SECRET_VARIABLES = ("SESSION_SECRET", "DASHBOARD_PASSWORD", "POSTGRES_PASSWORD", "SMTP_PASSWORD")

needs_compose = pytest.mark.skipif(shutil.which("docker") is None, reason="需要 docker compose 命令")


def example_values() -> dict[str, str]:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def expand(tmp_path: Path, *profiles: str, **overrides: str) -> dict[str, Any]:
    """在临时目录里展开 compose 文件，环境变量以示例文件为底。"""
    project = tmp_path / "deploy" / "hub"
    project.mkdir(parents=True, exist_ok=True)
    env_file = tmp_path / ".env.hub"
    values = example_values() | {"SESSION_SECRET": secrets.token_hex(SECRET_BYTES)} | overrides
    env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    command = ["docker", "compose", "--env-file", str(env_file), "--project-directory", str(project)]
    command += ["-f", str(COMPOSE_FILE)]
    for profile in profiles:
        command += ["--profile", profile]
    result = subprocess.run(  # noqa: S603 -- 固定的命令，参数来自测试
        [*command, "config", "--format", "json"],
        capture_output=True,
        text=True,
        timeout=COMPOSE_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_compose
def test_default_is_sqlite_on_loopback_only(tmp_path: Path) -> None:
    config = expand(tmp_path)
    assert config["name"] == "note-cue-hub"
    assert set(config["services"]) == {"hub"}
    hub = config["services"]["hub"]
    assert [(port["host_ip"], port["published"], port["target"]) for port in hub["ports"]] == [(LOOPBACK, "8010", 8000)]
    environment = hub["environment"]
    assert environment[HUB_DATABASE_URL_ENV_VAR] == DEFAULT_HUB_DATABASE_URL
    assert (environment["WEB_HOST"], environment["WEB_PORT"]) == ("0.0.0.0", "8000")  # noqa: S104 -- 容器内监听
    assert [Path(volume["source"]) for volume in hub["volumes"]] == [tmp_path / "data/hub/app"]


@needs_compose
def test_all_profiles_publish_only_caddy(tmp_path: Path) -> None:
    config = expand(tmp_path, "public", "pg", HUB_DOMAIN="hub.example.test", HUB_PORT="18010")
    services = config["services"]
    assert set(services) == {"hub", "caddy", "postgres"}
    assert {port["published"] for port in services["caddy"]["ports"]} == {"80", "443"}
    assert "ports" not in services["postgres"]
    assert [(port["host_ip"], port["published"]) for port in services["hub"]["ports"]] == [(LOOPBACK, "18010")]
    assert set(services["caddy"]["networks"]) == {"edge"}
    assert set(services["postgres"]["networks"]) == {"db"}
    assert config["networks"]["db"]["internal"] is True
    sources = [volume["source"] for service in services.values() for volume in service["volumes"]]
    assert not [source for source in sources if "docker.sock" in source]


@needs_compose
def test_only_caddy_is_trusted_by_default(tmp_path: Path) -> None:
    config = expand(tmp_path, "public")
    address = ip_address(config["services"]["caddy"]["networks"]["edge"]["ipv4_address"])
    environment = config["services"]["hub"]["environment"]
    assert environment["CLIENT_IP_HEADER"] == "X-Real-IP"
    assert [address] == list(ip_network(environment["TRUSTED_PROXY_CIDRS"]))
    pool = config["networks"]["edge"]["ipam"]["config"][0]
    assert address in ip_network(pool["subnet"])
    assert address not in ip_network(pool["ip_range"]), "hub 先启动时会占走 Caddy 的固定地址"
    caddyfile = (HUB_DEPLOY / "Caddyfile").read_text(encoding="utf-8")
    assert "header_up X-Real-IP {remote_host}" in caddyfile


@needs_compose
def test_other_reverse_proxy_can_be_configured(tmp_path: Path) -> None:
    config = expand(tmp_path, CLIENT_IP_HEADER="X-Client", TRUSTED_PROXY_CIDRS="172.30.251.1/32")
    environment = config["services"]["hub"]["environment"]
    assert (environment["CLIENT_IP_HEADER"], environment["TRUSTED_PROXY_CIDRS"]) == ("X-Client", "172.30.251.1/32")


def test_images_and_networks_against_the_front_application() -> None:
    """镜像版本跟前台保持一致；网段不能重叠，否则两个应用不能装在同一台机器上。"""
    hub = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    front = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    texts = [
        (ROOT / "deploy" / name).read_text(encoding="utf-8") for name in ("compose.public.yaml", "compose.deploy.yaml")
    ]
    public, deployed = (yaml.safe_load(text.replace("!reset ", "")) for text in texts)
    assert hub["services"]["postgres"]["image"] == front["services"]["postgres"]["image"]
    assert hub["services"]["caddy"]["image"] == public["services"]["caddy"]["image"]
    own = ip_network(hub["networks"]["edge"]["ipam"]["config"][0]["subnet"])
    for network in (public["networks"]["edge"], deployed["networks"]["default"]):
        assert not own.overlaps(ip_network(network["ipam"]["config"][0]["subnet"]))


def test_image_contains_exactly_what_the_hub_needs() -> None:
    text = (HUB_DEPLOY / "Dockerfile").read_text(encoding="utf-8")
    copied = {source for line in COPY_PATTERN.findall(text) for source in line.split()}
    assert copied == {
        "requirements.lock",
        "pyproject.toml",
        "alembic_hub.ini",
        "hub_migrations",
        "src/note_cue",
        "src/note_cue_hub",
        "src/note_cue_release",
        "deploy/node/allowed_signers",
    }
    assert "openssh-client" in text, "没有 ssh-keygen 就核对不了发布清单的签名"
    assert "USER app" in text


def test_env_example_has_known_names_and_no_secrets() -> None:
    values = example_values()
    known = {name.upper() for name in HubSettings.model_fields} - {"DATABASE_URL"} | {HUB_DATABASE_URL_ENV_VAR}
    assert set(values) <= known | COMPOSE_ONLY_VARIABLES
    assert [name for name in SECRET_VARIABLES if values[name]] == []
    assert values["WEB_HTTPS_ONLY"] == "true"
