"""The repository config: ``.amp.toml`` at the root of a repository (ADR-0018).

It names the toolchains the repository's agents need, in exact versions, and the checks that
the platform runs on an agent's patch, the lockfiles whose packages both have (ADR-0020), and
can raise the box's limits with a reason::

    lockfiles = ["uv.lock"]

    [toolchains]
    python = "3.13.18"

    [checks]
    test = "python3 -m unittest"

    [limits]
    memory_mib = { value = 8192, reason = "linking the workspace needs it" }

It is read from the start commit's objects only (:func:`read_repository_config`), never from a
working tree, so nothing that an agent writes is ever read as one. It is untrusted all the
same: it can only choose from what the platform offers. A key that is not known is an error, and
so is one that is reserved for a feature AMP does not have yet: a repository must never believe
that something is in force which is not.

Which versions there are is microbox's to say: the bundles are pinned in its release. AMP only
checks what microbox would take for a mistake in its command line.

A repository can also hold ``.microbox.toml``, which microbox itself reads from the commit it
starts from. :func:`read_microbox_policy` refuses one that has a say in the run's isolation.
"""

import re
import threading
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from amp_sandbox.backend import Check
from amp_sandbox.workspace import (
    MAX_READ_SECONDS,
    StartFileError,
    StartFileTooLargeError,
    read_start_file,
)

CONFIG_NAME = ".amp.toml"
MAX_CONFIG_BYTES = 64 * 1024
#: agent-microbox's project policy: the only place it takes a run's limits from.
MICROBOX_POLICY = ".microbox.toml"
MAX_POLICY_BYTES = 1024 * 1024
#: What a repository's project policy may set: how large and how long its run is, and which of
#: microbox's own toolchains it gets. Every other key is refused, also one that only a later
#: microbox knows.
_POLICY_KEYS = ("limits", "toolchains")
#: Why the others that microbox v0.3.0 takes from a repository are refused. (It knows
#: `host_service` too, but refuses that in a repository itself; here it is an unknown key.)
_POLICY_REFUSED = {
    "hooks": "its commands would run outside the box; one to run on an agent's patch belongs"
    f" into `[checks]` of {CONFIG_NAME}",
    "egress": "which hosts the box reaches is the platform's to say",
    "profiles": "a profile can open hosts, and which ones a run has is the platform's to say",
    "secrets": "it binds a value from outside the box to hosts",
}
#: What a message shows to someone who has no file yet.
EXAMPLE = """\
[toolchains]
python = "3.13.18"

[checks]
test = "python3 -m unittest"
"""

#: The limits of a box that a repository can set, with agent-microbox's defaults (its
#: configuration.md, Default limits). Raising one needs a reason.
DEFAULT_LIMITS: Mapping[str, int] = {"vcpus": 2, "memory_mib": 4096, "disk_mib": 5120}

#: Keys that will mean something, and why each is refused until then.
_RESERVED = {
    "packages": "it will list packages that may run their scripts online, each with a reason;"
    " until then no package does, so remove it",
    "limits.wall_clock": "a repository cannot set the time limit: whoever starts a run does"
    " (amp run --time-limit), so remove it",
}
#: What a lockfile AMP can read is called, and the toolchain that installs its packages.
LOCKFILES: Mapping[str, str] = {
    "uv.lock": "python",
    "package-lock.json": "node",
    "Cargo.lock": "rust",
}
_MAX_LOCKFILES = 16
_MAX_LOCKFILE_PATH = 512

# As microbox takes them on its command line (its crates/microbox/src/toolchain).
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_VERSION = re.compile(r"(?!.*\.\.)[A-Za-z0-9](?:[A-Za-z0-9.+_-]{0,62}[A-Za-z0-9])?")
_MAX_REASON = 500
_CHECK_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_MAX_CHECKS = 20
#: A command goes into the box as one argument; a longer one belongs into a script.
_MAX_COMMAND_BYTES = 4096
#: TOML's own range. Python reads larger numbers, but cannot show every one of them.
_MAX_INTEGER = 2**63 - 1


