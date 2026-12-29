"""Which packages a repository's lockfiles name, and where each comes from (ADR-0020).

:func:`locked_packages` reads untrusted lockfiles and answers one :class:`LockedPackage` for
each package a box needs: its URL, on the public registry of its language and nowhere else, and
the hash that its file must have. It reads only text that is in memory, opens no connection and
no archive, and starts no package manager, so no configuration of the repository has a say.

What cannot be honoured exactly is refused with the package's name: another registry, a git or
URL source, a missing or weak hash. Leaving such a package out would only show later, in the
box, as a riddle. The repository's own packages and those from a path in it have no download:
their files are in the box anyway.

It runs twice for each run: where the packages are fetched, and again for each box, in the run
pod or, in lite mode, in a process next to the sandbox service (:mod:`amp_sandbox.lockfile_reader`).
That one takes from the fetched files only what the start commit's lockfiles name.
"""

import base64
import binascii
import json
import re
import tomllib
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import cast

from packaging.markers import Marker, UndefinedEnvironmentName
from packaging.specifiers import SpecifierSet
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

from amp_sandbox.repository_config import LOCKFILES

#: All lockfiles of one run together.
MAX_LOCKFILES_BYTES = 16 * 1024 * 1024
MAX_PACKAGES = 10_000
#: The one host that packages of a toolchain are fetched from.
HOSTS: Mapping[str, str] = {
    "python": "files.pythonhosted.org",
    "node": "registry.npmjs.org",
    "rust": "static.crates.io",
}
_PYPI = "https://pypi.org/simple"
_CRATES_IO = frozenset(
    {"registry+https://github.com/rust-lang/crates.io-index", "sparse+https://index.crates.io/"}
)
#: The C library of the boxes, Debian trixie's (agent-microbox, images/base/Dockerfile): what
#: a manylinux wheel may ask for at most.
_GLIBC_MINOR = 41
_LEGACY_MANYLINUX = {17: "manylinux2014", 12: "manylinux2010", 5: "manylinux1"}
_DIGEST_BYTES = {"sha256": 32, "sha384": 48, "sha512": 64}
_EXACT_PYTHON = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?")
#: What a marker may ask that nobody can answer here: which of the repository's extras and groups
#: is meant (uv asks it for those that conflict), and which kernel the box will have.
_OPEN = r"\b(?:extra|platform_release|platform_version)\b"
_COMPARED = r"\s*(?:[<>=!~]+|not\s+in\b|in\b)\s*"
_QUOTED = r'"[^"]*"'
_OPEN_COMPARISON = re.compile(rf"{_OPEN}{_COMPARED}{_QUOTED}|{_QUOTED}{_COMPARED}{_OPEN}")
_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+!-]{0,254}")
_CRATE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CRATE_VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]{0,127}")
#: Of a URL: what needs no quoting and changes nothing about where it leads.
_URL_PATH = re.compile(r"/[A-Za-z0-9._~@+!%/-]{1,1024}")

Table = Mapping[str, object]


class LockfileError(ValueError):
    """A lockfile, or a package it names, cannot be honoured. The message is one line."""


@dataclass(frozen=True)
class LockedPackage:
    toolchain: str
    name: str
    version: str
    url: str
    algorithm: str
    digest: str
    """The file's hash, in lower-case hex."""

    @property
    def stored_name(self) -> str:
        """What the fetched file is called: nothing of a lockfile's text but the hash."""
        return f"{self.algorithm}-{self.digest}"

    @property
    def file_name(self) -> str:
        """The file's name at its registry."""
        return urllib.parse.unquote(self.url.rsplit("/", 1)[-1])

    def __str__(self) -> str:
        return f"{self.name} {self.version}"


def locked_packages(
    lockfiles: Mapping[str, bytes], toolchains: Mapping[str, str]
) -> tuple[LockedPackage, ...]:
    """The packages of ``lockfiles`` (content by path) for a Linux x86_64 box with
    ``toolchains`` (version by name), each once. Raises :class:`LockfileError`."""
    found: dict[LockedPackage, None] = {}
    for path, content in lockfiles.items():
        toolchain = LOCKFILES[path.rsplit("/", 1)[-1]]
        try:
            text = content.decode("utf-8")
            if toolchain == "python":
                packages = _python(tomllib.loads(text), toolchains["python"])
            elif toolchain == "node":
                packages = _node(_table(json.loads(text), "the file"))
            else:
                packages = _rust(tomllib.loads(text))
            found.update(dict.fromkeys(packages))
        except LockfileError as error:
            raise LockfileError(f"{shown(path)}: {error}") from None
        except (ValueError, RecursionError, UndefinedEnvironmentName) as error:
            reason = shown(str(error)) or type(error).__name__
            raise LockfileError(f"{shown(path)} cannot be read: {reason}") from None
        if len(found) > MAX_PACKAGES:
            raise LockfileError(f"the lockfiles name more than {MAX_PACKAGES} packages")
    return tuple(found)


