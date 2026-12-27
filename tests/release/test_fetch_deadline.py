"""总时限：对方一直慢慢回话时，请求也要按时结束。用本机的 HTTPS 服务器实际连接。"""

import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from note_cue_release import fetch
from note_cue_release.errors import FetchError
from note_cue_release.fetch import create_opener, fetch_file

HOST = "127.0.0.1"
LIMIT_SECONDS = 0.6
TRICKLE_SECONDS = 0.1
"""比总时限短得多：单次读取从不超时，只有总时限能让它停下。"""
TRICKLE_BYTES = 60
TOLERANCE_SECONDS = 1.5
CONTENT = b"content"
HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
OPENSSL = shutil.which("openssl")

pytestmark = pytest.mark.skipif(OPENSSL is None, reason="没有 openssl")

Reply = Callable[[socket.socket], None]
Serve = Callable[[Reply], str]


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """临时证书与私钥。"""
    directory = tmp_path_factory.mktemp("tls")
    key, cert = directory / "key.pem", directory / "cert.pem"
    command = [str(OPENSSL), "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test"]
    command += ["-addext", f"subjectAltName=IP:{HOST}", "-keyout", str(key), "-out", str(cert)]
    subprocess.run(command, check=True, capture_output=True)  # noqa: S603 -- 固定的参数列表
    return cert, key


@pytest.fixture
def serve(certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> Iterator[Serve]:
    """起一个只接一次连接的服务器，返回网址；``reply`` 拿到的是握手之前的连接。"""
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate[0]))
    threads: list[threading.Thread] = []

    def start(reply: Reply) -> str:
        listener = socket.create_server((HOST, 0))

        def handle() -> None:
            with listener:
                connection, _ = listener.accept()
            with connection:
                try:
                    reply(connection)
                except OSError:
                    return  # 客户端到时间断开了，正是要测的

        thread = threading.Thread(target=handle, daemon=True)
        thread.start()
        threads.append(thread)
        return f"https://{HOST}:{listener.getsockname()[1]}/file"

    yield start
    for thread in threads:
        thread.join(timeout=TRICKLE_BYTES * TRICKLE_SECONDS)


def over_tls(certificate: tuple[Path, Path], write: Reply) -> Reply:
    """先完成握手并收下请求，再交给 ``write``。"""

    def reply(connection: socket.socket) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*certificate)
        with context.wrap_socket(connection, server_side=True) as secured:
            secured.recv(65536)
            write(secured)

    return reply


def trickle(connection: socket.socket) -> None:
    for _ in range(TRICKLE_BYTES):
        connection.sendall(b"x")
        time.sleep(TRICKLE_SECONDS)


def slow_head(connection: socket.socket) -> None:
    connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    trickle(connection)


def slow_body(connection: socket.socket) -> None:
    connection.sendall(HEAD % TRICKLE_BYTES)
    trickle(connection)


def quick(connection: socket.socket) -> None:
    connection.sendall(HEAD % len(CONTENT) + CONTENT)


def test_normal_reply_is_received(serve: Serve, certificate: tuple[Path, Path]) -> None:
    assert fetch_file(serve(over_tls(certificate, quick)), max_bytes=len(CONTENT)) == CONTENT


@pytest.mark.parametrize("write", [slow_head, slow_body])
def test_slow_reply_ends_on_time(serve: Serve, certificate: tuple[Path, Path], write: Reply) -> None:
    url = serve(over_tls(certificate, write))
    started = time.monotonic()
    with pytest.raises(OSError), create_opener().open(url, timeout=LIMIT_SECONDS) as response:
        response.read()
    assert time.monotonic() - started < LIMIT_SECONDS + TOLERANCE_SECONDS


def test_stalled_handshake_ends_on_time(serve: Serve) -> None:
    url = serve(lambda connection: time.sleep(LIMIT_SECONDS + TOLERANCE_SECONDS))
    started = time.monotonic()
    with pytest.raises(OSError):
        create_opener().open(url, timeout=LIMIT_SECONDS)
    assert time.monotonic() - started < LIMIT_SECONDS + TOLERANCE_SECONDS


def test_slow_download_ends_on_time(
    serve: Serve, certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fetch, "DOWNLOAD_TIMEOUT_SECONDS", LIMIT_SECONDS)
    started = time.monotonic()
    with pytest.raises(FetchError):
        fetch_file(serve(over_tls(certificate, slow_body)), max_bytes=1000)
    assert time.monotonic() - started < LIMIT_SECONDS + TOLERANCE_SECONDS


def test_all_addresses_share_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """域名解析出很多连不上的地址时，不是每个地址各等一遍。"""
    attempts: list[float] = []

    def resolve(host: str, port: int, **_: object) -> list[tuple[object, ...]]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (HOST, port))] * 100

    def connect(_: object, timeout: float, __: object) -> socket.socket:
        attempts.append(timeout)
        time.sleep(LIMIT_SECONDS / 3)
        raise TimeoutError

    monkeypatch.setattr(fetch.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(fetch.socket, "create_connection", connect)
    with pytest.raises(OSError):
        create_opener().open(f"https://{HOST}/", timeout=LIMIT_SECONDS)
    assert len(attempts) <= 4
    assert attempts == sorted(attempts, reverse=True)


def test_untrusted_certificate_is_refused(
    serve: Serve, certificate: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    url = serve(over_tls(certificate, quick))
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(FetchError):
        fetch_file(url, max_bytes=100)
