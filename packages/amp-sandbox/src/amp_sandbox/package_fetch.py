"""The package fetch: downloads what lockfiles name, and keeps only what has the right hash
(ADR-0020).

:func:`fetch_packages` puts each package's file into a directory under the name of its hash.
A file gets that name once all of it has arrived and has the hash that the lockfile names. No
package manager runs and no archive is opened, so nothing of a package can run here either.

:class:`HttpsDownloads` is the way out: HTTPS to the hosts of
:data:`amp_sandbox.lockfiles.HOSTS`, at public addresses, without following a redirect. It uses
no proxy and no credential, whatever its environment says. In both modes this runs in a pod of
its own (:func:`run_fetch`, ``amp-microvm-runner fetch``), whose NetworkPolicy is what really bounds
it; the rules here give the same in a message that a person understands.

A package that the package cache has (:mod:`amp_sandbox.package_cache`) is copied from there
instead, under the same condition: the copy has the lockfile's hash.
"""

import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import ssl
import time
import urllib.parse
from collections.abc import Callable, Generator, Iterable, Iterator
from pathlib import Path
from typing import Protocol, cast

from amp_sandbox.lockfiles import (
    HOSTS,
    LockedPackage,
    LockfileError,
    locked_packages,
)

#: What agent-microbox takes as prepared packages by default is 1 GiB, as a tar archive
#: (`packages_bytes`, its configuration.md). A little of it is left for AMP's own files.
MAX_BYTES = 1000 * 1024 * 1024
#: What an archive needs for one file besides its content: its header, those of its
#: directories, and the filling up to whole blocks.
_FILE_OVERHEAD = 3 * 1024
#: How long all downloads of a run may take.
MAX_FETCH_SECONDS = 600
_TIMEOUT_S = 30.0
#: Relays from IPv6, which nobody runs any more. Python counts it as public.
_RELAYS_6TO4 = ipaddress.ip_network("192.88.99.0/24")
_ATTEMPTS = 3
_CHUNK = 256 * 1024

#: In the pod of a fetch: the lockfiles as ``0``, ``1``, ... with :data:`REQUEST_NAME`, which
#: says what they are, and where the packages go.
LOCKFILES_DIR = Path("/var/run/amp/lockfiles")
PACKAGES_DIR = Path("/var/run/amp/packages")
#: The package cache, read-only.
CACHE_DIR = Path("/var/run/amp/package-cache")
REQUEST_NAME = "fetch.json"


class PackageError(Exception):
    """A package cannot be had as its lockfile names it. The message names it."""


class Downloads(Protocol):
    def read(self, url: str) -> contextlib.AbstractContextManager[Iterator[bytes]]:
        """The content of ``url``, piece by piece. Raises :class:`PackageError` for an answer
        that no other attempt will change, and OSError or HTTPException for the rest."""
        ...


def fetch_packages(
    packages: Iterable[LockedPackage],
    directory: Path,
    downloads: Downloads,
    *,
    max_bytes: int = MAX_BYTES,
    max_seconds: float = MAX_FETCH_SECONDS,
    pause_s: float = 1.0,
    check: Callable[[], None] = lambda: None,
    cache: Path | None = None,
) -> int:
    """Put the file of each of ``packages`` into ``directory``; how many of them came from
    ``cache``. ``check`` is called now and then and may raise. Raises :class:`PackageError`, and
    OSError when it cannot write."""
    end = time.monotonic() + max_seconds
    left = max_bytes
    cached = 0
    for package in packages:
        check()
        if (directory / package.stored_name).exists():
            continue
        if cache is not None:
            # Missing, deleted meanwhile, damaged or changed: the download decides.
            with contextlib.suppress(OSError, PackageError):
                with (cache / package.stored_name).open("rb") as file:
                    chunks = iter(lambda: file.read(_CHUNK), b"")
                    size = _store(package, chunks, "the package cache", directory, left, end, check)
                left -= size + _FILE_OVERHEAD
                cached += 1
                continue
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                left -= _fetch(package, directory, downloads, left, end, check) + _FILE_OVERHEAD
                break
            except (OSError, http.client.HTTPException) as error:
                if attempt == _ATTEMPTS:
                    raise PackageError(f"{package} cannot be downloaded: {error!r}") from error
                time.sleep(pause_s * attempt)
    return cached


def _fetch(
    package: LockedPackage,
    directory: Path,
    downloads: Downloads,
    left: int,
    end: float,
    check: Callable[[], None],
) -> int:
    """Download one file; its size."""
    with downloads.read(package.url) as chunks:
        return _store(package, chunks, package.url, directory, left, end, check)


