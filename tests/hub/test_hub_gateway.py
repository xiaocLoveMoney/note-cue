"""入口网关 ``compose.gateway.yaml`` 与 ``gateway.Caddyfile``：展开后的端口、网络、挂载，以及路由规则。

本机有 ``caddy`` 命令时跑真的 Caddy，后端换成本地假服务，逐行核对路由；没有就跳过那一部分。不起容器，不连外网。
"""

import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address, ip_network
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import yaml

from note_cue_release.consts import FILE_NAMES, IMAGE_NAMES, MANIFEST_FILE_NAME, SIGNATURE_FILE_NAME

ROOT = Path(__file__).resolve().parents[2]
HUB_DEPLOY = ROOT / "deploy" / "hub"
HUB_COMPOSE = HUB_DEPLOY / "compose.hub.yaml"
GATEWAY_COMPOSE = HUB_DEPLOY / "compose.gateway.yaml"
CADDYFILE = HUB_DEPLOY / "gateway.Caddyfile"
ENV_EXAMPLE = HUB_DEPLOY / "env.gateway.example"
COMMAND_TIMEOUT_SECONDS = 60
START_TIMEOUT_SECONDS = 20
POLL_SECONDS = 0.1
REQUEST_TIMEOUT_SECONDS = 15
SECRET_BYTES = 32
CONTAINER_PORT = 8443
HOST_PORT = "8443"
LOOPBACK = "127.0.0.1"
DOMAIN = "notice.example.test"
CLIENT_IP = "198.51.100.7"
FORGED_IP = "203.0.113.9"
VERSION = "v1.4.0"
MISSING_VERSION = "v1.3.0"
NAMESPACE = "xiaoclovemoney"
DIGEST = "sha256:" + "a" * 64
OLD_DIGEST = "sha256:" + "b" * 64
IMMUTABLE = "public, max-age=31536000, immutable"
NO_STORE = "no-store"
IMAGE_RULE = re.compile(r"path_regexp \^/v2/([a-z]+)/\(([a-z|-]+)\)/\(manifests\|blobs\)/sha256:\[0-9a-f\]\{64\}\$")

needs_compose = pytest.mark.skipif(shutil.which("docker") is None, reason="需要 docker compose 命令")
needs_caddy = pytest.mark.skipif(shutil.which("caddy") is None, reason="需要 caddy 命令")


