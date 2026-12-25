"""A package registry on this machine, for T1: HTTPS under the names of the real ones, with a
certificate of its own, and what a test puts there. :data:`STAND_INS` are small packages that
behave like the real ones of the contract's projects (:mod:`amp_sandbox.testing.contract`)."""

import base64
import contextlib
import dataclasses
import gzip
import hashlib
import io
import json
import socket
import ssl
import subprocess
import tarfile
import threading
import zipfile
from collections.abc import Generator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from amp_sandbox.lockfiles import HOSTS
from amp_sandbox.package_fetch import HttpsDownloads


@dataclasses.dataclass(frozen=True)
class Answer:
    content: bytes
    status: int = 200
    headers: Mapping[str, str] = dataclasses.field(default_factory=dict[str, str])
    #: How much of ``content`` really comes, before the connection is closed.
    sent: int | None = None


class Registry:
    """Answers with what is in ``answers``, by URL; a list is used up one by one."""

    def __init__(self, directory: Path) -> None:
        self.answers: dict[str, Answer | list[Answer]] = {}
        #: Every URL that was asked for, in order.
        self.requests: list[str] = []
        self.headers: list[dict[str, str]] = []
        certificate, key = _certificate(directory)
        registry = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                url = f"https://{self.headers['Host']}{self.path}"
                registry.requests.append(url)
                registry.headers.append(dict(self.headers.items()))
                answer = registry.answers.get(url, Answer(b"no such file", 404))
                if isinstance(answer, list):
                    answer = answer.pop(0)
                self.send_response(answer.status)
                for name, value in answer.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(answer.content)))
                self.end_headers()
                self.wfile.write(answer.content[: answer.sent])
                if answer.sent is not None:
                    self.close_connection = True

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self._trust = ssl.create_default_context(cafile=str(certificate))
        self.port = self._server.server_port

    @contextlib.contextmanager
    def serving(self) -> Generator["Registry"]:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        try:
            yield self
        finally:
            self._server.shutdown()
            self._server.server_close()

    def downloads(self) -> HttpsDownloads:
        def connect(host: str, port: int, timeout_s: float) -> socket.socket:
            assert (host in HOSTS.values(), port) == (True, 443)
            return socket.create_connection(("127.0.0.1", self.port), timeout_s)

        return HttpsDownloads(connect=connect, context=self._trust)


def _certificate(directory: Path) -> tuple[Path, Path]:
    certificate, key = directory / "registry.crt", directory / "registry.key"
    names = ",".join(f"DNS:{host}" for host in HOSTS.values())
    subprocess.run(  # noqa: S603 - fixed arguments
        [
            *("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"),
            *("-nodes", "-days", "2", "-subj", "/CN=amp-test-registry"),
            *("-addext", f"subjectAltName={names}", "-keyout", str(key), "-out", str(certificate)),
        ],
        check=True,
        capture_output=True,
    )
    return certificate, key


def wheel(name: str, version: str, files: Mapping[str, str]) -> bytes:
    info = f"{name}-{version}.dist-info"
    everything = {
        **files,
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "".join(f"{path},,\n" for path in [*everything, f"{info}/RECORD"])
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for path, content in {**everything, f"{info}/RECORD": record}.items():
            archive.writestr(zipfile.ZipInfo(path), content)
    return packed.getvalue()


def archive(root: str, files: Mapping[str, str]) -> bytes:
    """A ``.tar.gz`` with ``files`` in the directory ``root``: an npm package, a crate or a
    source distribution."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w") as tar:
        for path, content in files.items():
            member = tarfile.TarInfo(f"{root}/{path}")
            member.size, member.mode = len(content.encode()), 0o644
            tar.addfile(member, io.BytesIO(content.encode()))
    return gzip.compress(packed.getvalue(), mtime=0)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def integrity(content: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode()


#: By the name of the real package.
STAND_INS: Mapping[str, bytes] = {
    "iniconfig": wheel(
        "iniconfig", "2.3.1", {"iniconfig/__init__.py": "class IniConfig:\n    pass\n"}
    ),
    "ms": archive(
        "package",
        {
            "package.json": json.dumps({"name": "ms", "version": "2.1.3", "main": "index.js"}),
            "index.js": "module.exports = (text) => parseInt(text) * 1000;\n",
        },
    ),
    "esbuild": archive(
        "package",
        {
            "package.json": json.dumps(
                {
                    "name": "esbuild",
                    "version": "0.8.57",
                    "scripts": {"postinstall": "sh install.sh"},
                }
            ),
            "install.sh": "curl -sSf --max-time 10 https://registry.npmjs.org/esbuild-linux-64\n",
        },
    ),
    "itoa": archive(
        "itoa-1.0.19",
        {
            "Cargo.toml": '[package]\nname = "itoa"\nversion = "1.0.19"\nedition = "2021"\n',
            "src/lib.rs": "pub struct Buffer(String);\n"
            "impl Buffer {\n"
            "    pub fn new() -> Self { Self(String::new()) }\n"
            "    pub fn format(&mut self, n: u64) -> &str { self.0 = n.to_string(); &self.0 }\n"
            "}\n",
        },
    ),
}
