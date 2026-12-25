"""``./setup`` offers full mode only where its run pods can start: KVM and AppArmor
(ticket #109). The script itself runs, up to the step after the mode; the devices and the
host's AppArmor are stand-ins."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ENABLED = "sys/module/apparmor/parameters/enabled"
SECURITYFS = "sys/kernel/security/apparmor"
PARSER = "sbin/apparmor_parser"


def _setup(tmp_path: Path, *options: str) -> subprocess.CompletedProcess[str]:
    """``./setup`` until it refuses the model upstream, the step after the mode."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "deploy").symlink_to(ROOT / "deploy")
    # /dev/null is a character device everybody opens read-write, as /dev/kvm must be.
    script = checkout / "setup"
    script.write_text((ROOT / "setup").read_text().replace("/dev/kvm", "/dev/null"))
    script.chmod(0o755)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, code in (("docker", 0), ("sudo", 0), ("k3s", 1), ("nvidia-smi", 1)):
        (stubs / name).write_text(f"#!/bin/sh\nexit {code}\n")
        (stubs / name).chmod(0o755)
    return subprocess.run(  # noqa: S603
        [
            "/bin/bash",
            str(script),
            "--non-interactive",
            "--allow-undersized",
            "--upstream",
            "ollama",
            *options,
        ],
        env={
            **os.environ,
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "AMP_STATE_DIR": str(tmp_path / "state"),
            "AMP_APPARMOR_ROOT": str(tmp_path / "host"),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
    )


def _host(tmp_path: Path, enabled: str = "Y\n", without: str | None = None) -> None:
    host = tmp_path / "host"
    for path, text in ((ENABLED, enabled), (SECURITYFS, None), (PARSER, "")):
        if path == without:
            continue
        (host / path).parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            (host / path).mkdir()
        else:
            (host / path).write_text(text)


def test_full_mode_is_accepted_with_kvm_and_apparmor(tmp_path: Path) -> None:
    _host(tmp_path)
    done = _setup(tmp_path, "--mode", "full")
    assert "[done] full mode" in done.stdout, done.stdout


@pytest.mark.parametrize(
    ("enabled", "without", "problem"),
    [
        ("N\n", None, "AppArmor is not enabled"),
        ("Y\n", ENABLED, "AppArmor is not enabled"),
        ("Y\n", SECURITYFS, "securityfs"),
        ("Y\n", PARSER, "apparmor_parser"),
    ],
)
def test_full_mode_stops_before_it_changes_anything_without_apparmor(
    tmp_path: Path, enabled: str, without: str | None, problem: str
) -> None:
    _host(tmp_path, enabled, without)
    done = _setup(tmp_path, "--mode", "full")
    assert done.returncode == 1, done.stdout
    assert "[failed] full mode is not possible" in done.stdout, done.stdout
    assert problem in done.stdout
    assert "docs/setup.md#apparmor-in-wsl2" in done.stdout
    assert not (tmp_path / "state" / "mode").exists()


def test_without_apparmor_and_without_a_wish_lite_mode_is_the_default(tmp_path: Path) -> None:
    _host(tmp_path, "N\n")
    done = _setup(tmp_path)
    assert "lite mode only" in done.stdout, done.stdout
    assert "full mode\n" not in done.stdout.split("==> Mode")[1]
