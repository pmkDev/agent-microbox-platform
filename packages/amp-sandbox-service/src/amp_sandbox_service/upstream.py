"""The key proxy's active upstream, from the ConfigMap that names it, mounted as a directory.

The key proxy's release and ``deploy/upstream.sh`` write it. No sandbox and no agent can reach
it, and nothing a model call says changes it.
"""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Upstream:
    """What the files say at one moment. A field is None when it is not there, never a guess."""

    name: str | None = None
    #: The upstream that a switch has not left yet, so that it may still answer.
    leaving: str | None = None
    #: Which writing of the files this was. The kubelet writes all of them anew with every change
    #: it sees, so it differs after a switch there and back too.
    version: tuple[int, int, int] | None = None


def read_upstream(directory: Path | None) -> Upstream:
    # The name first: the kubelet replaces the files at once, so if a switch goes on in
    # between, `leaving` is only missing when the switch is complete.
    name, version = _read(directory, "name")
    return Upstream(name, _read(directory, "leaving")[0], version)


def _read(directory: Path | None, field: str) -> tuple[str | None, tuple[int, int, int] | None]:
    if directory is None:
        return None, None
    try:
        with (directory / field).open(encoding="utf-8") as file:
            found = os.fstat(file.fileno())
            text = file.read().strip()
    except (OSError, UnicodeDecodeError):
        return None, None
    return text or None, (found.st_dev, found.st_ino, found.st_mtime_ns)
