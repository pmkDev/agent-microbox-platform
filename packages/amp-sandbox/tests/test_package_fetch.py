"""The package fetch against a registry on this machine (T1): what it downloads, and what of it
it keeps."""

import hashlib
import json
import socket
import ssl
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from amp_sandbox.lockfiles import LockedPackage
from amp_sandbox.package_fetch import (
    HttpsDownloads,
    PackageError,
    connect_publicly,
    fetch_packages,
    run_fetch,
    write_request,
)
from amp_sandbox.testing.registry import Answer, Registry, integrity

MS = "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz"
CONTENT = b"the archive" * 1000


@pytest.fixture
def registry(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Registry]:
    with Registry(tmp_path_factory.mktemp("registry")).serving() as registry:
        yield registry


def package(name: str = "ms", url: str = MS, content: bytes = CONTENT) -> LockedPackage:
    return LockedPackage("node", name, "2.1.3", url, "sha256", hashlib.sha256(content).hexdigest())


def fetch(registry: Registry, directory: Path, *packages: LockedPackage, **limits: Any) -> None:
    fetch_packages(packages, directory, registry.downloads(), pause_s=0, **limits)


def test_a_package_with_the_hash_of_its_lockfile_is_kept_under_that_hash(
    registry: Registry, tmp_path: Path
) -> None:
    registry.answers[MS] = Answer(CONTENT)
    other = "https://registry.npmjs.org/other/-/other-1.0.0.tgz"
    registry.answers[other] = Answer(b"other")

    fetch(registry, tmp_path, package(), package("other", other, b"other"), package())

    assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == {
        "sha256-" + hashlib.sha256(CONTENT).hexdigest(): CONTENT,
        "sha256-" + hashlib.sha256(b"other").hexdigest(): b"other",
    }
    # Once, although two lockfiles name it.
    assert registry.requests == [MS, other]


def test_the_service_can_read_what_the_fetch_pod_wrote(registry: Registry, tmp_path: Path) -> None:
    # It has another UID and is not in the pod's group, so only the mode for others lets it take
    # the package over into the package cache.
    registry.answers[MS] = Answer(CONTENT)
    fetch(registry, tmp_path, package())
    [file] = tmp_path.iterdir()
    assert file.stat().st_mode & 0o777 == 0o644


def test_a_package_comes_from_the_cache_only_when_it_has_the_hash_of_its_lockfile(
    registry: Registry, tmp_path: Path
) -> None:
    registry.answers[MS] = Answer(CONTENT)
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / package().stored_name
    for number, (content, requests) in enumerate(
        [(CONTENT, 0), (b"x" + CONTENT[1:], 1), (CONTENT + b"x", 1), (b"", 1), (None, 1)]
    ):
        cached.unlink(missing_ok=True)
        if content is not None:
            cached.write_bytes(content)
        registry.requests.clear()
        directory = tmp_path / str(number)
        directory.mkdir()

        fetch(registry, directory, package(), cache=cache, max_bytes=len(CONTENT))

        assert {f.name: f.read_bytes() for f in directory.iterdir()} == {cached.name: CONTENT}
        assert len(registry.requests) == requests, content


def test_cached_packages_count_towards_the_size_limit(registry: Registry, tmp_path: Path) -> None:
    other = "https://registry.npmjs.org/other/-/other-1.0.0.tgz"
    registry.answers[other] = Answer(b"other")
    cache, directory = tmp_path / "cache", tmp_path / "packages"
    cache.mkdir()
    directory.mkdir()
    (cache / package().stored_name).write_bytes(CONTENT)

    packages = (package(), package("other", other, b"other"))
    with pytest.raises(PackageError, match=r"larger than the limit .* other 2\.1\.3"):
        fetch(registry, directory, *packages, cache=cache, max_bytes=len(CONTENT))


