"""The repository config: ``.amp.toml`` at the root of a repository (ADR-0018).

It names the toolchains the repository's agents need, in exact versions, and can raise the
box's limits with a reason::

    [toolchains]
    python = "3.13.18"

    [limits]
    memory_mib = { value = 8192, reason = "linking the workspace needs it" }

It is read from the start commit's objects only (:func:`read_repository_config`), never from a
working tree, so nothing that an agent writes is ever read as one. It is untrusted all the
same: it can only choose from what the platform offers. A key that is not known is an error, and
so is one that is reserved for a feature AMP does not have yet: a repository must never believe
that something is in force which is not.

Which versions there are is microbox's to say: the bundles are pinned in its release. AMP only
checks what microbox would take for a mistake in its command line.
"""

import re
import threading
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from amp_sandbox.workspace import MAX_READ_SECONDS, StartFileError, read_start_file

CONFIG_NAME = ".amp.toml"
MAX_CONFIG_BYTES = 64 * 1024
#: What a message shows to someone who has no file yet.
EXAMPLE = """\
[toolchains]
python = "3.13.18"
"""

#: The limits of a box that a repository can set, with agent-microbox's defaults (its
#: configuration.md, Default limits). Raising one needs a reason.
DEFAULT_LIMITS: Mapping[str, int] = {"vcpus": 2, "memory_mib": 4096, "disk_mib": 5120}

#: Keys that will mean something, and why each is refused until then.
_RESERVED = {
    "packages": "it will list packages that may run their scripts online, each with a reason;"
    " until then no package does, so remove it",
    "checks": "AMP does not run a repository's checks yet, so remove it",
    "limits.wall_clock": "a repository cannot set the time limit yet: every run has the"
    " platform's, so remove it",
}

# As microbox takes them on its command line (its crates/microbox/src/toolchain).
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_VERSION = re.compile(r"(?!.*\.\.)[A-Za-z0-9](?:[A-Za-z0-9.+_-]{0,62}[A-Za-z0-9])?")
_MAX_REASON = 500
#: TOML's own range. Python reads larger numbers, but cannot show every one of them.
_MAX_INTEGER = 2**63 - 1


class RepositoryConfigError(ValueError):
    """The repository config is refused; the message says why, on one line."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"{CONFIG_NAME}: {reason}")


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
class RepositoryConfig:
    toolchains: tuple[Toolchain, ...] = ()
    limits: tuple[BoxLimit, ...] = ()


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


def parse_repository_config(text: str) -> RepositoryConfig:
    """Raises :class:`RepositoryConfigError`."""
    try:
        document = tomllib.loads(text)
    except (ValueError, RecursionError) as error:  # a plain ValueError for an endless number
        raise RepositoryConfigError(f"not TOML: {error}") from error
    _known(document, ("toolchains", "limits"))
    toolchains = _table(document, "toolchains")
    limits = _table(document, "limits")
    _known(limits, tuple(DEFAULT_LIMITS), "limits.")
    return RepositoryConfig(
        toolchains=tuple(_toolchain(name, version) for name, version in toolchains.items()),
        limits=tuple(_limit(name, entry) for name, entry in limits.items()),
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
