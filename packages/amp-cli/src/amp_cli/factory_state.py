"""``amp state``: what a run ran with (``docs/run-interface.md``, Factory state).

The record is printed as the service stored it, so that two runs are compared with ``diff``.
"""

import json
from collections.abc import Callable
from typing import TextIO

import httpx2

from amp_cli.run_interface import RUN_INTERFACE


def show_state(
    http: httpx2.Client,
    run_id: str,
    accepted: Callable[[httpx2.Response], object],
    out: TextIO,
) -> int:
    """Print the factory state of the run ``run_id``. ``accepted`` raises for a refusal."""
    answer = http.get(f"{RUN_INTERFACE}/runs/{run_id}/outputs/factory_state")
    accepted(answer)
    # Escaped where it is not ASCII: nothing in it can act on the terminal.
    print(json.dumps(answer.json(), indent=2), file=out)
    return 0