def test_a_package_with_another_hash_is_not_kept_and_named(
    registry: Registry, tmp_path: Path
) -> None:
    registry.answers[MS] = Answer(CONTENT + b"!")

    with pytest.raises(PackageError, match=r"^ms 2\.1\.3 from .* does not have the hash"):
        fetch(registry, tmp_path, package())

    assert not list(tmp_path.glob("sha256-*"))
    assert registry.requests == [MS]


def test_a_redirect_is_not_followed(registry: Registry, tmp_path: Path) -> None:
    target = "https://registry.npmjs.org/elsewhere.tgz"
    registry.answers[MS] = Answer(b"", 302, {"Location": target})
    registry.answers[target] = Answer(CONTENT)

    with pytest.raises(PackageError, match="answered with status 302"):
        fetch(registry, tmp_path, package())

    assert registry.requests == [MS]


def test_a_host_that_is_no_registry_is_not_asked(registry: Registry, tmp_path: Path) -> None:
    with pytest.raises(PackageError, match="not on a registry"):
        fetch(registry, tmp_path, package(url="https://example.com/ms-2.1.3.tgz"))
    with pytest.raises(PackageError, match="not on a registry"):
        fetch(registry, tmp_path, package(url=MS.replace("https", "http")))

    assert registry.requests == []


@pytest.mark.parametrize(
    "address",
    [
        "192.88.99.1",
        "10.43.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "192.168.1.1",
        "100.64.0.1",
        "0.0.0.0",  # noqa: S104 - not bound
    ],
)
def test_a_registry_name_that_leads_into_a_private_network_is_not_connected_to(
    address: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def resolve(*_: object, **__: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    def connect(*_: object, **__: object) -> socket.socket:
        raise AssertionError("a connection was tried")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)

    with pytest.raises(PackageError, match="no public address"):
        fetch_packages([package()], tmp_path, HttpsDownloads(), pause_s=0)


def test_the_connection_goes_to_the_address_that_was_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A name that answers differently the second time, as in DNS rebinding.
    answers = iter(["1.1.1.1", "10.0.0.1"])
    connected: list[object] = []

    def resolve(*_: object, **__: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), 443))]

    def connect(address: object, *_: object) -> socket.socket:
        connected.append(address)
        return socket.socket()

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)

    connect_publicly("registry.npmjs.org", 443, 1.0).close()

    assert connected == [("1.1.1.1", 443)]


def test_a_certificate_of_someone_else_is_refused(registry: Registry, tmp_path: Path) -> None:
    def connect(host: str, port: int, timeout_s: float) -> socket.socket:
        return socket.create_connection(("127.0.0.1", registry.port), timeout_s)

    registry.answers[MS] = Answer(CONTENT)

    with pytest.raises(PackageError, match="CERTIFICATE_VERIFY_FAILED"):
        fetch_packages([package()], tmp_path, HttpsDownloads(connect=connect), pause_s=0)

    assert registry.requests == []


def test_nothing_of_the_environment_becomes_a_proxy_or_a_credential(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".netrc").write_text(
        "machine registry.npmjs.org login a password dummy-secret-0000"
    )
    (tmp_path / ".netrc").chmod(0o600)
    registry.answers[MS] = Answer(CONTENT)
    (tmp_path / "packages").mkdir()

    fetch(registry, tmp_path / "packages", package())

    [headers] = registry.headers
    assert set(headers) == {"Host", "Accept-Encoding", "User-Agent"}


def test_packages_beyond_the_size_limit_end_the_fetch(registry: Registry, tmp_path: Path) -> None:
    registry.answers[MS] = Answer(CONTENT)

    with pytest.raises(PackageError, match=r"larger than the limit .* ms 2\.1\.3"):
        fetch(registry, tmp_path, package(), max_bytes=len(CONTENT) - 1)


def test_the_size_limit_counts_all_packages_together(registry: Registry, tmp_path: Path) -> None:
    other = "https://registry.npmjs.org/other/-/other-1.0.0.tgz"
    registry.answers[MS] = Answer(CONTENT)
    registry.answers[other] = Answer(CONTENT + b"2")

    with pytest.raises(PackageError, match=r"larger than the limit .* other 2\.1\.3"):
        fetch(
            registry,
            tmp_path,
            package(),
            package("other", other, CONTENT + b"2"),
            max_bytes=len(CONTENT) * 2,
        )


