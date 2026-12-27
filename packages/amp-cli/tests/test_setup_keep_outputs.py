"""How long ``./setup`` has runs' large outputs kept (``amp_keep_outputs``, deploy/lib.sh).
Deletion is final, so a choice must not be lost by a run of ``./setup`` that does not name it."""

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def keep_outputs(
    state: Path, asked: str, *, disk_full: bool = False, path: str = "/usr/bin:/bin"
) -> subprocess.CompletedProcess[str]:
    """As ``./setup`` calls it. On a full disk a file can still be made, but stays empty."""
    script = (
        'set -euo pipefail; AMP_ROOT=$1; . "$1/deploy/lib.sh"; '
        + ("trap '' XFSZ; ulimit -f 0; " if disk_full else "")
        + 'chosen=$(amp_keep_outputs "$2"); printf "%s\\n" "$chosen"'
    )
    return subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", script, "setup", str(ROOT), asked],
        env={"PATH": path, "HOME": str(state), "AMP_STATE_DIR": str(state / "amp")},
        check=False,
        capture_output=True,
        text=True,
    )


def test_the_last_choice_stays_until_another_is_named(tmp_path: Path) -> None:
    chosen = [keep_outputs(tmp_path, asked).stdout.strip() for asked in ("", "forever", "", "30")]

    assert chosen == ["90", "forever", "forever", "30"]
    assert keep_outputs(tmp_path, "").stdout.strip() == "30"


@pytest.mark.parametrize("asked", ["0", "-1", "030", "1.5", "36501", "all", "9\n0", " "])
def test_what_is_no_time_is_refused_and_not_remembered(tmp_path: Path, asked: str) -> None:
    keep_outputs(tmp_path, "forever")

    refused = keep_outputs(tmp_path, asked)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "--keep-outputs" in refused.stderr
    assert keep_outputs(tmp_path, "").stdout.strip() == "forever"


def test_a_remembered_choice_that_cannot_be_read_is_no_reason_to_delete(tmp_path: Path) -> None:
    (tmp_path / "amp").mkdir()
    (tmp_path / "amp" / "keep-outputs").write_text("foreve\n")

    assert keep_outputs(tmp_path, "").returncode == 1


@pytest.mark.parametrize("found", ["", "\n", "\0\0\0", None])
def test_a_remembered_choice_that_is_lost_is_not_90_days(tmp_path: Path, found: str | None) -> None:
    """Empty, as after a full disk or a power cut, or (None) not a file that can be read."""
    remembered = tmp_path / "amp" / "keep-outputs"
    if found is None:
        remembered.mkdir(parents=True)
    else:
        remembered.parent.mkdir()
        remembered.write_text(found)

    refused = keep_outputs(tmp_path, "")

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "--keep-outputs" in refused.stderr


def test_naming_a_choice_replaces_a_lost_one(tmp_path: Path) -> None:
    (tmp_path / "amp").mkdir()
    (tmp_path / "amp" / "keep-outputs").write_text("")

    assert keep_outputs(tmp_path, "forever").stdout.strip() == "forever"
    assert keep_outputs(tmp_path, "").stdout.strip() == "forever"


@pytest.mark.parametrize("asked", ["", "forever"])
def test_a_choice_that_cannot_be_remembered_stops_setup(tmp_path: Path, asked: str) -> None:
    """Otherwise the next ``./setup`` would not know it, and would have outputs deleted."""
    refused = keep_outputs(tmp_path, asked, disk_full=True)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "cannot remember" in refused.stderr


def test_a_choice_that_cannot_be_remembered_leaves_the_last_one(tmp_path: Path) -> None:
    keep_outputs(tmp_path, "forever")

    assert keep_outputs(tmp_path, "30", disk_full=True).returncode == 1

    assert keep_outputs(tmp_path, "").stdout.strip() == "forever"