class RepositoryConfigError(ValueError):
    """The repository config, or another ``file`` that configures the run, is refused; the
    message says why, on one line."""

    def __init__(self, reason: str, file: str = CONFIG_NAME) -> None:
        super().__init__(f"{file}: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class Toolchain:
    name: str
    version: str

    def __str__(self) -> str:
        """As microbox's ``--toolchain`` takes it."""
        return f"{self.name}@{self.version}"


@dataclass(frozen=True)
class BoxLimit:
    name: str
    value: int
    reason: str | None


@dataclass(frozen=True)
class MicroboxPolicy:
    """A repository's ``.microbox.toml`` without a say in the run's isolation."""

    text: str = ""
    sets_limits: bool = False
    sets_wall_clock: bool = False


@dataclass(frozen=True)
class RepositoryConfig:
    toolchains: tuple[Toolchain, ...] = ()
    limits: tuple[BoxLimit, ...] = ()
    checks: tuple[Check, ...] = ()
    #: Paths from the root of the repository.
    lockfiles: tuple[str, ...] = ()

    @property
    def versions(self) -> dict[str, str]:
        """The version of each toolchain, by name."""
        return {toolchain.name: toolchain.version for toolchain in self.toolchains}


def read_repository_config(
    git_dir: Path,
    commit: str,
    *,
    max_seconds: float = MAX_READ_SECONDS,
    stopped: threading.Event | None = None,
) -> RepositoryConfig | None:
    """The config in ``commit`` of the repository ``git_dir``, None when it has no such file.
    Raises :class:`RepositoryConfigError`, and BackendError when git cannot read the commit."""
    try:
        content = read_start_file(
            git_dir,
            commit,
            CONFIG_NAME,
            max_bytes=MAX_CONFIG_BYTES,
            max_seconds=max_seconds,
            stopped=stopped,
        )
    except StartFileError as error:
        raise RepositoryConfigError(str(error).removeprefix(f"{CONFIG_NAME} ")) from error
    if content is None:
        return None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RepositoryConfigError("not UTF-8 text") from error
    return parse_repository_config(text)


def read_lockfiles(
    git_dir: Path,
    commit: str,
    config: RepositoryConfig,
    *,
    max_bytes: int,
    stopped: threading.Event | None = None,
) -> dict[str, bytes]:
    """The lockfiles that ``config`` names, from ``commit``'s objects, together at most
    ``max_bytes``: they are in memory at once, also in the sandbox service, and a few KiB of git's
    objects can hold them all. Raises :class:`RepositoryConfigError` and BackendError."""
    found: dict[str, bytes] = {}
    left = max_bytes
    for path in config.lockfiles:
        try:
            content = read_start_file(git_dir, commit, path, max_bytes=left, stopped=stopped)
        except StartFileTooLargeError as error:
            raise RepositoryConfigError(
                f"`lockfiles`: together they are larger than the limit of {max_bytes} bytes; {path}"
                " is the one too many"
            ) from error
        except StartFileError as error:
            raise RepositoryConfigError(f"`lockfiles`: {error}") from error
        if content is None:
            raise RepositoryConfigError(f"`lockfiles` has {path}, which the start commit has not")
        found[path] = content
        left -= len(content)
    return found


def read_microbox_policy(git_dir: Path, commit: str) -> MicroboxPolicy:
    """agent-microbox's project policy in ``commit``, an empty one when it has none. Raises
    :class:`RepositoryConfigError` for one with another key than :data:`_POLICY_KEYS`.

    microbox reads the file too, with a parser of its own. What this one cannot read is refused
    as well, never let through: microbox may understand it, and find hooks in it."""

    def refused(reason: str) -> RepositoryConfigError:
        return RepositoryConfigError(reason, MICROBOX_POLICY)

    try:
        content = read_start_file(git_dir, commit, MICROBOX_POLICY, max_bytes=MAX_POLICY_BYTES)
    except StartFileError as error:
        raise refused(str(error).removeprefix(f"{MICROBOX_POLICY} ")) from error
    try:
        text = (content or b"").decode("utf-8")
        policy = tomllib.loads(text)
    except UnicodeDecodeError as error:
        raise refused("not UTF-8 text") from error
    except (ValueError, RecursionError) as error:
        raise refused(f"not TOML: {error}") from error
    for key, value in policy.items():
        if key not in _POLICY_KEYS:
            why = _POLICY_REFUSED.get(key, f"known are {' and '.join(_POLICY_KEYS)}")
            raise refused(
                f"`{_shown_key(key, value)}` is refused: {why}. A repository has no say in its"
                " own isolation"
            )
    limits = policy.get("limits")
    return MicroboxPolicy(
        text,
        sets_limits="limits" in policy,
        sets_wall_clock=isinstance(limits, dict) and "wall_clock" in limits,
    )


def with_microbox_policy(
    config: RepositoryConfig, git_dir: Path, commit: str, highest: Mapping[str, int] | None = None
) -> RepositoryConfig:
    """``config`` with the size and the toolchains that ``commit``'s ``.microbox.toml`` gives a
    box besides, for a box that does not start from that file.

    With ``highest`` nobody else reads the file for the run, microbox neither: then whatever it
    sets has to hold, and a limit above ``highest`` or anything else in it is refused."""

    def refused(reason: str) -> RepositoryConfigError:
        return RepositoryConfigError(reason, MICROBOX_POLICY)

    try:
        text = read_start_file(git_dir, commit, MICROBOX_POLICY, max_bytes=MAX_POLICY_BYTES)
        policy = tomllib.loads((text or b"").decode("utf-8"))
    except (StartFileError, ValueError, RecursionError) as error:
        raise refused(f"cannot be read: {error}") from error
    limits, toolchains = policy.get("limits", {}), policy.get("toolchains", {})
    if not isinstance(limits, dict) or not isinstance(toolchains, dict):
        raise refused("`limits` and `toolchains` must be tables")
    limits, versions = cast(dict[str, object], limits), dict[str, object]()
    for name, named in cast(dict[str, object], toolchains).items():
        entry = cast(dict[str, object], named) if isinstance(named, dict) else {}
        if "version" not in entry or not entry.keys() <= {"version", "reason"}:
            raise refused(
                f"`toolchains.{_shown(name)}` must have a `version`, and at most a reason"
            )
        versions[name] = entry["version"]
    if highest is not None:
        for name in limits.keys() - highest.keys():
            raise refused(
                f"`limits.{_shown(name)}` does not hold in lite mode, which knows"
                f" {', '.join(highest)}: remove it, or start the run in full mode"
            )
    try:
        own = repository_config(
            {
                "limits": {name: limits[name] for name in DEFAULT_LIMITS if name in limits},
                "toolchains": versions,
            }
        )
        if highest is not None:
            check_limits(own, highest)
    except RepositoryConfigError as error:
        raise refused(error.reason) from error
    return replace(
        config,
        toolchains=tuple(dict.fromkeys(config.toolchains + own.toolchains)),
        limits=config.limits or own.limits,
    )


def _shown_key(key: str, value: object) -> str:
    """``key`` in a message; for `egress` with what it sets."""
    if key == "egress" and isinstance(value, dict):
        for name in ("allow", "exclude"):
            if name in value:
                return f"{key}.{name}"
    return _shown(key)


def parse_repository_config(text: str) -> RepositoryConfig:
    """Raises :class:`RepositoryConfigError`."""
    try:
        document = tomllib.loads(text)
    except (ValueError, RecursionError) as error:  # a plain ValueError for an endless number
        raise RepositoryConfigError(f"not TOML: {error}") from error
    return repository_config(document)


def repository_config(document: Mapping[str, object]) -> RepositoryConfig:
    """The config that a parsed file holds. Raises :class:`RepositoryConfigError`."""
    _known(document, ("lockfiles", "toolchains", "checks", "limits"))
    toolchains = _table(document, "toolchains")
    checks = _table(document, "checks")
    limits = _table(document, "limits")
    _known(limits, tuple(DEFAULT_LIMITS), "limits.")
    if len(checks) > _MAX_CHECKS:
        raise RepositoryConfigError(f"`checks` has {len(checks)} entries; at most {_MAX_CHECKS}")
    return RepositoryConfig(
        toolchains=tuple(_toolchain(name, version) for name, version in toolchains.items()),
        limits=tuple(_limit(name, entry) for name, entry in limits.items()),
        checks=tuple(_check(name, command) for name, command in checks.items()),
        lockfiles=_lockfiles(document.get("lockfiles", []), toolchains),
    )


def check_limits(config: RepositoryConfig, highest: Mapping[str, int]) -> None:
    """Refuse a limit above what the platform can give a box."""
    for limit in config.limits:
        if limit.value > highest[limit.name]:
            raise RepositoryConfigError(
                f"`limits.{limit.name}` = {limit.value} is more than this platform gives a"
                f" box: at most {highest[limit.name]}"
            )


def _known(table: Mapping[str, object], known: tuple[str, ...], prefix: str = "") -> None:
    for key in table:
        if key in known:
            continue
        if reserved := _RESERVED.get(prefix + key):
            raise RepositoryConfigError(f"`{prefix}{key}` is reserved: {reserved}")
        raise RepositoryConfigError(
            f"unknown key `{prefix}{_shown(key)}` (known: {', '.join(known)})"
        )


def _shown(text: object) -> str:
    """Text of the file in a message: on one line and not endless."""
    try:
        return repr(text)[1:-1][:80] if isinstance(text, str) else repr(text)[:80]
    except ValueError:  # Python shows no number of more than 4300 digits.
        return "an endless number"


def _table(document: Mapping[str, object], name: str) -> dict[str, object]:
    table = document.get(name, {})
    if not isinstance(table, dict):
        raise RepositoryConfigError(f"`{name}` must be a table")
    return cast(dict[str, object], table)


def _toolchain(name: str, version: object) -> Toolchain:
    if not _NAME.fullmatch(name):
        raise RepositoryConfigError(
            f"`toolchains.{_shown(name)}` is no toolchain's name: lower-case letters, digits"
            " and `-`"
        )
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise RepositoryConfigError(
            f"`toolchains.{name}` must be one exact version in quotes, such as"
            f' "3.13.18", not {_shown(version)}'
        )
    return Toolchain(name, version)


def _lockfiles(entry: object, toolchains: Mapping[str, object]) -> tuple[str, ...]:
    if not isinstance(entry, list) or len(cast(list[object], entry)) > _MAX_LOCKFILES:
        raise RepositoryConfigError(
            f"`lockfiles` must be a list of at most {_MAX_LOCKFILES} paths, before the first"
            ' [table], such as lockfiles = ["uv.lock"]'
        )
    found: list[str] = []
    for path in cast(list[object], entry):
        if not isinstance(path, str) or not _is_plain_path(path):
            raise RepositoryConfigError(
                f"`lockfiles` has {_shown(path)}, which is not a plain path from the root of the"
                " repository"
            )
        name = path.rsplit("/", 1)[-1]
        if name not in LOCKFILES:
            raise RepositoryConfigError(
                f"`lockfiles` has {_shown(path)}; AMP reads {', '.join(LOCKFILES)}"
            )
        if LOCKFILES[name] not in toolchains:
            raise RepositoryConfigError(
                f"`lockfiles` has {_shown(path)}, whose packages need"
                f" `toolchains.{LOCKFILES[name]}`"
            )
        if path in found:
            raise RepositoryConfigError(f"`lockfiles` has {_shown(path)} twice")
        found.append(path)
    if sum(path.rsplit("/", 1)[-1] == "uv.lock" for path in found) > 1:
        # Their packages would share one environment, in versions that nobody locked together.
        raise RepositoryConfigError("`lockfiles` can have one uv.lock only")
    return tuple(found)


def _is_plain_path(path: str) -> bool:
    return (
        len(path) <= _MAX_LOCKFILE_PATH
        and path.isprintable()
        and "\\" not in path
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def _check(name: str, command: object) -> Check:
    if not _CHECK_NAME.fullmatch(name):
        raise RepositoryConfigError(
            f"`checks.{_shown(name)}` is no check's name: at most 64 lower-case letters, digits,"
            " `-` and `_`"
        )
    if (
        not isinstance(command, str)
        or not command.strip()
        or "\0" in command
        or len(command.encode()) > _MAX_COMMAND_BYTES
    ):
        raise RepositoryConfigError(
            f"`checks.{name}` must be one command in quotes, such as"
            f' "python3 -m unittest", of at most {_MAX_COMMAND_BYTES} bytes'
        )
    return Check(name, command)


def _limit(name: str, entry: object) -> BoxLimit:
    value, reason = entry, None
    if isinstance(entry, dict):
        fields = cast(dict[str, object], entry)
        _known(fields, ("value", "reason"), f"limits.{name}.")
        value, reason = fields.get("value"), fields.get("reason")
    if type(value) is not int or not 0 < value <= _MAX_INTEGER:
        raise RepositoryConfigError(
            f"`limits.{name}` must be a positive whole number of at most 64 bits"
        )
    if reason is not None and (not isinstance(reason, str) or len(reason) > _MAX_REASON):
        raise RepositoryConfigError(
            f"the reason of `limits.{name}` must be a text of at most {_MAX_REASON} characters"
        )
    default = DEFAULT_LIMITS[name]
    if value > default and not (reason and reason.strip()):
        raise RepositoryConfigError(
            f"`limits.{name}` = {value} raises the default of {default}, which needs a reason:"
            f' {name} = {{ value = {value}, reason = "..." }}'
        )
    return BoxLimit(name, value, reason)