def _example_values(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


# ---------- compose ----------


def _expand(tmp_path: Path, *files: Path, port: str | None = None) -> dict[str, Any]:
    project = tmp_path / "deploy" / "hub"
    project.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".env.hub").touch()
    values = _example_values(ENV_EXAMPLE) | {"GATEWAY_ORIGIN_SECRET": secrets.token_hex(SECRET_BYTES)}
    if port is not None:
        values["GATEWAY_PORT"] = port
    text = "".join(f"{name}={value}\n" for name, value in values.items())
    (tmp_path / ".env.gateway").write_text(text, encoding="utf-8")
    command = ["docker", "compose", "--project-directory", str(project)]
    for name in (".env.hub", ".env.gateway"):
        command += ["--env-file", str(tmp_path / name)]
    for file in files:
        command += ["-f", str(file)]
    completed = subprocess.run(  # noqa: S603 -- 固定的命令，参数来自测试
        [*command, "config", "--format", "json"],
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_SECONDS,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@needs_compose
def test_gateway_adds_one_service_and_one_port(tmp_path: Path) -> None:
    before = _expand(tmp_path, HUB_COMPOSE)
    config = _expand(tmp_path, HUB_COMPOSE, GATEWAY_COMPOSE)
    assert set(config["services"]) - set(before["services"]) == {"gateway"}
    assert config["services"]["hub"] == before["services"]["hub"]
    gateway = config["services"]["gateway"]
    assert [(port["published"], port["target"], port["protocol"]) for port in gateway["ports"]] == [
        (HOST_PORT, CONTAINER_PORT, "tcp")
    ]
    assert gateway["mem_limit"] == str(128 * 1024 * 1024)
    assert set(gateway["logging"]["options"]) == {"max-size", "max-file"}


@needs_compose
def test_gateway_mounts_are_minimal(tmp_path: Path) -> None:
    volumes = _expand(tmp_path, HUB_COMPOSE, GATEWAY_COMPOSE)["services"]["gateway"]["volumes"]
    mounts = {volume["target"]: (volume["source"], volume.get("read_only", False)) for volume in volumes}
    assert mounts == {
        "/etc/caddy/Caddyfile": (str(tmp_path / "deploy/hub/gateway.Caddyfile"), True),
        "/srv/releases": ("/opt/note-cue-mirror/releases", True),
        "/data": (str(tmp_path / "data/hub/gateway/data"), False),
        "/config": (str(tmp_path / "data/hub/gateway/config"), False),
    }


@needs_compose
def test_gateway_address_is_the_one_the_hub_trusts(tmp_path: Path) -> None:
    config = _expand(tmp_path, HUB_COMPOSE, GATEWAY_COMPOSE)
    networks = config["services"]["gateway"]["networks"]
    assert set(networks) == {"edge", "note-cue-mirror"}
    trusted = ip_network(config["services"]["hub"]["environment"]["TRUSTED_PROXY_CIDRS"])
    assert [ip_address(networks["edge"]["ipv4_address"])] == list(trusted)
    assert config["networks"]["note-cue-mirror"]["external"] is True


@needs_compose
def test_port_can_be_changed(tmp_path: Path) -> None:
    config = _expand(tmp_path, HUB_COMPOSE, GATEWAY_COMPOSE, port="9443")
    assert [port["published"] for port in config["services"]["gateway"]["ports"]] == ["9443"]


def test_gateway_uses_the_same_image_as_caddy() -> None:
    gateway = yaml.safe_load(GATEWAY_COMPOSE.read_text(encoding="utf-8"))["services"]["gateway"]
    hub = yaml.safe_load(HUB_COMPOSE.read_text(encoding="utf-8"))
    assert gateway["image"] == hub["services"]["caddy"]["image"]


@pytest.mark.parametrize(
    ("domain", "origin_auth", "is_accepted"),
    [
        (DOMAIN, secrets.token_hex(SECRET_BYTES), True),
        ("", secrets.token_hex(SECRET_BYTES), False),
        (DOMAIN, "", False),
        (DOMAIN, secrets.token_hex(SECRET_BYTES - 1), False),
        (DOMAIN, secrets.token_hex(SECRET_BYTES) + "0", False),
        (DOMAIN, "*" * 64, False),
    ],
    ids=["ok", "no-domain", "no-value", "short", "long", "wildcard"],
)
def test_gateway_refuses_to_start_without_settings(
    tmp_path: Path, domain: str, origin_auth: str, is_accepted: bool
) -> None:
    """通配符尤其要拒绝：Caddy 的请求头匹配支持 ``*``，写成它等于不设密钥。"""
    gateway = yaml.safe_load(GATEWAY_COMPOSE.read_text(encoding="utf-8"))["services"]["gateway"]
    shell, option, script = gateway["entrypoint"]
    caddy = tmp_path / "caddy"
    caddy.write_text("#!/bin/sh\necho started\n", encoding="utf-8")
    caddy.chmod(0o755)
    completed = subprocess.run(  # noqa: S603 -- 执行仓库里的启动检查
        [shell, option, script.replace("$$", "$")],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "GATEWAY_DOMAIN": domain,
            "GATEWAY_ORIGIN_SECRET": origin_auth,
        },
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_SECONDS,
        check=False,
    )
    assert (completed.returncode == 0) is is_accepted
    assert (completed.stdout == "started\n") is is_accepted
    if origin_auth:
        assert origin_auth not in completed.stderr


# ---------- Caddyfile 的静态检查 ----------


def test_image_allow_list_equals_the_release_images() -> None:
    rules = IMAGE_RULE.findall(CADDYFILE.read_text(encoding="utf-8"))
    assert [(namespace, set(names.split("|"))) for namespace, names in rules] == [(NAMESPACE, set(IMAGE_NAMES))]


def test_caddyfile_takes_settings_from_the_environment() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert "header X-Origin-Auth {$GATEWAY_ORIGIN_SECRET}" in text
    assert re.findall(r"[0-9a-f]{64}(?![}])", text) == []
    values = _example_values(ENV_EXAMPLE)
    assert set(re.findall(r"\{\$([A-Z_]+)\}", text)) <= set(values)
    assert values["GATEWAY_ORIGIN_SECRET"] == ""
    assert values["GATEWAY_PORT"] == HOST_PORT


def test_every_proxy_drops_the_origin_header() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    proxies = re.findall(r"reverse_proxy (\S+) \{\n\s*import to_upstream\n", text)
    assert proxies == re.findall(r"reverse_proxy (\S+)", text)
    assert "header_up -X-Origin-Auth" in text