def shown(text: object, length: int = 200) -> str:
    """Untrusted text in a message: on one line and not endless."""
    return "".join(c if c.isprintable() else "?" for c in str(text)[:length])


# --- uv.lock --------------------------------------------------------------------------------


def _python(document: Table, python: str) -> Iterator[LockedPackage]:
    if not _EXACT_PYTHON.fullmatch(python):
        raise LockfileError(
            f'`toolchains.python` is "{shown(python)}", which is no exact version such as'
            ' "3.13.18", so nothing says which files fit'
        )
    environment = _environment(python)
    _check_environment(document, python, environment)
    entries = [_table(entry, "a package") for entry in _list(document, "package")]
    by_name: dict[str, list[Table]] = {}
    for entry in entries:
        by_name.setdefault(_text(entry, "name"), []).append(entry)
    tags = {tag: rank for rank, tag in enumerate(_tags(python))}
    chosen: dict[str, Table] = {}
    seen: set[tuple[int, str]] = set()
    waiting: list[tuple[Table, str]] = []
    for entry in entries:
        if _is_own(entry):
            # What a developer of the repository can install: every extra and group.
            own = _table(entry.get("optional-dependencies", {}), "`optional-dependencies`")
            waiting += [(entry, ""), *((entry, extra) for extra in own)]

    def want(dependency: Table, extras: str) -> None:
        if _needed(dependency, environment):
            target = _target(dependency, by_name, environment)
            waiting.append((target, ""))
            waiting.extend((target, str(named)) for named in _list(dependency, extras))

    # The groups of a workspace whose root is no project: no package has them.
    manifest = _table(document.get("manifest", {}), "`manifest`")
    groups = _table(manifest.get("dependency-groups", {}), "`manifest.dependency-groups`")
    for group in groups.values():
        for item in _items(group, "a dependency group"):
            want(_table(item, "a dependency"), "extras")
    while waiting:
        entry, extra = waiting.pop()
        if (id(entry), extra) in seen:
            continue
        seen.add((id(entry), extra))
        name = _text(entry, "name")
        if not _is_own(entry) and chosen.setdefault(name, entry) is not entry:
            raise LockfileError(
                f"it has {shown(name)} in two versions for one environment"
                f" ({_version(chosen[name])} and {_version(entry)})"
            )
        for dependency in _dependencies(entry, extra):
            want(dependency, "extra")
    for name in sorted(chosen):
        yield _distribution(chosen[name], tags)


def _check_environment(document: Table, python: str, environment: Mapping[str, str]) -> None:
    """Refuse a lockfile that was not made for the box: uv leaves out what its own environments
    do not need."""
    wanted = document.get("requires-python")
    if wanted is not None and not SpecifierSet(str(wanted)).contains(python, prereleases=True):
        raise LockfileError(f"it needs Python {shown(wanted)}, and `toolchains.python` is {python}")
    supported = _list(document, "supported-markers")
    if supported and not any(_holds(str(marker), environment) for marker in supported):
        raise LockfileError("it is not for Linux x86_64 with the toolchain's Python")


def _holds(marker: str, environment: Mapping[str, str]) -> bool | None:
    """Whether ``marker`` holds in the box, or None when that hangs on what is not known here.

    A marker has ``and`` and ``or`` but no ``not``. So when it comes out the same with all of its
    open comparisons true and with all of them false, they do not matter."""
    text = str(Marker(marker))
    answers = {
        Marker(_OPEN_COMPARISON.sub(f'os_name {compared} "posix"', text)).evaluate(
            dict(environment)
        )
        for compared in ("==", "!=")
    }
    if len(answers) > 1 or re.search(_OPEN, re.sub(_QUOTED, "", _OPEN_COMPARISON.sub("", text))):
        return None
    return answers.pop()


def _needed(dependency: Table, environment: Mapping[str, str]) -> bool:
    marker = dependency.get("marker")
    if marker is None:
        return True
    holds = _holds(str(marker), environment)
    if holds is None:
        raise LockfileError(
            f"nothing says whether {shown(_text(dependency, 'name'))} is needed: that depends on"
            f" `{shown(marker)}`. Extras or groups that conflict are not supported"
        )
    return holds


def _is_own(entry: Table) -> bool:
    """Whether the package is the repository's own, or one from a directory in it."""
    source = _table(entry.get("source"), "`source`")
    return bool({"editable", "virtual", "directory"} & set(source))


