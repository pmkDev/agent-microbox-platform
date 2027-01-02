"""The image store: the signed box images and toolchain bundles that every microVM run starts
from, so that no run downloads them again (ADR-0022, agent-microbox's ADR-0015).

:func:`fill` runs ``microbox fetch`` in a pod of its own, which ./setup starts. That pod alone
writes the store and reaches a registry. The store is not trusted: ``microbox run --store``
checks the signature and every byte of what it takes, on every use, and refuses an entry that
was changed.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import cast

#: A download that breaks off is tried again; microbox goes on with what it has already stored.
_ATTEMPTS = 3
#: Before the second attempt, and twice as long before the third: a registry or a name server
#: that is gone for a moment is back by then.
_PAUSE_S = 10.0
#: The directory of one image or bundle, named after its pinned digest.
_ENTRY = re.compile(r"sha256-[0-9a-f]{64}")


class StoreError(Exception):
    """The store does not hold everything that was asked for."""


def fill(
    store: Path,
    images: Sequence[str],
    toolchains: Sequence[str],
    *,
    microbox: str = "microbox",
    pause_s: float = _PAUSE_S,
) -> None:
    """Put ``images`` and ``toolchains`` into ``store``, and delete every other entry: what no
    run of this installation can use, such as the images of the release before. So the store
    holds no more than what is named."""
    command = [microbox, "fetch", "--store", str(store), "--json"]
    for image in images:
        command += ["--image", image]
    for toolchain in toolchains:
        command += ["--toolchain", toolchain]
    stored = _stored(_fetch(command, pause_s))
    for name, digest, result in stored:
        print(f"{name}: {result} ({digest})")
    keep = {digest.replace(":", "-") for _, digest, _ in stored}
    for entry in os.scandir(store):
        if _ENTRY.fullmatch(entry.name) and entry.name not in keep:
            shutil.rmtree(entry.path)
            print(f"deleted {entry.name}, which is no longer pinned")


def _fetch(command: list[str], pause_s: float) -> bytes:
    """What ``microbox fetch`` answered, once it succeeded."""
    attempt = 1
    while True:
        done = subprocess.run(  # noqa: S603 - microbox with arguments from the chart
            command, stdout=subprocess.PIPE, check=False
        )
        if done.returncode == 0:
            return done.stdout
        why = f"microbox fetch exited {done.returncode}"
        if attempt == _ATTEMPTS:
            raise StoreError(f"{why} {_ATTEMPTS} times; its messages are above")
        print(f"attempt {attempt} of {_ATTEMPTS}: {why}, trying again", file=sys.stderr)
        time.sleep(pause_s * attempt)
        attempt += 1


def _stored(output: bytes) -> list[tuple[str, str, str]]:
    """Name, digest and result of each entry in ``microbox fetch --json``'s answer."""
    try:
        document = cast(dict[str, list[dict[str, str]]], json.loads(output))
        return [
            (entry["name"], entry["image"].rpartition("@")[2], entry["result"])
            for entry in document["stored"]
        ]
    except (ValueError, KeyError, TypeError) as error:
        raise StoreError(f"microbox fetch gave no usable answer: {error}") from error