def test_requests_are_not_logged() -> None:
    lines = [line.strip() for line in CADDYFILE.read_text(encoding="utf-8").splitlines()]
    assert not [line for line in lines if line.startswith("log")]


# ---------- 真的 Caddy ----------


@dataclass
class Backend:
    """记录收到的请求、按路径回固定内容的假后端。"""

    name: str
    contents: dict[str, bytes] = field(default_factory=dict)
    is_catch_all: bool = False
    requests: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)
    server: ThreadingHTTPServer | None = None

    def start(self) -> str:
        backend = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _answer(self) -> None:
                headers = {name.lower(): value for name, value in self.headers.items()}
                backend.requests.append((self.command, self.path, headers))
                body = backend.contents.get(self.path)
                if body is None and backend.is_catch_all:
                    body = backend.name.encode()
                self.send_response(200 if body is not None else 404)
                payload = body if body is not None else b"missing"
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "max-age=60")
                self.send_header("X-Backend", backend.name)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)

            do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = _answer  # noqa: N815 -- 标准库规定的方法名

            def log_message(self, format: str, *arguments: object) -> None:
                """不往测试输出里写访问日志。"""

        self.server = ThreadingHTTPServer((LOOPBACK, 0), Handler)
        Thread(target=self.server.serve_forever, daemon=True).start()
        return f"{LOOPBACK}:{self.server.server_port}"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass
class Gateway:
    port: int
    origin_auth: str
    hub: Backend
    pinned: Backend
    cache: Backend

    def request(self, method: str, path: str, headers: dict[str, str] | None = None, host: str = DOMAIN) -> Answer:
        """经「CDN」访问：默认带密钥与来源地址；传入的值为空串时去掉那个请求头。"""
        merged = {"Host": host, "X-Origin-Auth": self.origin_auth, "EO-Connecting-IP": CLIENT_IP} | (headers or {})
        # 连 IP 时不带 SNI，正好覆盖 default_sni
        connection = http.client.HTTPSConnection(
            LOOPBACK, self.port, context=_tls_context(), timeout=REQUEST_TIMEOUT_SECONDS
        )
        try:
            connection.request(method, path, headers={name: value for name, value in merged.items() if value})
            response = connection.getresponse()
            received = {name.lower(): value for name, value in response.getheaders()}
            return Answer(response.status, received, response.read())
        finally:
            connection.close()

    @property
    def backend_requests(self) -> list[tuple[str, str, dict[str, str]]]:
        return [*self.hub.requests, *self.pinned.requests, *self.cache.requests]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind((LOOPBACK, 0))
        return probe.getsockname()[1]


def _tls_context() -> ssl.SSLContext:
    """源站用自签证书，CDN 默认不校验；测试同样不校验。"""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _can_handshake(port: int) -> bool:
    try:
        with socket.create_connection((LOOPBACK, port), timeout=REQUEST_TIMEOUT_SECONDS) as raw:
            _tls_context().wrap_socket(raw).close()
    except OSError:
        return False
    return True


def _wait_until_ready(process: subprocess.Popen[bytes], port: int, log: Path) -> None:
    """端口开始监听时证书可能还没签好，所以要等握手成功。"""
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        assert process.poll() is None, log.read_text(encoding="utf-8")
        if _can_handshake(port):
            return
        time.sleep(POLL_SECONDS)
    pytest.fail("Caddy 没有按时启动：\n" + log.read_text(encoding="utf-8"))


def _image_path(digest: str, name: str = "note-cue", kind: str = "blobs") -> str:
    return f"/v2/{NAMESPACE}/{name}/{kind}/{digest}"