def _dependencies(entry: Table, extra: str) -> Iterator[Table]:
    lists: list[object] = []
    if extra:
        optional = _table(entry.get("optional-dependencies", {}), "`optional-dependencies`")
        lists.append(optional.get(extra, []))
    else:
        lists.append(entry.get("dependencies", []))
        if _is_own(entry):
            lists += _table(entry.get("dev-dependencies", {}), "`dev-dependencies`").values()
    for dependencies in lists:
        for dependency in _items(dependencies, "the dependencies"):
            yield _table(dependency, "a dependency")


def _target(
    dependency: Table, by_name: Mapping[str, list[Table]], environment: Mapping[str, str]
) -> Table:
    """The one package that ``dependency`` means; the lockfile says which when there are more."""
    name = _text(dependency, "name")
    matching = [
        entry
        for entry in by_name.get(name, [])
        if all(
            key not in dependency or dependency[key] == entry.get(key)
            for key in ("version", "source")
        )
    ]
    if len(matching) > 1:
        # A group of the workspace's root does not name the version. Each one says where it counts.
        matching = [entry for entry in matching if _counts_in(entry, environment)]
    if len(matching) != 1:
        raise LockfileError(f"it does not say which {shown(name)} a package depends on")
    return matching[0]


def _counts_in(entry: Table, environment: Mapping[str, str]) -> bool:
    markers = _list(entry, "resolution-markers")
    # One that is not decided counts, so that the package is refused as ambiguous.
    return not markers or any(_holds(str(m), environment) is not False for m in markers)


def _distribution(entry: Table, tags: Mapping[object, int]) -> LockedPackage:
    """The best wheel for the box, else the source distribution, which is built in the box."""
    name, version = _text(entry, "name"), _version(entry)
    who = f"{shown(name)} {shown(version)}"
    expected = (canonicalize_name(name), Version(version))
    source = _table(entry.get("source"), "`source`")
    if source != {"registry": _PYPI}:
        kind = next(iter(source), "no source")
        raise LockfileError(
            f"{who} comes from {shown(kind)} {shown(source.get(kind, ''))}; packages come from"
            f" {_PYPI} only"
        )
    ranked: list[tuple[int, Table]] = []
    for item in _list(entry, "wheels"):
        wheel = _table(item, "a wheel")
        try:
            wheel_name, wheel_version, _, wheel_tags = parse_wheel_filename(_file(wheel, who))
        except ValueError:
            continue  # Nothing pip would take either.
        if (wheel_name, wheel_version) != expected:
            raise LockfileError(f"{who} has a wheel of another package")
        fitting = [tags[tag] for tag in wheel_tags if tag in tags]
        if fitting:
            ranked.append((min(fitting), wheel))
    if ranked:
        chosen = min(ranked, key=lambda item: item[0])[1]
    elif "sdist" in entry:
        chosen = _table(entry["sdist"], "`sdist`")
        sdist_name, sdist_version = parse_sdist_filename(_file(chosen, who))
        if (sdist_name, sdist_version) != expected:
            raise LockfileError(f"{who} has the source of another package")
    else:
        raise LockfileError(f"{who} has no file for Linux x86_64 and the toolchain's Python")
    algorithm, _, digest = str(chosen.get("hash", "")).partition(":")
    return _package("python", name, version, _text(chosen, "url"), algorithm, digest)


def _file(distribution: Table, who: str) -> str:
    file = urllib.parse.unquote(_text(distribution, "url").rsplit("/", 1)[-1])
    if not _FILE.fullmatch(file):
        raise LockfileError(f"{who} has a file with an unusual name: {shown(file)}")
    return file


def _version(entry: Table) -> str:
    return _text(entry, "version")


def _environment(python: str) -> dict[str, str]:
    """The box, as the markers of Python packages ask for it. All of it, so that nothing of the
    machine this runs on is left."""
    return {
        "implementation_name": "cpython",
        "implementation_version": python,
        "os_name": "posix",
        "platform_machine": "x86_64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Linux",
        "platform_version": "",
        "python_full_version": python,
        "python_version": ".".join(python.split(".")[:2]),
        "sys_platform": "linux",
        "extra": "",
    }


def _tags(python: str) -> Iterator[object]:
    """What a wheel for the box may be tagged with, the best first."""
    major, minor = (int(part) for part in python.split(".")[:2])
    platforms: list[str] = []
    for glibc in range(_GLIBC_MINOR, 4, -1):
        platforms.append(f"manylinux_2_{glibc}_x86_64")
        if glibc in _LEGACY_MANYLINUX:
            platforms.append(f"{_LEGACY_MANYLINUX[glibc]}_x86_64")
    platforms.append("linux_x86_64")
    interpreter = f"cp{major}{minor}"
    yield from cpython_tags((major, minor), [interpreter], platforms)
    yield from compatible_tags((major, minor), interpreter, platforms)


# --- package-lock.json ----------------------------------------------------------------------


