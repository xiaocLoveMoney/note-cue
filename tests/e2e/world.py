"""演练用的公共服务：测试 CA、镜像仓库、发布页与管理后台，以及各个版本的构建。"""

import json
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from support import LABEL, PREFIX, ZONE, E2EError, Node, Site, docker, log, run, wait_for

ROOT = Path(__file__).resolve().parents[2]
NETWORK = f"{PREFIX}net"
# 这一段在公网地址里，节点会把自己的地址当成公网 IP，域名检查才走得通；只在这个 Docker 网络里有效
SUBNET = "11.44.66.0/24"
EDGE_ADDRESS = "11.44.66.10"
CDN_ADDRESS = "11.44.66.11"
ADOPTED = "n3"
"""接管旧部署的那台：前面有 CDN 与自己的 nginx，已经装好 Docker。"""
NODE_ADDRESSES = {"n1": "11.44.66.21", "n2": "11.44.66.22", ADOPTED: "11.44.66.23"}
NODE_BASES = {"n1": "debian:13", "n2": "ubuntu:22.04", ADOPTED: "ubuntu:26.04"}
NODE_PACKAGES = {ADOPTED: "python3 openssh-client nginx-light docker.io docker-compose-v2 docker-buildx"}
"""除了基本软件，还要预先装好的。"""
# 只影响演练用的系统镜像；访问官方源不慢时可以去掉
APT_MIRROR = "http://mirrors.ustc.edu.cn"
NODE_MEMORY = "1300m"
ADOPTED_MEMORY = "2200m"
"""旧部署与 512 MB 的演练副本同时在运行。"""
HUB_URL = f"https://hub.{ZONE}"
RELEASE_BASE_URL = f"https://releases.{ZONE}/releases"
IMAGE_PREFIX = f"registry.{ZONE}/e2e"
HUB_DATABASE = "/app/data/hub.db"
# 与仓库里 compose 文件固定的版本一致
CADDY_IMAGE = "caddy:2.11.9-alpine"
POSTGRES_IMAGE = "postgres:18.7-alpine3.25"
REGISTRY_IMAGE = "registry:3"
BASE_REVISION = "d7b4e8f1c203"
CA_DAYS = "7"
_EC_OPTIONS = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", CA_DAYS)
BUILD_ATTEMPTS = 4
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"

NODE_DOCKERFILE = """
FROM {base}
RUN sed -i -E 's#http://(deb|ports|archive|security)[.](debian[.]org|ubuntu[.]com)#{mirror}#' \\
  $(ls /etc/apt/sources.list /etc/apt/sources.list.d/* 2>/dev/null) && cat /etc/apt/sources.list* 2>/dev/null; \\
  apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \\
  systemd systemd-sysv dbus sudo curl ca-certificates iproute2 procps {packages} && apt-get clean
RUN systemctl mask systemd-udevd.service systemd-udevd-control.socket systemd-udevd-kernel.socket \\
  getty@tty1.service console-getty.service systemd-logind.service systemd-resolved.service || true
COPY root.crt /usr/local/share/ca-certificates/nc4e2e.crt
RUN update-ca-certificates
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
"""

# 节点里的网站用 Caddy 自己的 CA 签证书，等它生成后加进系统信任；真实服务器用公开的 CA，不需要这一步
TRUST_LOOP = """
root=/opt/note-cue/data/caddy/data/caddy/pki/authorities/local/root.crt
until [ -s $root ]; do sleep 1; done
cp $root /usr/local/share/ca-certificates/site.crt && update-ca-certificates
"""

MIGRATION = '''"""端到端演练用的迁移。"""

import sqlalchemy as sa
from alembic import op

revision = "{revision}"
down_revision = "{previous}"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("e2e_{revision}", sa.Column("id", sa.Integer(), primary_key=True))


def downgrade() -> None:
    op.drop_table("e2e_{revision}")
'''

CDN_CONFIG = """
{{
	auto_https off
	admin off
}}
https://{domain} {{
	tls /etc/e2e/{name}.crt /etc/e2e/{name}.key
	reverse_proxy https://{address} {{
		header_up Host {{host}}
		header_up X-Origin-Auth {secret}
		header_up EO-Connecting-IP {{remote_host}}
		transport http {{
			tls_server_name {domain}
			tls_trust_pool file /etc/e2e/root.crt
		}}
	}}
}}
"""

