#!/usr/bin/env python3
"""A person at a terminal who types a command and, when it asks without echo, a key.

    type_key.py COMMAND...        the key on standard input

Opens an interactive bash with a history file of its own on a new terminal, types the
command, types the key as soon as the terminal stops echoing, waits for the command to end
and leaves the shell. Prints what the terminal showed and exits with the command's status.

Meanwhile it looks for the key, as it is and in base64, in the arguments and the environment
of every process on the machine it may read, and afterwards in what the terminal showed and
in the shell's history. Found anywhere, it names the place, never the key, and exits 99. That
is what the proofs of ``deploy/upstream.sh claude-key`` rest on: T1
(packages/amp-cli/tests/test_upstream_script.py) and evidence.sh on a real cluster.
"""

import base64
import os
import pty
import re
import select
import shlex
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

LEAKED = 99
#: As the key: Ctrl-C at the prompt.
CTRL_C = b"\x03"
TIMEOUT_S = 900.0
#: How long the command may take until it asks, or ends.
ASKS_WITHIN_S = 60.0
#: The shell's prompt: the last command's exit status.
PROMPT = re.compile(rb"\[exit:(\d+)\] ")


def places(needles: list[bytes]) -> set[str]:
    """The processes that hold a needle in their arguments or environment right now."""
    found: set[str] = set()
    for process in Path("/proc").glob("[0-9]*"):
        for part in ("cmdline", "environ"):
            try:
                data = (process / part).read_bytes()
                if any(needle in data for needle in needles):
                    found.add(f"{part} of {(process / 'comm').read_text().strip()}")
            except OSError:  # ended meanwhile, or another user's environment
                continue
    return found


def echoes(terminal: int) -> bool:
    return bool(termios.tcgetattr(terminal)[3] & termios.ECHO)


def type_key(command: str, key: bytes, history: Path) -> tuple[int, bytes, set[str]]:
    """The command's status, what the terminal showed, and where the key was seen."""
    terminal, inner = pty.openpty()
    environment = {**os.environ, "HISTFILE": str(history), "PS1": "[exit:$?] "}
    shell = subprocess.Popen(
        ["/usr/bin/setsid", "--ctty", "/bin/bash", "--noprofile", "--norc", "--noediting", "-i"],
        stdin=inner,
        stdout=inner,
        stderr=inner,
        env=environment,
    )
    os.close(inner)
    needles = [key, base64.b64encode(key)] if key not in (b"", CTRL_C) else []
    shown = b""
    leaks: set[str] = set()
    typed_command = typed_key = left = False
    started = time.monotonic()
    while True:
        waited = time.monotonic() - started
        asked_or_ended = typed_key or left
        if waited > TIMEOUT_S or (waited > ASKS_WITHIN_S and not asked_or_ended):
            shell.kill()
            what = "did not end" if asked_or_ended else "did not ask for a key without echo"
            raise SystemExit(f"the command {what}:\n{shown.decode(errors='replace')}")
        leaks |= places(needles)
        if select.select([terminal], [], [], 0.01)[0]:
            try:
                shown += os.read(terminal, 65536)
            except OSError:  # the shell has gone
                break
        prompts = PROMPT.findall(shown)
        if prompts and not typed_command:
            os.write(terminal, command.encode() + b"\n")
            typed_command = True
        elif typed_command and not typed_key and not echoes(terminal):
            os.write(terminal, key if key == CTRL_C else key + b"\n")
            typed_key = True
        elif len(prompts) > 1 and not left:
            os.write(terminal, b"exit\n")
            left = True
    shell.wait()
    os.close(terminal)
    kept = history.read_bytes()
    if command.encode() not in kept:
        raise SystemExit("the shell kept no history, so this proves nothing about it")
    leaks |= {
        place
        for place, data in (("the terminal", shown), ("the shell's history", kept))
        if any(needle in data for needle in needles)
    }
    return int(PROMPT.findall(shown)[1]), shown, leaks


def main() -> int:
    key = sys.stdin.buffer.read().rstrip(b"\n")
    command = shlex.join(sys.argv[1:])
    with tempfile.TemporaryDirectory() as directory:
        status, shown, leaks = type_key(command, key, Path(directory) / "history")
    if leaks:
        print("the key was seen in: " + ", ".join(sorted(leaks)), file=sys.stderr)
        return LEAKED
    print(PROMPT.sub(b"", shown).decode(errors="replace").replace("\r\n", "\n"))
    return status


if __name__ == "__main__":
    sys.exit(main())