def _node(document: Table) -> Iterator[LockedPackage]:
    if document.get("lockfileVersion") not in (2, 3):
        raise LockfileError("its lockfileVersion is not 2 or 3; `npm install` of npm 7 or later")
    for path, item in _table(document.get("packages"), "`packages`").items():
        entry = _table(item, shown(path))
        # The repository's own packages, and what another package's archive brings along.
        if "node_modules/" not in path or entry.get("link") or entry.get("inBundle"):
            continue
        if not (_runs_on(entry, "os", "linux") and _runs_on(entry, "cpu", "x64")
                and _runs_on(entry, "libc", "glibc")):  # fmt: skip
            continue
        name = str(entry.get("name", path.rsplit("node_modules/", 1)[-1]))
        version = str(entry.get("version", ""))
        who = f"{shown(name)} {shown(version)}"
        resolved = entry.get("resolved")
        if not isinstance(resolved, str):
            raise LockfileError(f"{who} has no `resolved` address")
        if resolved.startswith("file:"):
            continue
        yield _package("node", name, version, resolved, *_integrity(entry, who))


def _runs_on(entry: Table, key: str, box: str) -> bool:
    """npm's rule: a list of what fits, or with ``!`` of what does not. A package that does not
    fit is left out by npm too when it is optional, and refused when it is not."""
    listed = entry.get(key)
    if listed is None:
        return True
    names = [str(name) for name in _items([listed] if isinstance(listed, str) else listed, key)]
    if f"!{box}" in names:
        return False
    wanted = [name for name in names if not name.startswith("!")]
    return not wanted or box in wanted or "any" in wanted


def _integrity(entry: Table, who: str) -> tuple[str, str]:
    """The strongest hash of the entry, which is the one npm checks."""
    found: dict[str, str] = {}
    for part in str(entry.get("integrity", "")).split():
        algorithm, _, encoded = part.partition("?")[0].partition("-")
        try:
            found[algorithm] = base64.b64decode(encoded, validate=True).hex()
        except binascii.Error:
            raise LockfileError(f"{who} has an unreadable hash") from None
    for algorithm in ("sha512", "sha384", "sha256"):
        if algorithm in found:
            return algorithm, found[algorithm]
    return next(iter(found.items()), ("", ""))


# --- Cargo.lock -----------------------------------------------------------------------------


def _rust(document: Table) -> Iterator[LockedPackage]:
    for item in _list(document, "package"):
        entry = _table(item, "a package")
        if "source" not in entry:
            continue  # The repository's own, or one from a path in it.
        name, version = _text(entry, "name"), _version(entry)
        who = f"{shown(name)} {shown(version)}"
        source = _text(entry, "source")
        if source not in _CRATES_IO:
            raise LockfileError(
                f"{who} comes from {shown(source)}; packages come from crates.io only"
            )
        if not _CRATE.fullmatch(name) or not _CRATE_VERSION.fullmatch(version):
            raise LockfileError(f"{who} is no crate's name and version")
        file = urllib.parse.quote(f"{name}-{version}.crate")
        url = f"https://{HOSTS['rust']}/crates/{name}/{file}"
        yield _package("rust", name, version, url, "sha256", str(entry.get("checksum", "")))


# --- all of them ----------------------------------------------------------------------------


def _package(
    toolchain: str, name: str, version: str, url: str, algorithm: str, digest: str
) -> LockedPackage:
    who = f"{shown(name)} {shown(version)}"
    host = HOSTS[toolchain]
    prefix = f"https://{host}"
    path = url.removeprefix(prefix)
    if path == url or not _URL_PATH.fullmatch(path) or ".." in urllib.parse.unquote(path):
        raise LockfileError(f"{who} comes from {shown(url)}; packages come from {prefix}/ only")
    if not digest:
        raise LockfileError(f"{who} has no hash, so nothing says which file is meant")
    if algorithm not in _DIGEST_BYTES:
        raise LockfileError(
            f"{who} has only a {shown(algorithm)} hash; AMP takes {', '.join(_DIGEST_BYTES)}"
        )
    if not re.fullmatch(rf"[0-9a-f]{{{_DIGEST_BYTES[algorithm] * 2}}}", digest):
        raise LockfileError(f"{who} has a malformed hash")
    return LockedPackage(toolchain, shown(name), shown(version), url, algorithm, digest)


def _table(value: object, what: str) -> Table:
    if not isinstance(value, dict):
        raise LockfileError(f"{what} is not a table")
    return cast(Table, value)


def _items(value: object, what: str) -> Iterable[object]:
    if not isinstance(value, list):
        raise LockfileError(f"{what} is not a list")
    return cast(list[object], value)


def _list(table: Table, key: str) -> list[object]:
    return list(_items(table.get(key, []), f"`{key}`"))


def _text(table: Table, key: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise LockfileError(f"an entry has no `{key}`")
    return value