def _store(
    package: LockedPackage,
    chunks: Iterator[bytes],
    source: str,
    directory: Path,
    left: int,
    end: float,
    check: Callable[[], None],
) -> int:
    """Write one file, if it is the lockfile's; its size."""
    found, size = hashlib.new(package.algorithm), 0
    partial = directory / "partial"
    with partial.open("wb") as file:
        for chunk in chunks:
            check()
            size += len(chunk)
            if size > left:
                raise PackageError(
                    f"the packages are larger than the limit for one run; {package} is the one"
                    " too many"
                )
            if time.monotonic() > end:
                raise PackageError(f"fetching the packages took too long; {package} was next")
            found.update(chunk)
            file.write(chunk)
    if found.hexdigest() != package.digest:
        raise PackageError(
            f"{package} from {source} does not have the hash that the lockfile names"
            f" ({package.algorithm} {package.digest}, not {found.hexdigest()})"
        )
    # For others too: the sandbox service, which takes it over into the package cache, has another
    # UID, and in full mode another group. Who else may enter the directory is the
    # hand-over storage's group only.
    partial.chmod(0o644)
    partial.rename(directory / package.stored_name)
    return size


def connect_publicly(host: str, port: int, timeout_s: float) -> socket.socket:
    """A connection to ``host``, unless its name leads into a private network. The address that
    is judged is the one that is used, so a name cannot change its mind in between. IPv4 only,
    like the way out of the cluster: IPv6 has many ways to write a private IPv4 address."""
    failed: OSError = OSError(f"{host} has no address")
    found = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    for _, _, _, _, address in found:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip in _RELAYS_6TO4:
            raise PackageError(f"{host} leads to {ip}, which is no public address")
        try:
            return socket.create_connection((str(ip), port), timeout_s)
        except OSError as error:
            failed = error
    raise failed


Connect = Callable[[str, int, float], socket.socket]


class _Connection(http.client.HTTPSConnection):
    """Opens itself again when the registry has closed it, always through ``connect``."""

    def __init__(self, host: str, connect: Connect, context: ssl.SSLContext) -> None:
        super().__init__(host, context=context)
        self._connect = connect
        self._tls = context

    def connect(self) -> None:
        raw = self._connect(self.host, self.port, _TIMEOUT_S)
        self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)


class HttpsDownloads:
    """HTTPS to the public registries, one connection for each. ``connect`` and ``context`` are
    for tests, whose registry is on this machine."""

    def __init__(
        self,
        *,
        hosts: Iterable[str] = tuple(HOSTS.values()),
        connect: Connect = connect_publicly,
        context: ssl.SSLContext | None = None,
    ) -> None:
        self._hosts = frozenset(hosts)
        self._connect = connect
        self._context = context or ssl.create_default_context()
        self._open: dict[str, _Connection] = {}

    @contextlib.contextmanager
    def read(self, url: str) -> Generator[Iterator[bytes]]:
        address = urllib.parse.urlsplit(url)
        host = address.netloc
        if address.scheme != "https" or host not in self._hosts:
            raise PackageError(f"{url} is not on a registry that packages come from")
        connection = self._open.get(host)
        if connection is None:
            connection = self._open[host] = _Connection(host, self._connect, self._context)
        try:
            headers = {"Accept-Encoding": "identity", "User-Agent": "amp-package-fetch"}
            connection.request("GET", address.path, headers=headers)
            answer = connection.getresponse()
            if answer.status >= 500 or answer.status == 429:
                raise OSError(f"{url} answered with status {answer.status}")
            if answer.status != 200:
                # A redirect too: where it leads was in no lockfile.
                raise PackageError(f"{url} answered with status {answer.status}, not with a file")
            yield _pieces(answer)
        except BaseException:
            # Whatever is left of the answer must not become the next one's.
            self._open.pop(host, connection).close()
            raise


def _pieces(answer: http.client.HTTPResponse) -> Iterator[bytes]:
    # As they come: to wait for a whole piece would let a registry that trickles outlast any
    # time limit.
    while piece := answer.read1(_CHUNK):
        yield piece
    if answer.length:
        raise OSError(f"the connection ended {answer.length} bytes early")


def write_request(directory: Path, lockfiles: dict[str, bytes], toolchains: dict[str, str]) -> None:
    """What the pod of a fetch is given, and nothing else of the repository."""
    for number, content in enumerate(lockfiles.values()):
        (directory / str(number)).write_bytes(content)
    request = {"lockfiles": list(lockfiles), "toolchains": toolchains}
    (directory / REQUEST_NAME).write_text(json.dumps(request))
    for file in directory.iterdir():
        file.chmod(0o640)


def run_fetch(
    request: Path = LOCKFILES_DIR,
    directory: Path = PACKAGES_DIR,
    downloads: Downloads | None = None,
    cache: Path = CACHE_DIR,
) -> dict[str, object]:
    """What the pod of a fetch does. The answer has the ``error`` that ended it, or none, and how
    long the packages took."""
    document = cast(dict[str, object], json.loads((request / REQUEST_NAME).read_text()))
    names = cast(list[str], document["lockfiles"])
    lockfiles = {name: (request / str(i)).read_bytes() for i, name in enumerate(names)}
    try:
        packages = locked_packages(lockfiles, cast(dict[str, str], document["toolchains"]))
        begun = time.monotonic()
        cached = fetch_packages(packages, directory, downloads or HttpsDownloads(), cache=cache)
    except (PackageError, LockfileError) as error:
        return {"uid": os.getuid(), "error": str(error)}
    return {
        "uid": os.getuid(),
        "error": None,
        "packages": len(packages),
        "from_cache": cached,
        "seconds": round(time.monotonic() - begun, 3),
    }
