"""The drift alert rules, tested with ``promtool test rules`` (drift-rules.test.yaml).

promtool is the one in the Prometheus image AMP deploys (``deploy/values/
prometheus-stack.yaml``, pinned by digest), run with Docker and no network; or the binary
``AMP_PROMTOOL`` names. Without either the test fails: it never skips.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RULES = ROOT / "deploy" / "charts" / "amp-monitoring" / "rules" / "drift.yaml"
RULE_TESTS = Path(__file__).with_name("drift-rules.test.yaml")
STACK_VALUES = ROOT / "deploy" / "values" / "prometheus-stack.yaml"
PROMTOOL_VARIABLE = "AMP_PROMTOOL"
# The prometheusSpec image block: registry, repository, tag, sha.
_PROMETHEUS_IMAGE = re.compile(
    r"prometheusSpec:\s*\n\s*image:\s*\n"
    r"\s*registry:\s*(\S+)\s*\n\s*repository:\s*(\S+)\s*\n\s*tag:\s*(\S+)\s*\n\s*sha:\s*([0-9a-f]{64})"
)


def prometheus_image() -> str:
    """The deployed Prometheus image, by tag and digest."""
    found = _PROMETHEUS_IMAGE.search(STACK_VALUES.read_text(encoding="utf-8"))
    if found is None:
        raise RuntimeError(f"{STACK_VALUES}: no Prometheus image pinned by digest")
    registry, repository, tag, sha = found.groups()
    return f"{registry}/{repository}:{tag}@sha256:{sha}"


def promtool_test(tests: Path, rules: Path = RULES.parent) -> subprocess.CompletedProcess[str]:
    """``promtool test rules`` on ``tests``; their ``/rules/drift.yaml`` is in ``rules``."""
    local = os.environ.get(PROMTOOL_VARIABLE)
    if local:
        rewritten = tests.with_name("local.test.yaml")
        rewritten.write_text(tests.read_text().replace("/rules/", f"{rules}/"))
        command = [local, "test", "rules", str(rewritten)]
    else:
        docker = shutil.which("docker")
        if docker is None or subprocess.run([docker, "info"], capture_output=True).returncode:  # noqa: S603
            pytest.fail(f"the drift rule tests need Docker or {PROMTOOL_VARIABLE}")
        command = [
            # As this user, who can read the pytest temporary directories.
            docker, "run", "--rm", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
            "--volume", f"{rules}:/rules:ro",
            "--volume", f"{tests.parent}:/tests:ro",
            "--entrypoint", "/bin/promtool",
            prometheus_image(), "test", "rules", f"/tests/{tests.name}",
        ]  # fmt: skip
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=600)  # noqa: S603


def test_the_drift_rules_pass_their_promtool_tests(tmp_path: Path) -> None:
    tests = tmp_path / RULE_TESTS.name
    shutil.copy(RULE_TESTS, tests)

    done = promtool_test(tests)

    assert done.returncode == 0, done.stdout + done.stderr
    assert "SUCCESS" in done.stdout


def test_the_promtool_tests_catch_a_missing_minimum_runs_guard(tmp_path: Path) -> None:
    # The same tests against rules that alert from 19 runs on must fail.
    (tmp_path / "tests").mkdir()
    tests = tmp_path / "tests" / RULE_TESTS.name
    shutil.copy(RULE_TESTS, tests)
    weakened = tmp_path / "rules"
    weakened.mkdir()
    (weakened / "drift.yaml").write_text(RULES.read_text().replace(">= 20", ">= 19"))

    done = promtool_test(tests, weakened)

    assert done.returncode != 0
    assert "no alert before the baseline has 20 runs" in done.stdout + done.stderr