@pytest.fixture
def gateway(tmp_path: Path) -> Iterator[Gateway]:
    caddy = shutil.which("caddy")
    assert caddy is not None
    releases = tmp_path / "releases"
    version_dir = releases / "download" / VERSION
    version_dir.mkdir(parents=True)
    for name in (MANIFEST_FILE_NAME, SIGNATURE_FILE_NAME, *FILE_NAMES, "extra.txt"):
        (version_dir / name).write_text(f"{VERSION} {name}", encoding="utf-8")
    (releases / "latest").mkdir()
    (releases / "latest" / "download").symlink_to(f"../download/{VERSION}")

    pinned = Backend("pinned", {_image_path(DIGEST, name): name.encode() for name in IMAGE_NAMES})
    pinned.contents[_image_path(DIGEST, kind="manifests")] = b"manifest"
    cache = Backend("cache", {_image_path(OLD_DIGEST): b"old", _image_path(DIGEST): b"copy"})
    hub = Backend("hub", is_catch_all=True)
    port = _free_port()
    text = CADDYFILE.read_text(encoding="utf-8")
    replacements = {
        f":{CONTAINER_PORT}": f":{port}",
        "hub:8000": hub.start(),
        "registry-pinned:5000": pinned.start(),
        "registry-cache:5000": cache.start(),
        "/srv/releases": str(releases),
    }
    for old, new in replacements.items():
        assert old in text
        text = text.replace(old, new)
    config = tmp_path / "Caddyfile"
    config.write_text(text, encoding="utf-8")
    origin_auth = secrets.token_hex(SECRET_BYTES)
    log = tmp_path / "caddy.log"
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603 -- 本机安装的 caddy，配置由测试生成
            [caddy, "run", "--config", str(config), "--adapter", "caddyfile"],
            env={
                "PATH": os.environ["PATH"],
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(tmp_path / "data"),
                "XDG_CONFIG_HOME": str(tmp_path / "config"),
                "GATEWAY_DOMAIN": DOMAIN,
                "GATEWAY_ORIGIN_SECRET": origin_auth,
            },
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        _wait_until_ready(process, port, log)
        yield Gateway(port, origin_auth, hub, pinned, cache)
    finally:
        process.terminate()
        process.wait(timeout=START_TIMEOUT_SECONDS)
        for backend in (hub, pinned, cache):
            backend.stop()


@needs_caddy
@pytest.mark.parametrize("path", ["/", "/v2/", _image_path(DIGEST), "/releases/latest/download/install.sh"])
@pytest.mark.parametrize(
    "headers",
    [
        {"X-Origin-Auth": ""},
        {"X-Origin-Auth": secrets.token_hex(SECRET_BYTES)},
        {"X-Origin-Auth": "*"},
        {"EO-Connecting-IP": ""},
    ],
    ids=["missing", "wrong", "wildcard", "no-client-ip"],
)
def test_direct_access_is_refused(gateway: Gateway, path: str, headers: dict[str, str]) -> None:
    answer = gateway.request("GET", path, headers)
    assert (answer.status, answer.body) == (403, b"")
    assert gateway.backend_requests == []


@needs_caddy
def test_direct_access_by_address_is_refused(gateway: Gateway) -> None:
    """用 IP 直连：没有 SNI、Host 也不是域名，仍要得到 403，而不是 Caddy 默认的空 200。"""
    answer = gateway.request("GET", "/", {"X-Origin-Auth": ""}, host=f"{LOOPBACK}:{gateway.port}")
    assert (answer.status, answer.body) == (403, b"")


@needs_caddy
@pytest.mark.parametrize(("method", "body"), [("GET", b"{}"), ("HEAD", b"")])
def test_registry_root(gateway: Gateway, method: str, body: bytes) -> None:
    answer = gateway.request(method, "/v2/")
    assert (answer.status, answer.body) == (200, body)
    assert answer.headers["docker-distribution-api-version"] == "registry/2.0"
    assert gateway.backend_requests == []


@needs_caddy
@pytest.mark.parametrize("name", IMAGE_NAMES)
def test_resident_image_comes_from_the_pinned_registry(gateway: Gateway, name: str) -> None:
    answer = gateway.request("GET", _image_path(DIGEST, name))
    assert (answer.status, answer.body) == (200, name.encode())
    assert answer.headers["x-backend"] == "pinned"
    assert answer.headers["cache-control"] == IMMUTABLE
    assert gateway.cache.requests == []
    assert "x-origin-auth" not in gateway.pinned.requests[0][2]


@needs_caddy
def test_manifest_and_head_are_supported(gateway: Gateway) -> None:
    answer = gateway.request("HEAD", _image_path(DIGEST, kind="manifests"))
    assert (answer.status, answer.body, answer.headers["content-length"]) == (200, b"", "8")
    assert gateway.pinned.requests[0][:2] == ("HEAD", _image_path(DIGEST, kind="manifests"))


@needs_caddy
def test_missing_image_falls_back_to_the_cache_registry(gateway: Gateway) -> None:
    answer = gateway.request("GET", _image_path(OLD_DIGEST))
    assert (answer.status, answer.body, answer.headers["x-backend"]) == (200, b"old", "cache")
    assert answer.headers["cache-control"] == IMMUTABLE
    assert [request[1] for request in gateway.pinned.requests] == [_image_path(OLD_DIGEST)]
    assert "x-origin-auth" not in gateway.cache.requests[0][2]


