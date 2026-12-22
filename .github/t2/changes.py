#!/usr/bin/env python3
"""T2: what a run of the slow checks needs, by the files a pull request changes.

Writes to $GITHUB_OUTPUT:

- ``platform``: set up the platform and test it. ``false`` only for a pull request that
  changes nothing but text and images (:func:`is_text`).
- ``evidence``: render the platform's recording and screenshots. ``false`` only for a pull
  request that touches none of :data:`EVIDENCE`.

Every other event, and every doubt, answers ``true``: a mistake here costs time, never a
check. Needs ``actions/checkout`` with ``fetch-depth: 2``: a pull request is checked out as
the merge into its base, so the diff to HEAD's first parent is the pull request's change.
"""

import os
import subprocess
from pathlib import PurePosixPath

#: Prefixes of the paths whose change can break or change the platform's evidence itself:
#: the renderers, the monitoring stack with its versions, ./setup and its image builds,
#: whose log the recording replays, and the job that renders. Not every component the
#: shots happen to show.
EVIDENCE = (
    ".github/t2/",
    ".github/workflows/t2-setup.yml",
    "deploy/charts/amp-clickhouse/",
    "deploy/charts/amp-monitoring",
    "deploy/helmfile.yaml",
    "deploy/images.sh",
    "deploy/lib.sh",
    "deploy/monitoring.sh",
    "deploy/pins.env",
    "deploy/values/langfuse",
    "deploy/values/monitoring",
    "deploy/values/prometheus-stack.yaml",
    "docs/evidence/",
    "packages/amp-cli/src/amp_cli/evidence.py",
    "setup",
)


def _git(*arguments: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["/usr/bin/git", *arguments], stdout=subprocess.PIPE, check=True
    )
    return os.fsdecode(done.stdout)


#: What counts as text and images, under docs/. In the repository's root only Markdown
#: does; anywhere else a file can be part of an image or a chart.
TEXT = {".md"}
IMAGES = {".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}


def is_text(name: str) -> bool:
    path = PurePosixPath(name)
    if len(path.parts) == 1:
        return path.suffix in TEXT
    return path.parts[0] == "docs" and path.suffix in TEXT | IMAGES


def changed_files() -> list[str]:
    # Fails when HEAD is not a merge commit.
    _git("rev-parse", "--verify", "--quiet", "HEAD^2")
    # --no-renames: a moved file counts at its old and its new path.
    names = _git("diff", "--name-only", "--no-renames", "-z", "HEAD^1", "HEAD")
    return [name for name in names.split("\0") if name]


def main() -> None:
    needs = {"platform": True, "evidence": True}
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event != "pull_request":
        print(f"event {event}: everything runs")
    else:
        try:
            changed = changed_files()
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"::warning::cannot tell what changed, everything runs: {error}")
        else:
            print(f"{len(changed)} file(s) changed", *map(ascii, changed), sep="\n  ")
            if changed:  # No file at all is a doubt too.
                needs["platform"] = not all(is_text(name) for name in changed)
                needs["evidence"] = any(name.startswith(EVIDENCE) for name in changed)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for what, needed in needs.items():
            line = f"{what}={str(needed).lower()}"
            print(line)
            output.write(f"{line}\n")


if __name__ == "__main__":
    main()