def test_the_time_limit_ends_the_fetch(registry: Registry, tmp_path: Path) -> None:
    registry.answers[MS] = Answer(CONTENT)

    with pytest.raises(PackageError, match=r"took too long; ms 2\.1\.3"):
        fetch(registry, tmp_path, package(), max_seconds=-1)


def test_what_a_registry_has_not_ends_the_fetch_at_once(registry: Registry, tmp_path: Path) -> None:
    with pytest.raises(PackageError, match="status 404"):
        fetch(registry, tmp_path, package())

    assert registry.requests == [MS]


def test_a_passing_failure_is_tried_again(registry: Registry, tmp_path: Path) -> None:
    registry.answers[MS] = [Answer(b"busy", 503), Answer(CONTENT, sent=10), Answer(CONTENT)]

    fetch(registry, tmp_path, package())

    assert registry.requests == [MS] * 3
    assert (tmp_path / package().stored_name).read_bytes() == CONTENT


def test_a_failure_that_stays_names_the_package(registry: Registry, tmp_path: Path) -> None:
    registry.answers[MS] = Answer(b"busy", 503)

    with pytest.raises(PackageError, match=r"^ms 2\.1\.3 cannot be downloaded: .*status 503"):
        fetch(registry, tmp_path, package())


def test_the_caller_can_end_it(registry: Registry, tmp_path: Path) -> None:
    registry.answers[MS] = Answer(CONTENT)

    def check() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        fetch(registry, tmp_path, package(), check=check)

    assert registry.requests == []


def lockfile(content: bytes) -> bytes:
    entry = {"version": "2.1.3", "resolved": MS, "integrity": integrity(content)}
    return json.dumps({"lockfileVersion": 3, "packages": {"node_modules/ms": entry}}).encode()


def test_the_fetch_pod_reads_its_request_and_says_how_it_went(
    registry: Registry, tmp_path: Path
) -> None:
    registry.answers[MS] = Answer(CONTENT)
    request, packages = tmp_path / "lockfiles", tmp_path / "packages"
    request.mkdir()
    packages.mkdir()
    write_request(request, {"web/package-lock.json": lockfile(CONTENT)}, {"node": "22.24.0"})

    answer = run_fetch(request, packages, registry.downloads())

    assert (answer["error"], answer["packages"]) == (None, 1)
    [stored] = packages.glob("sha512-*")
    assert stored.read_bytes() == CONTENT

    write_request(request, {"web/package-lock.json": lockfile(b"x")}, {"node": "22.24.0"})
    answer = run_fetch(request, packages, registry.downloads())
    assert "ms 2.1.3" in str(answer["error"])

    write_request(request, {"web/package-lock.json": b"{"}, {"node": "22.24.0"})
    answer = run_fetch(request, packages, registry.downloads())
    assert "web/package-lock.json cannot be read" in str(answer["error"])


def test_a_registry_that_trickles_cannot_outlast_the_time_limit(tmp_path: Path) -> None:
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def trickle() -> None:
        theirs.recv(4096)
        theirs.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
        while not stop.wait(0.01):
            theirs.sendall(b"x")

    class Untouched(ssl.SSLContext):
        def wrap_socket(self, sock: socket.socket, *_: Any, **__: Any) -> Any:
            return sock

    threading.Thread(target=trickle, daemon=True).start()
    downloads = HttpsDownloads(
        connect=lambda host, port, timeout_s: ours, context=Untouched(ssl.PROTOCOL_TLS_CLIENT)
    )
    began = time.monotonic()
    try:
        with pytest.raises(PackageError, match="took too long"):
            fetch_packages([package()], tmp_path, downloads, max_seconds=0.3)
    finally:
        stop.set()

    assert time.monotonic() - began < 5