@needs_caddy
def test_unreachable_pinned_registry_falls_back_too(gateway: Gateway) -> None:
    gateway.pinned.stop()
    answer = gateway.request("GET", _image_path(DIGEST))
    assert (answer.status, answer.body, answer.headers["x-backend"]) == (200, b"copy", "cache")
    assert answer.headers["cache-control"] == IMMUTABLE
    assert "x-origin-auth" not in gateway.cache.requests[0][2]


@needs_caddy
def test_image_missing_everywhere_is_not_cached(gateway: Gateway) -> None:
    path = _image_path("sha256:" + "c" * 64)
    answer = gateway.request("GET", path)
    assert (answer.status, answer.headers["cache-control"]) == (404, NO_STORE)
    gateway.pinned.stop()
    answer = gateway.request("GET", path)
    assert (answer.status, answer.headers["cache-control"]) == (404, NO_STORE)


@needs_caddy
def test_mirror_not_running_does_not_affect_the_hub(gateway: Gateway) -> None:
    gateway.pinned.stop()
    gateway.cache.stop()
    answer = gateway.request("GET", _image_path(DIGEST))
    assert (answer.status, answer.body, answer.headers["cache-control"]) == (502, b"", NO_STORE)
    assert gateway.request("GET", "/login").status == 200


@needs_caddy
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v2/_catalog"),
        ("GET", f"/v2/{NAMESPACE}/note-cue/tags/list"),
        ("GET", f"/v2/{NAMESPACE}/note-cue/manifests/latest"),
        ("GET", _image_path(DIGEST, "other")),
        ("GET", f"/v2/library/note-cue/blobs/{DIGEST}"),
        ("GET", _image_path(DIGEST) + "0"),
        ("GET", _image_path("sha512:" + "a" * 64)),
        ("GET", f"/v2/x/../{NAMESPACE}/other/blobs/{DIGEST}"),
        ("POST", f"/v2/{NAMESPACE}/note-cue/blobs/uploads/"),
        ("PUT", _image_path(DIGEST, kind="manifests")),
        ("DELETE", _image_path(DIGEST, kind="manifests")),
        ("POST", "/v2/"),
    ],
)
def test_everything_else_under_v2_is_not_found(gateway: Gateway, method: str, path: str) -> None:
    answer = gateway.request(method, path)
    assert (answer.status, answer.body, answer.headers["cache-control"]) == (404, b"", NO_STORE)
    assert gateway.backend_requests == []


@needs_caddy
@pytest.mark.parametrize("name", [MANIFEST_FILE_NAME, SIGNATURE_FILE_NAME, *FILE_NAMES])
def test_release_files(gateway: Gateway, name: str) -> None:
    content = f"{VERSION} {name}".encode()
    versioned = gateway.request("GET", f"/releases/download/{VERSION}/{name}")
    assert (versioned.status, versioned.body, versioned.headers["cache-control"]) == (200, content, IMMUTABLE)
    latest = gateway.request("GET", f"/releases/latest/download/{name}")
    assert (latest.status, latest.body, latest.headers["cache-control"]) == (200, content, NO_STORE)


@needs_caddy
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/releases/"),
        ("GET", "/releases/latest/download/"),
        ("GET", f"/releases/download/{VERSION}/"),
        ("GET", f"/releases/download/{VERSION}/extra.txt"),
        ("GET", f"/releases/download/{MISSING_VERSION}/{MANIFEST_FILE_NAME}"),
        ("POST", f"/releases/latest/download/{MANIFEST_FILE_NAME}"),
    ],
)
def test_other_release_paths_are_not_found(gateway: Gateway, method: str, path: str) -> None:
    answer = gateway.request(method, path)
    assert (answer.status, answer.body, answer.headers["cache-control"]) == (404, b"", NO_STORE)
    assert gateway.backend_requests == []


@needs_caddy
def test_hub_gets_the_real_client_address(gateway: Gateway) -> None:
    answer = gateway.request("POST", "/login?next=/", {"X-Real-IP": FORGED_IP}, host="other.example.test")
    assert (answer.status, answer.body) == (200, b"hub")
    method, path, headers = gateway.hub.requests[0]
    assert (method, path) == ("POST", "/login?next=/")
    assert headers["x-real-ip"] == CLIENT_IP
    assert headers["host"] == DOMAIN
    assert "x-origin-auth" not in headers
    # 不对外宣告没有发布的 HTTP/3 端口
    assert "alt-svc" not in answer.headers
