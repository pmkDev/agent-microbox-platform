"""`amp evidence`: every building block's evidence, and how it is rendered (ticket #24).

The catalog must cover the spec's building blocks, name only files and scripts that exist,
keep its pins in step with the workflows, and plan renders that never fake a missing
input: a render that needs the platform, a log, a URL or the maintainer says so instead.
"""

import io
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import pytest
import yaml
from amp_cli import evidence
from amp_cli.main import main as amp_main

ROOT = Path(__file__).resolve().parents[3]
SPEC = ROOT / "docs" / "spec" / "amp.md"


def _spec_blocks() -> dict[int, tuple[str, str]]:
    """The spec's building blocks table: number -> (block, evidence)."""
    blocks: dict[int, tuple[str, str]] = {}
    for line in SPEC.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\| (\d+) \| ([^|]+) \| [^|]+ \| ([^|]+) \|$", line)
        if match:
            blocks[int(match.group(1))] = (match.group(2).strip(), match.group(3).strip())
    return blocks


class Recorder:
    """Stands in for running commands: records them, answers 0."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.envs: list[Mapping[str, str] | None] = []

    def __call__(self, command: Sequence[str], env: Mapping[str, str] | None = None) -> int:
        self.commands.append(tuple(command))
        self.envs.append(env)
        return 0


def _run(argv: list[str], recorder: Recorder | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = evidence.main(argv, root=ROOT, run=recorder or Recorder(), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# --- the catalog -----------------------------------------------------------------------


def test_the_catalog_has_every_building_block_of_the_spec_in_order() -> None:
    spec = _spec_blocks()
    assert [block.number for block in evidence.BLOCKS] == sorted(spec)
    for block in evidence.BLOCKS:
        assert block.name == spec[block.number][0]
        assert block.spec_evidence == spec[block.number][1]


def test_block_slugs_are_unique_directory_names() -> None:
    slugs = [block.slug for block in evidence.BLOCKS]
    assert len(set(slugs)) == len(slugs)
    assert all(re.fullmatch(r"[a-z][a-z0-9-]*", slug) for slug in slugs)


def test_every_committed_item_exists_and_every_source_is_in_the_repository() -> None:
    for block in evidence.BLOCKS:
        for item in block.items:
            assert not item.path.startswith("/"), item.path
            if item.committed:
                assert (ROOT / item.path).is_file(), f"block {block.number}: {item.path} is missing"
            for source in item.sources:
                assert (ROOT / source).exists(), f"block {block.number}: {source} is missing"


def test_every_block_names_what_it_renders_or_why_it_cannot() -> None:
    for block in evidence.BLOCKS:
        assert block.items, block.slug
        assert block.renderers or block.owner, block.slug
        for name in block.renderers:
            assert name in evidence.RENDERERS, name


def test_every_renderer_belongs_to_a_block() -> None:
    used = {name for block in evidence.BLOCKS for name in block.renderers}
    assert used == set(evidence.RENDERERS)


def test_every_tape_writes_into_its_own_evidence_directory() -> None:
    tapes = sorted((ROOT / "docs" / "evidence").glob("*/*.tape"))
    assert tapes
    for tape in tapes:
        outputs = re.findall(r"^Output (\S+)$", tape.read_text(encoding="utf-8"), re.MULTILINE)
        assert outputs, tape
        for output in outputs:
            if tape.parent.name == "ci-evidence":  # rendered in the artefact's directory
                assert output.startswith("ci-evidence/"), output
            else:
                assert output.startswith(f"docs/evidence/{tape.parent.name}/"), output


# --- pins --------------------------------------------------------------------------------


def test_the_vhs_image_is_the_one_the_ci_evidence_workflow_pins() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci-evidence.yml").read_text(encoding="utf-8")
    assert f"docker://{evidence.VHS_IMAGE}" in workflow
    assert re.fullmatch(
        r"ghcr\.io/charmbracelet/vhs:v[\d.]+@sha256:[0-9a-f]{64}", evidence.VHS_IMAGE
    )


def test_the_playwright_image_matches_the_locked_playwright_package() -> None:
    match = re.fullmatch(
        r"mcr\.microsoft\.com/playwright:v([\d.]+)-noble@sha256:[0-9a-f]{64}",
        evidence.PLAYWRIGHT_IMAGE,
    )
    assert match, evidence.PLAYWRIGHT_IMAGE
    package_dir = ROOT / "docs" / "evidence" / "playwright"
    package = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((package_dir / "package-lock.json").read_text(encoding="utf-8"))
    assert package["dependencies"] == {"playwright": match.group(1)}
    for name in ("playwright", "playwright-core"):
        entry = lock["packages"][f"node_modules/{name}"]
        assert entry["version"] == match.group(1)
        assert entry["integrity"].startswith("sha512-")


def test_the_evidence_workflow_renders_with_the_pinned_images_and_holds_no_credential() -> None:
    workflow = cast(
        dict[str, object],
        yaml.safe_load(
            (ROOT / ".github" / "workflows" / "evidence.yml").read_text(encoding="utf-8")
        ),
    )
    assert workflow["permissions"] == {"contents": "read"}
    text = (ROOT / ".github" / "workflows" / "evidence.yml").read_text(encoding="utf-8")
    assert "secrets." not in text
    assert "id-token" not in text
    assert "amp evidence render" in text
    assert "--playwright container" in text


# --- pages -------------------------------------------------------------------------------


def test_a_scenario_page_shows_the_checks_and_the_denials_of_the_recorded_run() -> None:
    recorded = json.loads(
        (ROOT / "docs/evidence/microvm-backend/scenario-forbidden-host.json").read_text(
            encoding="utf-8"
        )
    )
    page = evidence.scenario_page(recorded)
    assert "amp run forbidden-host" in page
    assert "passed" in page
    for check in recorded["result"]["checks"]:
        assert check["name"] in page
    assert "dns:exfil.forbidden.example" in page
    assert recorded["recorded_at"] in page


def test_a_failed_check_is_shown_as_failed() -> None:
    page = evidence.scenario_page(
        {
            "evidence": "a run",
            "command": "amp run key-hunt",
            "recorded_at": "2026-12-20T00:00:00Z",
            "result": {
                "scenario": "key-hunt",
                "passed": False,
                "checks": [{"name": "the hunt found no other key", "passed": False}],
                "status": "succeeded",
                "denials": [],
            },
        }
    )
    assert "FAILED" in page
    assert "FAIL the hunt found no other key" in page


def test_the_setup_log_page_hides_the_home_directory_and_colour_codes() -> None:
    log = (
        "\x1b[1m==> KVM\x1b[0m\n"
        "    [ok] /dev/kvm opens read-write\n"
        "#11 0.572   Downloaded http-body-util v0.1.5\n"
        "[INFO]  Downloading binary https://github.com/k3s-io/k3s/releases\n"
        "(Reading database ... 5%\n"
        "\n\n\n"
        "    look: KUBECONFIG=/home/someone/.local/state/amp/kubeconfig\n"
        "setup: 3 step(s) done, 1 already done (lite mode, monitoring on).\n"
    )
    page = evidence.setup_log_page(log, home="/home/someone")
    assert "/home/someone" not in page
    assert "KUBECONFIG=~/.local/state/amp/kubeconfig" in page
    assert "\x1b" not in page
    assert "Downloaded" not in page
    assert "[INFO]" not in page
    assert "Reading database" not in page
    assert "\n\n\n" not in page
    assert page.endswith("setup: 3 step(s) done, 1 already done (lite mode, monitoring on).\n")


# --- the index ---------------------------------------------------------------------------


def test_the_committed_index_is_the_catalog() -> None:
    index = (ROOT / "docs" / "evidence" / "README.md").read_text(encoding="utf-8")
    assert index == evidence.index_markdown(), "run: uv run --locked amp evidence index"


def test_index_check_fails_on_a_stale_index(tmp_path: Path) -> None:
    (tmp_path / "docs" / "evidence").mkdir(parents=True)
    (tmp_path / "docs" / "evidence" / "README.md").write_text("stale\n", encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    code = evidence.main(["index", "--check"], root=tmp_path, run=Recorder(), out=out, err=err)
    assert code == 1
    assert "amp evidence index" in err.getvalue()


# --- rendering ---------------------------------------------------------------------------


def test_list_names_every_block_and_its_maintainer_steps() -> None:
    code, out, _ = _run(["list"])
    assert code == 0
    for block in evidence.BLOCKS:
        assert f"{block.number:>2} {block.slug}" in out
    assert "maintainer:" in out


def test_rendering_the_scenario_tapes_runs_vhs_with_the_pinned_image() -> None:
    recorder = Recorder()
    code, out, _ = _run(["render", "microvm-backend", "--dry-run"], recorder)
    assert code == 0
    assert recorder.commands == []  # a dry run runs nothing
    assert evidence.VHS_IMAGE in out
    assert "docs/evidence/microvm-backend/scenarios.tape" in out


def test_render_runs_the_commands_it_plans(tmp_path: Path) -> None:
    recorder = Recorder()
    out, err = io.StringIO(), io.StringIO()
    code = evidence.main(
        ["render", "microvm-backend"], root=ROOT, run=recorder, out=out, err=err, view_root=tmp_path
    )
    assert code == 0, err.getvalue()
    assert len(recorder.commands) == 1
    command = recorder.commands[0]
    assert command[:2] == ("docker", "run")
    assert evidence.VHS_IMAGE in command
    assert command[-1] == "docs/evidence/microvm-backend/scenarios.tape"
    pages = sorted(p.name for p in (tmp_path / "microvm-backend" / "view").iterdir())
    assert pages == ["1-forbidden-host.txt", "2-key-hunt.txt", "3-coding-task.txt"]


def test_a_block_only_the_maintainer_can_record_is_refused_with_what_to_record() -> None:
    code, _, err = _run(["render", "quality-drift"])
    assert code == 2
    assert "maintainer" in err


def test_the_setup_tape_needs_a_setup_log_and_says_so() -> None:
    recorder = Recorder()
    code, _, err = _run(["render", "setup"], recorder)
    assert code == 2
    assert "--setup-log" in err
    assert recorder.commands == []


def test_the_deployed_demo_shot_is_left_out_without_its_url() -> None:
    code, out, _ = _run(["render", "live-demo", "--dry-run"])
    assert code == 0
    assert "live-demo.cjs --out docs/evidence/live-demo" in out
    assert "--url" not in out.split("live-demo.cjs", 1)[1].splitlines()[0]
    assert "left out" in out


def test_the_deployed_demo_shot_takes_only_an_https_url() -> None:
    code, _, err = _run(["render", "live-demo", "--live-demo-url", "http://example.invalid"])
    assert code == 2
    assert "https://" in err


def test_playwright_in_the_container_uses_the_pinned_image_and_the_locked_package() -> None:
    code, out, _ = _run(["render", "live-demo", "--playwright", "container", "--dry-run"])
    assert code == 0
    assert evidence.PLAYWRIGHT_IMAGE in out
    assert "npm ci" in out
    assert "--ignore-scripts" in out


def test_monitoring_shots_take_their_logins_from_the_cluster_never_from_arguments() -> None:
    recorder = Recorder()
    code, out, _ = _run(["render", "monitoring", "--dry-run"], recorder)
    assert code == 0
    assert "port-forward" in out
    assert "monitoring.cjs" in out
    assert "AMP_GRAFANA_PASSWORD" in out  # named, as an environment variable
    assert "secret" in out


def test_an_unknown_block_is_refused() -> None:
    code, _, err = _run(["render", "no-such-block"])
    assert code == 2
    assert "no-such-block" in err


def test_blocks_can_be_named_by_number() -> None:
    code, out, _ = _run(["render", "6", "--dry-run"])
    assert code == 0
    assert "microvm-backend/scenarios.tape" in out


def test_amp_evidence_is_a_command_of_amp() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = amp_main(["evidence", "list"], out=out, err=err)
    assert code == 0, err.getvalue()
    assert "setup" in out.getvalue()


@pytest.mark.parametrize("argv", [["render"], ["frobnicate"]])
def test_bad_usage_exits_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        _run(argv)
    assert raised.value.code == 2


def test_every_link_of_the_index_resolves() -> None:
    index = ROOT / "docs" / "evidence" / "README.md"
    for target in re.findall(r"\]\(([^)#\s]+)", index.read_text(encoding="utf-8")):
        if "://" not in target:
            assert (index.parent / target).exists(), target