EDGE_CONFIG = """
{{
	auto_https off
	admin off
}}
(tls) {{
	tls /etc/e2e/server.crt /etc/e2e/server.key
}}
https://hub.{zone} {{
	import tls
	reverse_proxy hub:8000 {{
		header_up X-Real-IP {{remote_host}}
	}}
}}
https://registry.{zone} {{
	import tls
	reverse_proxy registry:5000
}}
https://releases.{zone} {{
	import tls
	root * /srv
	redir /releases/latest/download/* /releases/download/{latest}/{{http.request.uri.path.file}} 302
	file_server
}}
"""


class World:
    """公共服务与演练进度。进度存在 ``state.json``，可以分阶段运行。"""

    def __init__(self, work: Path) -> None:
        """``work`` 是这次演练的临时目录。"""
        self.work = work
        self._state_file = work / "state.json"
        self.state: dict[str, Any] = json.loads(self._state_file.read_text()) if self._state_file.exists() else {}

    def save(self, **values: Any) -> None:
        """记下进度。"""
        self.state.update(values)
        self._state_file.write_text(json.dumps(self.state, ensure_ascii=False, indent=1))
        self._state_file.chmod(0o600)

    # ---------- 证书与密钥 ----------

    @property
    def authority(self) -> Path:
        """测试 CA 的证书。"""
        return self.work / "tls" / "root.crt"

    def create_keys(self) -> None:
        """生成测试 CA、三个域名的证书与发布签名密钥，全部只在临时目录里。"""
        tls, keys = self.work / "tls", self.work / "keys"
        tls.mkdir(exist_ok=True)
        keys.mkdir(exist_ok=True)
        run(
            ["openssl", "req", "-x509", *_EC_OPTIONS, "-subj", "/CN=nc4e2e test CA", "-keyout", str(tls / "root.key")]
            + ["-out", str(self.authority), "-addext", "basicConstraints=critical,CA:TRUE"]
            + ["-addext", "keyUsage=critical,keyCertSign,cRLSign"]
        )
        self.create_certificate("server", [f"{name}.{ZONE}" for name in ("hub", "registry", "releases")])
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "nc4e2e", "-f", str(keys / "signing")])
        algorithm, public = (keys / "signing.pub").read_text().split()[:2]
        line = f'note-cue-release namespaces="release@note-cue" {algorithm} {public}\n'
        (keys / "allowed_signers").write_text(line)

    def create_certificate(self, stem: str, domains: list[str]) -> None:
        """用测试 CA 签一张证书，放在 ``tls/<stem>.crt`` 与 ``.key``。"""
        tls = self.work / "tls"
        names = ",".join(f"DNS:{domain}" for domain in domains)
        run(
            ["openssl", "req", "-x509", *_EC_OPTIONS, "-subj", "/CN=nc4e2e", "-keyout", str(tls / f"{stem}.key")]
            + ["-out", str(tls / f"{stem}.crt"), "-CA", str(self.authority), "-CAkey", str(tls / "root.key")]
            + ["-addext", f"subjectAltName={names}", "-addext", "basicConstraints=critical,CA:FALSE"]
            + ["-addext", "keyUsage=critical,digitalSignature", "-addext", "extendedKeyUsage=serverAuth"]
        )

    # ---------- 公共服务 ----------

    def write_edge(self, latest: str) -> None:
        """改发布页的「最新版本」指向；边缘服务在运行时重启它。"""
        (self.work / "edge").mkdir(exist_ok=True)
        (self.work / "edge" / "Caddyfile").write_text(EDGE_CONFIG.format(zone=ZONE, latest=latest))
        if docker("ps", "--quiet", "--filter", f"name=^{PREFIX}edge$"):
            docker("restart", "--time", "2", f"{PREFIX}edge")

    def start_services(self) -> None:
        """建网络，启动镜像仓库与边缘服务。"""
        docker("network", "create", "--label", LABEL, "--subnet", SUBNET, NETWORK)
        common = ["run", "--detach", "--label", LABEL, "--network", NETWORK]
        docker(
            *common, "--name", f"{PREFIX}registry", "--network-alias", "registry", "--memory", "128m",
            "--publish", f"127.0.0.1:{_free_port()}:5000", REGISTRY_IMAGE,
        )  # fmt: skip
        self.write_edge("v0.0.1")
        aliases = [
            option for name in ("hub", "registry", "releases") for option in ("--network-alias", f"{name}.{ZONE}")
        ]
        (self.work / "srv" / "releases" / "download").mkdir(parents=True, exist_ok=True)
        docker(
            *common, "--name", f"{PREFIX}edge", "--ip", EDGE_ADDRESS, *aliases, "--memory", "128m",
            "--publish", f"127.0.0.1:{_free_port()}:443", "--volume", f"{self.work}/edge:/etc/caddy:ro",
            "--volume", f"{self.work}/tls:/etc/e2e:ro", "--volume", f"{self.work}/srv:/srv:ro", CADDY_IMAGE,
        )  # fmt: skip

    def start_cdn(self) -> None:
        """接管的那台前面的 CDN：域名指向它，它带上回源头再访问源站。"""
        domain, folder = f"{ADOPTED}.{ZONE}", self.work / "cdn"
        self.create_certificate(ADOPTED, [domain])
        self.save(origin_secret=secrets.token_hex(24))
        folder.mkdir(exist_ok=True)
        values = {"address": NODE_ADDRESSES[ADOPTED], "secret": self.state["origin_secret"]}
        (folder / "Caddyfile").write_text(CDN_CONFIG.format(domain=domain, name=ADOPTED, **values))
        docker(
            "run", "--detach", "--label", LABEL, "--network", NETWORK, "--name", f"{PREFIX}cdn", "--ip", CDN_ADDRESS,
            "--network-alias", domain, "--memory", "128m", "--publish", f"127.0.0.1:{_free_port()}:443",
            "--volume", f"{folder}:/etc/caddy:ro", "--volume", f"{self.work}/tls:/etc/e2e:ro", CADDY_IMAGE,
        )  # fmt: skip

    def published_port(self, container: str, port: int) -> int:
        """容器端口在 127.0.0.1 上的映射。"""
        return int(docker("port", f"{PREFIX}{container}", str(port)).splitlines()[0].rpartition(":")[2])

    def start_hub(self) -> None:
        """构建并启动管理后台；所有者的口令在运行时生成。"""
        options = ["--quiet", "--label", LABEL, "--tag", f"{PREFIX}hub:e2e"]
        build(*options, "--file", str(ROOT / "deploy/hub/Dockerfile"), str(ROOT))
        password = secrets.token_urlsafe(24)
        environment = {
            "SESSION_SECRET": secrets.token_hex(32),
            "PUBLIC_BASE_URL": HUB_URL,
            "OWNER_USERNAME": "owner",
            "OWNER_EMAIL": "owner@example.com",
            "DASHBOARD_PASSWORD": password,
            "WEB_HTTPS_ONLY": "true",
            "WEB_HOST": "0.0.0.0",  # noqa: S104 只在演练自己的网络里
            "CLIENT_IP_HEADER": "X-Real-IP",
            "TRUSTED_PROXY_CIDRS": f"{EDGE_ADDRESS}/32",
            "RELEASE_BASE_URL": RELEASE_BASE_URL,
            "NODE_RELEASE_BASE_URL": RELEASE_BASE_URL,
            "NODE_IMAGE_PREFIX": IMAGE_PREFIX,
            "SSL_CERT_FILE": "/etc/e2e/root.crt",
        }
        env_file = self.work / "hub.env"
        env_file.write_text("".join(f"{name}={value}\n" for name, value in environment.items()))
        env_file.chmod(0o600)
        docker("volume", "create", "--label", LABEL, f"{PREFIX}hub-data")
        docker(
            "run", "--detach", "--label", LABEL, "--network", NETWORK, "--name", f"{PREFIX}hub",
            "--network-alias", "hub", "--memory", "300m", "--env-file", str(env_file),
            "--volume", f"{PREFIX}hub-data:/app/data", "--volume", f"{self.authority}:/etc/e2e/root.crt:ro",
            "--volume", f"{self.work}/keys/allowed_signers:/app/deploy/node/allowed_signers:ro", f"{PREFIX}hub:e2e",
        )  # fmt: skip
        self.save(owner_initial=password)
        self.wait_hub()

    def wait_hub(self) -> None:
        """等管理后台能打开。"""
        probe = "import urllib.request as r; r.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"
        wait_for(
            lambda: "Error" not in docker("exec", f"{PREFIX}hub", "python", "-c", probe, is_checked=False),
            "管理后台启动",
        )

    def restart_hub(self) -> None:
        """重启管理后台，让它立即同步发布页（平时每 30 分钟一次）。"""
        docker("restart", "--time", "5", f"{PREFIX}hub")
        self.wait_hub()

    def hub_sql(self, sql: str, *values: Any) -> list[list[Any]]:
        """对管理后台的数据库执行一条 SQL。"""
        code = (
            "import json, sqlite3, sys; sql, values = json.load(sys.stdin); "
            f"c = sqlite3.connect('{HUB_DATABASE}', timeout=20); "
            "rows = c.execute(sql, values).fetchall(); c.commit(); print(json.dumps(rows))"
        )
        return json.loads(
            docker("exec", "-i", f"{PREFIX}hub", "python", "-c", code, stdin=json.dumps([sql, list(values)]))
        )

    # ---------- 版本 ----------

    def _push(self, name: str, tag: str) -> str:
        """推送到演练自己的仓库，返回清单摘要。"""
        port = self.published_port("registry", 5000)
        reference = f"127.0.0.1:{port}/e2e/{name}:{tag}"
        docker("tag", f"{PREFIX}{name}:{tag}", reference)
        docker("push", "--quiet", reference)
        docker("rmi", reference)
        request = urllib.request.Request(  # noqa: S310 固定的本机地址
            f"http://127.0.0.1:{port}/v2/e2e/{name}/manifests/{tag}", headers={"Accept": MANIFEST_TYPE}, method="HEAD"
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return str(response.headers["Docker-Content-Digest"])

    def build_image(self, name: str, tag: str, context: Path, dockerfile: str | None = None) -> str:
        """构建一个镜像并推送；``dockerfile`` 是内容，空值表示用目录里现成的。"""
        if dockerfile is not None:
            (context / "Dockerfile").write_text(dockerfile)
        # 不带来源证明时推送的就是单架构的镜像清单，摘要可以直接写进发布清单
        options = ["--quiet", "--provenance=false", "--label", LABEL, "--tag", f"{PREFIX}{name}:{tag}"]
        build(*options, str(context))
        return self._push(name, tag)

    def build_base_images(self) -> None:
        """五个镜像都用仓库里的 Dockerfile 真实构建，或取官方镜像。"""
        digests = {}
        for name, context in (
            ("note-cue", ROOT),
            ("llbot-slot", ROOT / "deploy/llbot-slot"),
            ("proxy-slot", ROOT / "deploy/proxy-slot"),
        ):
            log(f"  构建 {name}")
            digests[name] = self.build_image(name, "v0.0.1", context)
        for name, source in (("caddy", CADDY_IMAGE), ("postgres", POSTGRES_IMAGE)):
            context = self.work / "images" / name
            context.mkdir(parents=True, exist_ok=True)
            digests[name] = self.build_image(name, "v0.0.1", context, f"FROM {source}\n")
        self.save(digests=digests)

    def build_app(self, sequence: int, base: int, *, is_broken: bool = False) -> str:
        """由旧版本派生新的网站镜像：加一个迁移；``is_broken`` 时启动就退出。返回迁移版本。"""
        context = self.work / "images" / f"app-{sequence}"
        context.mkdir(parents=True, exist_ok=True)
        previous = self.state.get("revisions", {}).get(str(base), BASE_REVISION)
        revision = f"e2e{sequence:09d}"
        (context / f"{revision}.py").write_text(MIGRATION.format(revision=revision, previous=previous))
        lines = [f"FROM {PREFIX}note-cue:v0.0.{base}", f"COPY --chmod=644 {revision}.py /app/migrations/versions/"]
        if is_broken:
            lines.append('CMD ["python", "-c", "raise SystemExit(1)"]')
        digest = self.build_image("note-cue", f"v0.0.{sequence}", context, "\n".join(lines) + "\n")
        self.save(
            revisions={**self.state.get("revisions", {}), str(sequence): revision},
            apps={**self.state.get("apps", {}), str(sequence): digest},
        )
        return revision

    def publish(self, sequence: int) -> Path:
        """用真实的构建工具生成、签名并放到发布页；之后它就是「最新版本」。"""
        version, commit = f"v0.0.{sequence}", f"{sequence:040x}"
        digests = dict(self.state["digests"])
        digests["note-cue"] = self.state.get("apps", {}).get(str(sequence), digests["note-cue"])
        images = self.work / f"images-{version}.json"
        # 本机是 arm64，没有 amd64 的镜像，用占位摘要；它不会被拉取
        placeholder = {name: "sha256:" + secrets.token_hex(32) for name in digests}
        images.write_text(
            json.dumps({name: {"arm64": digest, "amd64": placeholder[name]} for name, digest in digests.items()})
        )
        output = self.work / "srv" / "releases" / "download" / version
        tool = [sys.executable, str(ROOT / "tools/build_release.py")]
        signers = ["--allowed-signers", str(self.work / "keys/allowed_signers")]
        identity = ["--version", version, "--sequence", str(sequence), "--commit", commit]
        run(
            [*tool, "build", *identity, "--min-sequence", "0", "--security-sequence", "0"]
            + ["--created-at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "--images", str(images)]
            + ["--notes", f"端到端演练 {version}", "--image-prefix", IMAGE_PREFIX]
            + ["--release-base-url", RELEASE_BASE_URL, "--output", str(output), *signers]
        )
        run([*tool, "sign", *identity, "--key", str(self.work / "keys/signing"), *signers, str(output)])
        self.write_edge(version)
        return output

    # ---------- 节点 ----------

    def create_node(self, name: str) -> Node:
        """构建节点镜像并开机。节点里有自己的 systemd 与 Docker，数据只在两个卷里。"""
        context = self.work / "images" / f"machine-{name}"
        context.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.authority, context / "root.crt")
        options = {"base": NODE_BASES[name], "mirror": APT_MIRROR, "packages": NODE_PACKAGES.get(name, "")}
        (context / "Dockerfile").write_text(NODE_DOCKERFILE.format(**options))
        build("--quiet", "--label", LABEL, "--tag", f"{PREFIX}machine-{name}", str(context))
        volumes = []
        for part in ("docker", "containerd"):
            docker("volume", "create", "--label", LABEL, f"{PREFIX}{name}-{part}")
            volumes += ["--volume", f"{PREFIX}{name}-{part}:/var/lib/{part}"]
        is_adopted = name == ADOPTED
        alias = [] if is_adopted else ["--network-alias", f"{name}.{ZONE}"]
        docker(
            "run", "--detach", "--label", LABEL, "--name", f"{PREFIX}{name}", "--hostname", name,
            "--privileged", "--cgroupns=private", "--tmpfs", "/run",
            "--memory", ADOPTED_MEMORY if is_adopted else NODE_MEMORY,
            "--network", NETWORK, "--ip", NODE_ADDRESSES[name], *alias,
            "--publish", f"127.0.0.1:{_free_port()}:443", *volumes, f"{PREFIX}machine-{name}",
        )  # fmt: skip
        if not is_adopted:
            docker("exec", "--detach", f"{PREFIX}{name}", "bash", "-c", TRUST_LOOP)
        return self.node(name)

    def node(self, name: str) -> Node:
        """已经建好的节点。"""
        # 接管的那台要经 CDN 访问，直连源站会被拒绝
        entrance = "cdn" if name == ADOPTED else name
        return Node(name, NODE_ADDRESSES[name], self.published_port(entrance, 443), is_heavy=name == "n2")

    def hub_site(self) -> Site:
        """访问管理后台的客户端，核对测试 CA 签的证书。"""
        return Site(HUB_URL, {f"hub.{ZONE}": self.published_port("edge", 443)}, self.authority)


def build(*arguments: str) -> None:
    """构建镜像；访问 Docker Hub 与软件源偶尔超时，失败时重试。

    Raises:
        E2EError: 每次都失败。
    """
    for attempt in range(1, BUILD_ATTEMPTS + 1):
        try:
            docker("build", *arguments)
        except E2EError:
            if attempt == BUILD_ATTEMPTS:
                raise
            log("  构建失败，重试")
        else:
            return


def _free_port() -> int:
    """本机一个空闲的端口。固定写进容器的映射，容器重启后不变。"""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def is_running(name: str) -> bool:
    """容器是否在运行。"""
    completed = subprocess.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", f"{PREFIX}{name}"],  # noqa: S607
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return completed.stdout.strip() == "true"
