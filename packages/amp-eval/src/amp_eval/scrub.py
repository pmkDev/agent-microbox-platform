"""A JSON-lines log scrubbed with the services' redaction rules before it leaves the
runner (``.github/workflows/evals.yml`` uploads the key proxy's log).

Each JSON object line goes through :func:`amp_common.redaction.redact`; any other line,
which the rules cannot read, is replaced by ``{"event": "unparsed_line_dropped"}``, and
empty lines are dropped.

::

    python -m amp_eval.scrub INPUT OUTPUT
"""

import json
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import cast

from amp_common.redaction import redact

_DROPPED = json.dumps({"event": "unparsed_line_dropped"})


def scrub_lines(lines: Iterable[str]) -> Iterator[str]:
    """``lines`` scrubbed: redacted JSON objects, every other non-empty line dropped."""
    for line in lines:
        if not line.strip():
            continue
        try:
            value: object = json.loads(line)
        except ValueError:
            yield _DROPPED
            continue
        if isinstance(value, dict):
            yield json.dumps(redact(cast(dict[str, object], value)))
        else:
            yield _DROPPED


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m amp_eval.scrub INPUT OUTPUT", file=sys.stderr)
        return 2
    source, target = Path(argv[0]), Path(argv[1])
    lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
    target.write_text("".join(f"{line}\n" for line in scrub_lines(lines)), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
