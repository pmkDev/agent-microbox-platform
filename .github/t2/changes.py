#!/usr/bin/env python3
"""T2: what a run of the slow checks needs, by the files a pull request changes.

Writes to $GITHUB_OUTPUT:

- ``platform``: set up the platform and test it. ``false`` only for a pull request that
  changes nothing but text and images (:func:`is_text`), which includes the few files nothing
  reads.
- ``evidence``: render the platform's recording and screenshots. ``false`` only for a pull
  request that touches none of :data:`EVIDENCE`.

Every other event, and every doubt, answers ``true``: a mistake here costs time, never a
check. So does a pull request into another branch than main: pointed at main later, it
would bring that branch's changes along with the checks it already has, because GitHub
starts no new run for that.

Needs ``actions/checkout`` with ``fetch-depth: 2``: a pull request is checked out as the
merge into its base, so the diff to HEAD's first parent is the pull request's change.
"""

import os
import subprocess
from dataclasses import dataclass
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


#: What counts as text and images, under docs/. In the repository's root Markdown does,
#: anywhere else a file can be part of an image or a chart: only those of :data:`UNREAD`
#: and :data:`TEMPLATES` count besides.
TEXT = {".md"}
IMAGES = {".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}

#: Files no test, build or deployment reads, by exact path.
UNREAD = {
    # The license's text: no Dockerfile copies it, packages name their license themselves.
    "LICENSE",
    # GitHub alone reads these: the sponsor button, a new pull request's description.
    ".github/FUNDING.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/pull_request_template.md",
    # Renovate alone reads its config. The pins it updates are in other files.
    "renovate.json",
}

#: Directories GitHub alone reads, with the suffixes of its templates there (and of
#: ISSUE_TEMPLATE/config.yml, its issue chooser). Directly in them, not below.
TEMPLATES = {
    ".github/ISSUE_TEMPLATE": {".md", ".yml"},
    ".github/PULL_REQUEST_TEMPLATE": {".md"},
}


#: git's modes of a regular file, and of no file (before it was added, after it was
#: deleted): not a link, whose target can be anything, nor a submodule.
PLAIN = {"100644", "100755", "000000"}


@dataclass(frozen=True)
class Change:
    name: str
    modes: tuple[str, str]


def is_text(change: Change) -> bool:
    if not PLAIN.issuperset(change.modes):
        return False
    path = PurePosixPath(change.name)
    if change.name in UNREAD or path.suffix in TEMPLATES.get(str(path.parent), ()):
        return True
    if len(path.parts) == 1:
        return path.suffix in TEXT
    return path.parts[0] == "docs" and path.suffix in TEXT | IMAGES


def changes() -> list[Change]:
    # Fails when HEAD is not a merge commit.
    _git("rev-parse", "--verify", "--quiet", "HEAD^2")
    # --no-renames: a moved file counts at its old and its new path.
    # Alternately ":<old mode> <new mode> <old object> <new object> <status>" and the path.
    fields = _git("diff", "--raw", "--no-renames", "-z", "HEAD^1", "HEAD").split("\0")[:-1]
    return [
        Change(name, (entry[1:7], entry[8:14]))
        for entry, name in zip(fields[::2], fields[1::2], strict=True)
    ]


def main() -> None:
    needs = {"platform": True, "evidence": True}
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    base = os.environ.get("GITHUB_BASE_REF", "")
    if event != "pull_request" or base != "main":
        print(f"event {event}, base {base or 'none'}: everything runs")
    else:
        try:
            changed = changes()
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            print(f"::warning::cannot tell what changed, everything runs: {error}")
        else:
            print(f"{len(changed)} file(s) changed")
            for change in changed:
                print(f"  {change.name!a}")
            if changed:  # No file at all is a doubt too.
                needs["platform"] = not all(is_text(change) for change in changed)
                needs["evidence"] = any(change.name.startswith(EVIDENCE) for change in changed)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for what, needed in needs.items():
            line = f"{what}={str(needed).lower()}"
            print(line)
            output.write(f"{line}\n")


if __name__ == "__main__":
    main()
