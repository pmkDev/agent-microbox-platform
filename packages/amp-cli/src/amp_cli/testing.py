"""Test support for more than one package (T1): a browser for the tests that open a web page.

Nothing here is used by the ``amp`` command.
"""

import os
import shutil
import subprocess
from pathlib import Path

from amp_cli.evidence import PLAYWRIGHT_IMAGE

#: The locked Playwright package, of the image's version (docs/evidence/playwright).
_PACKAGE = "docs/evidence/playwright"


def browser_command(root: Path, script: str) -> list[str]:
    """What runs ``script``, a path in the repository at ``root``, with a browser: ``node``
    here if it has Playwright's Chromium, otherwise in the pinned image. The caller appends
    the script's one argument."""
    has_browser = (
        "process.exit(require('fs').existsSync(require('playwright').chromium.executablePath())"
        " ? 0 : 1)"
    )
    node = shutil.which("node")
    if node and subprocess.run([node, "-e", has_browser], capture_output=True).returncode == 0:  # noqa: S603
        return [node, str(root / script)]
    docker = shutil.which("docker")
    if not docker:
        raise AssertionError("this test needs a browser: Playwright with Chromium, or Docker")
    inside = (
        f"mkdir /tmp/playwright && cp {_PACKAGE}/package*.json /tmp/playwright && "
        "npm ci --prefix /tmp/playwright --ignore-scripts --no-audit --no-fund >/dev/null && "
        f'NODE_PATH=/tmp/playwright/node_modules exec node {script} "$1"'
    )
    return [
        docker, "run", "--rm", "--ipc=host", "--network", "host",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--env", "HOME=/tmp", "--env", "npm_config_cache=/tmp/.npm",
        "--volume", f"{root}:/work:ro", "--workdir", "/work",
        PLAYWRIGHT_IMAGE, "sh", "-c", inside, "sh",
    ]  # fmt: skip