def test_setup_refuses_it_before_it_does_anything(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [str(ROOT / "setup"), "--keep-outputs", "0"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 2
    assert "--keep-outputs" in done.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("option", ["--keep-outputs", "--mode", "--upstream", "--corpus"])
def test_an_option_without_its_value_says_how_setup_is_used(tmp_path: Path, option: str) -> None:
    done = subprocess.run(  # noqa: S603
        [str(ROOT / "setup"), option],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
    )

    assert done.returncode == 2
    assert "Usage: ./setup" in done.stderr
    assert list(tmp_path.iterdir()) == []


# --- An installation whose time this state directory does not know (ticket #127) -----------

#: k3s with AMP in it. It answers while ``up`` is there, to k3s's own kubeconfig; ``args`` holds
#: the arguments of the sandbox service, when one is deployed, and ``forbidden`` refuses them.
K3S = """#!/bin/bash
cd "$(dirname "$0")/../cluster" || exit 1
[ -e up ] && [ "$(cat "$KUBECONFIG")" = k3s ] || exit 1
case "$*" in
  *"get deployment "*amp-sandbox-service*)
    [ ! -e forbidden ] || { echo Forbidden >&2; exit 1; }
    [ ! -e args ] || cat args ;;
esac
"""


class Installation:
    """A machine with k3s, and a user who has no state directory."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.cluster = root / "cluster"
        self.state = root / "state"
        self.path = f"{root / 'bin'}:/usr/bin:/bin"
        self.cluster.mkdir()
        self.put("up", "")
        (root / "k3s.yaml").write_text("k3s")
        (root / "bin").mkdir()
        for name, text in {
            "k3s": K3S,
            "sudo": '#!/bin/bash\n[ "$1" = -n ] && shift\nexec "$@"\n',
            # ./setup goes on until it looks for docker.
            "docker": "#!/bin/sh\nexit 1\n",
        }.items():
            (root / "bin" / name).write_text(text)
            (root / "bin" / name).chmod(0o755)

    def put(self, name: str, text: str) -> None:
        (self.cluster / name).write_text(text)

    def keeps(self, days: int) -> None:
        self.put("args", json.dumps(["--port=8080", f"--keep-outputs-days={days}", "--x=1"]))

    def setup(self, *options: str) -> str:
        done = subprocess.run(  # noqa: S603
            ["/bin/bash", str(ROOT / "setup"), "--non-interactive", "--allow-undersized", *options],
            env={
                "PATH": self.path,
                "HOME": str(self.root),
                "AMP_STATE_DIR": str(self.state),
                "AMP_K3S_KUBECONFIG": str(self.root / "k3s.yaml"),
            },
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        assert done.returncode == 1, done.stdout
        return done.stdout


@pytest.fixture
def installation(tmp_path: Path) -> Installation:
    return Installation(tmp_path)


WENT_ON = "docker is installed but its daemon cannot be reached"


@pytest.mark.parametrize(("days", "option"), [(0, "forever"), (30, "30"), (900, "900")])
def test_setup_stops_when_it_would_change_a_time_it_does_not_know(
    installation: Installation, days: int, option: str
) -> None:
    installation.keeps(days)

    output = installation.setup()

    assert f"./setup --keep-outputs {option}\n" in output
    assert WENT_ON not in output
    assert not installation.state.exists()


def test_setup_stops_when_it_cannot_tell_the_deployed_time(installation: Installation) -> None:
    installation.put("forbidden", "")

    output = installation.setup()

    assert "--keep-outputs" in output
    assert WENT_ON not in output


@pytest.mark.parametrize("args", [None, "", '["--port=8080"]', '["--keep-outputs-days=90"]'])
def test_setup_goes_on_when_the_deployed_time_is_90_days_or_none(
    installation: Installation, args: str | None
) -> None:
    """None: no AMP yet, or one from before the time could be chosen."""
    if args is not None:
        installation.put("args", args)

    assert WENT_ON in installation.setup()


def test_setup_goes_on_when_the_time_is_named(installation: Installation) -> None:
    installation.keeps(0)

    assert WENT_ON in installation.setup("--keep-outputs", "30")


def test_setup_goes_on_when_the_time_is_remembered(installation: Installation) -> None:
    installation.keeps(0)
    installation.state.mkdir()
    (installation.state / "keep-outputs").write_text("30\n")

    assert WENT_ON in installation.setup()


def test_setup_stops_for_real_claude_without_its_state_directory_too(
    installation: Installation,
) -> None:
    installation.put("args", "")
    k3s = installation.root / "bin" / "k3s"
    k3s.write_text(
        K3S.replace("esac", '  *"get configmap "*.data.name*) echo -n anthropic ;;\nesac')
    )

    output = installation.setup()

    assert "real Claude is the active upstream" in output
    assert WENT_ON not in output


def test_setup_stops_when_sudo_refuses_to_read_the_kubeconfig(installation: Installation) -> None:
    """It would need sudo later anyway, after it has changed something."""
    installation.keeps(0)
    (installation.root / "bin" / "sudo").write_text("#!/bin/sh\nexit 1\n")
    (installation.root / "bin" / "id").write_text("#!/bin/sh\necho 1000\n")
    (installation.root / "bin" / "id").chmod(0o755)

    output = installation.setup()

    assert "sudo refuses" in output
    assert not installation.state.exists()


def test_a_k3s_that_only_answers_later_is_asked_before_90_days_are_remembered(
    installation: Installation,
) -> None:
    """Stopped when ``./setup`` began, so the first check could not ask it."""
    installation.keeps(0)
    (installation.cluster / "up").unlink()
    assert WENT_ON in installation.setup()

    installation.put("up", "")
    state = installation.root / "amp"
    state.mkdir()
    (state / "kubeconfig").write_text("k3s")
    refused = keep_outputs(installation.root, "", path=installation.path)

    assert (refused.returncode, refused.stdout) == (1, "")
    assert "./setup --keep-outputs forever" in refused.stderr
    assert not (state / "keep-outputs").exists()
