"""The decisions of ``.github/workflows/ci-evidence.yml`` (docs/ci-evidence.md, ADR-0013):
which runs call Claude (main only, in the ``evidence`` environment), that every other run
uses the mock model and holds no credential, that a fork never runs it, that only the
real run can mint an OIDC token and the recording's third-party container cannot, and
what the federation check does without configuration, and that a change to any file the
workflow uses starts it. The job conditions are evaluated, the check's script is run, and
the files are read from the workflow file itself and what it runs."""

import importlib
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from amp_eval.testing.github_expressions import evaluate

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "ci-evidence.yml"
REPOSITORY = "pmkDev/agent-microbox-platform"
FORK = "someone/agent-microbox-platform"


def _workflow() -> dict[str, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 1.1 reads the key `on` as true.
    if True in loaded:
        loaded["on"] = loaded.pop(True)
    return loaded


def _jobs() -> dict[str, dict[str, Any]]:
    return _workflow()["jobs"]


def _run(
    event: str,
    ref: str,
    *,
    upstream: str = "",
    repository: str = REPOSITORY,
    head_repository: str = "",
) -> dict[str, str]:
    return {
        "github.event_name": event,
        "github.ref": ref,
        "github.repository": repository,
        "github.event.pull_request.head.repo.full_name": head_repository,
        # Outside a dispatch the inputs are empty.
        "inputs.upstream": upstream,
    }


# Which job each run gets: "claude", "mock" or None.
RUNS: dict[str, tuple[dict[str, str], str | None]] = {
    "schedule": (_run("schedule", "refs/heads/main"), "claude"),
    "dispatch on main": (_run("workflow_dispatch", "refs/heads/main", upstream="claude"), "claude"),
    "dispatch on main, mock": (
        _run("workflow_dispatch", "refs/heads/main", upstream="mock"),
        "mock",
    ),
    "dispatch on a branch": (
        _run("workflow_dispatch", "refs/heads/amp/a23-ci-evidence", upstream="claude"),
        "mock",
    ),
    "push to a branch": (_run("push", "refs/heads/amp/a23-ci-evidence"), "mock"),
    "push to main": (_run("push", "refs/heads/main"), "mock"),
    "pull request from this repository": (
        _run("pull_request", "refs/pull/7/merge", head_repository=REPOSITORY),
        "mock",
    ),
    "pull request from a fork": (
        _run("pull_request", "refs/pull/8/merge", head_repository=FORK),
        None,
    ),
    "schedule in a fork": (_run("schedule", "refs/heads/main", repository=FORK), None),
    "dispatch in a fork": (
        _run("workflow_dispatch", "refs/heads/main", upstream="claude", repository=FORK),
        None,
    ),
    "push in a fork": (_run("push", "refs/heads/main", repository=FORK), None),
}


@pytest.mark.parametrize("run", RUNS)
def test_each_run_gets_claude_the_mock_or_nothing(run: str) -> None:
    context, expected = RUNS[run]
    jobs = _jobs()

    got = [
        upstream
        for upstream, job in (("claude", "evidence-claude"), ("mock", "evidence-mock"))
        if evaluate(jobs[job]["if"], context)
    ]

    assert got == ([] if expected is None else [expected])


def test_a_fork_cannot_trigger_a_run_with_the_base_repository_s_privileges() -> None:
    triggers = _workflow()["on"]

    assert "pull_request_target" not in triggers
    assert "workflow_run" not in triggers
    assert triggers["workflow_dispatch"]["inputs"]["upstream"]["default"] == "claude"


def test_only_the_real_run_can_mint_an_oidc_token_and_only_in_the_evidence_environment() -> None:
    workflow = _workflow()

    assert workflow["permissions"] == {}
    minting = [name for name, job in workflow["jobs"].items() if "id-token" in job["permissions"]]
    assert minting == ["evidence-claude"]
    claude = workflow["jobs"]["evidence-claude"]
    assert claude["permissions"] == {"contents": "read", "id-token": "write"}
    # The environment makes the OIDC subject repo:<repository>:environment:evidence, which
    # the federation rule pins together with this workflow on main (docs/ci-evidence.md).
    assert claude["environment"] == "evidence"
    for name in ("evidence-mock", "recording"):
        assert "environment" not in workflow["jobs"][name]


def test_no_job_but_the_real_run_reads_a_secret_or_a_federation_variable() -> None:
    for name, job in _jobs().items():
        text = yaml.safe_dump(job)
        if name == "evidence-claude":
            continue
        assert "secrets." not in text, name
        assert "vars." not in text, name


def test_the_recording_s_container_runs_without_credentials_or_oidc() -> None:
    jobs = _jobs()
    containers = {
        name: step["uses"]
        for name, job in jobs.items()
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("docker://")
    }

    assert list(containers) == ["recording"]
    image = containers["recording"]
    assert re.fullmatch(r"docker://ghcr\.io/charmbracelet/vhs:v[\d.]+@sha256:[0-9a-f]{64}", image)
    assert jobs["recording"]["permissions"] == {"actions": "read"}


def test_every_action_is_pinned_by_commit() -> None:
    for job in _jobs().values():
        for step in job["steps"]:
            uses = str(step.get("uses", ""))
            if uses and not uses.startswith("docker://"):
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), uses


def test_nothing_is_uploaded_before_the_leak_check() -> None:
    for name in ("evidence-claude", "evidence-mock"):
        steps = _jobs()[name]["steps"]
        upload = next(s for s in steps if "upload-artifact" in str(s.get("uses", "")))
        leaks = next(s for s in steps if s.get("id") == "leaks")
        assert steps.index(leaks) < steps.index(upload)
        assert upload["if"] == "always() && steps.leaks.outcome == 'success'"
        assert "amp_eval.evidence leak-check" in leaks["run"]
        assert '--secret-file "$RUNNER_TEMP/ci-evidence/credential"' in leaks["run"]


def _config_step() -> dict[str, Any]:
    steps = _jobs()["evidence-claude"]["steps"]
    return next(step for step in steps if step.get("id") == "config")


def _check(tmp_path: Path, event: str, **variables: str) -> tuple[int, dict[str, str], str]:
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    output.write_text("")
    environment = {
        "PATH": "/usr/bin:/bin",
        "EVENT": event,
        "RULE_ID": "",
        "WIF_ORGANIZATION_ID": "",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        **variables,
    }
    done = subprocess.run(  # noqa: S603
        # As the runner runs a step: bash --noprofile --norc -eo pipefail.
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _config_step()["run"]],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return done.returncode, outputs, done.stdout


def test_the_check_reads_the_evidence_rule_of_the_environment() -> None:
    assert _config_step()["env"]["RULE_ID"] == "${{ vars.ANTHROPIC_EVIDENCE_FEDERATION_RULE_ID }}"
    job_env = _jobs()["evidence-claude"]["env"]
    assert job_env["WIF_ORGANIZATION_ID"] == "${{ vars.ANTHROPIC_ORGANIZATION_ID }}"


def test_the_weekly_run_fails_without_configuration(tmp_path: Path) -> None:
    code, outputs, stdout = _check(tmp_path, "schedule")

    assert code == 1
    assert outputs == {"configured": "false"}
    assert "::error title=CI evidence not configured::" in stdout


def test_a_dispatch_without_configuration_gives_a_notice_and_calls_no_model(
    tmp_path: Path,
) -> None:
    code, outputs, stdout = _check(tmp_path, "workflow_dispatch", RULE_ID="fdrl_evidence")

    assert code == 0
    assert outputs == {"configured": "false"}
    assert "::notice title=CI evidence not configured::" in stdout
    # Everything after the check, the checkout and ./setup included, waits for it, or for
    # a step that does (the upload waits for the leak check).
    for step in _jobs()["evidence-claude"]["steps"][1:]:
        condition = step["if"]
        assert (
            "steps.config.outputs.configured == 'true'" in condition
            or "steps.leaks.outcome == 'success'" in condition
            or "steps.upload.outcome == 'success'" in condition
        ), step


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_a_configured_run_federates_with_the_evidence_rule(tmp_path: Path, event: str) -> None:
    code, outputs, _ = _check(
        tmp_path, event, RULE_ID="fdrl_evidence", WIF_ORGANIZATION_ID="org-0000"
    )

    assert code == 0
    assert outputs == {"configured": "true", "rule_id": "fdrl_evidence"}


def test_the_token_refresher_gets_the_rule_the_check_chose() -> None:
    steps = _jobs()["evidence-claude"]["steps"]
    run = next(step for step in steps if step.get("id") == "run")

    assert run["env"]["ANTHROPIC_FEDERATION_RULE_ID"] == "${{ steps.config.outputs.rule_id }}"
    assert run["run"] == ".github/ci-evidence/evidence.sh run claude"
    mock = next(step for step in _jobs()["evidence-mock"]["steps"] if step.get("id") == "run")
    assert mock["run"] == ".github/ci-evidence/evidence.sh run mock"
    assert "env" not in mock


def test_the_pipeline_gives_only_the_refresher_the_oidc_request_variables() -> None:
    script = (ROOT / ".github" / "ci-evidence" / "evidence.sh").read_text()
    # In the order it runs: the functions above it are called from here.
    run = script[script.index("run_scenario() {") :]
    refresher = run.index('"$VENV/amp-wif-token"')
    unset = run.index("unset ACTIONS_ID_TOKEN_REQUEST_URL ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    first_other = run.index("amp_kubectl port-forward")
    scenario = run.index('"$VENV/amp" --url')

    # Started first: no process of the run but the refresher is started before the unset.
    assert refresher < unset < first_other < scenario
    assert unset < min(match.start() for match in re.finditer(r"^ +prove_\w+$", run, re.M))
    assert run.index("&\n") > run.index('"$VENV/amp-wif-token"')
    assert "--actions-mask" in run[refresher:unset]
    # The refresher's log is printed only when no token came, never uploaded.
    assert "refresher.log" not in script[script.index("collect() {") :]


def _tracked() -> set[str]:
    listed = subprocess.run(  # noqa: S603
        ["/usr/bin/git", "-C", str(ROOT), "ls-files", "-z"],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(listed.stdout.split("\0")) - {""}


def _named(text: str, folder: str, tracked: set[str]) -> set[str]:
    """The repository files that a script, a values file or the helmfile names outside its
    comments, as seen from the root or from its own folder. A chart or another folder below
    deploy/ counts with everything in it."""
    found: set[str] = set()
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        for word in re.findall(r"[\w./-]+", re.sub(r"\$\{?AMP_ROOT\}?/", "", line)):
            word = word.removeprefix("./").rstrip("/.")
            for path in (word, f"{folder}/{word}"):
                if path in tracked:
                    found.add(path)
                elif path.startswith("deploy/"):
                    found |= {file for file in tracked if file.startswith(f"{path}/")}
    return {path for path in found if not _named_but_not_used(path)}


def _named_but_not_used(file: str) -> bool:
    """Named in a script, but the run does not depend on it: a page a message points to,
    the evidence ./setup records under docs/ (the tape is the one input there), and lite
    mode's Worker, which full mode does not run."""
    return file.startswith("workers/") or (file.startswith("docs/") and not file.endswith(".tape"))


def _copied_into_the_image(dockerfile: str, tracked: set[str]) -> set[str]:
    """What the image's build takes from the repository."""
    found = {f"{dockerfile}.dockerignore"} & tracked
    for line in (ROOT / dockerfile).read_text(encoding="utf-8").splitlines():
        words = line.split()
        if words[:1] not in (["COPY"], ["ADD"]) or words[1].startswith("--from="):
            continue
        for source in words[1:-1]:
            source = source.removeprefix("./").rstrip("/")
            copied = {f for f in tracked if f == source or f.startswith(f"{source}/")}
            assert copied, f"{dockerfile}: nothing to copy at {source}"
            found |= copied
    return found


def _files_the_workflow_uses() -> set[str]:
    """Followed from the workflow's steps: the scripts they run, what those name, ./setup's
    helmfile and charts, and what goes into the images ./setup builds."""
    tracked = _tracked()
    used = {str(WORKFLOW.relative_to(ROOT))}
    for job in _jobs().values():
        for step in job["steps"]:
            for text in (step.get("run", ""), step.get("with", {}).get("args", "")):
                used |= _named(str(text), ".", tracked)
    unread = list(used - {str(WORKFLOW.relative_to(ROOT))})
    while unread:
        file = unread.pop()
        path = Path(file)
        if path.name.startswith("Dockerfile") and path.suffix != ".dockerignore":
            found = _copied_into_the_image(file, tracked)
        elif "templates" not in path.parts and (
            path.suffix in (".sh", ".yaml", ".gotmpl") or file in ("setup", "teardown")
        ):
            found = _named((ROOT / file).read_text(encoding="utf-8"), str(path.parent), tracked)
        else:
            continue
        unread += found - used
        used |= found
    return used


def _matches(pattern: str, file: str) -> bool:
    """A path filter of GitHub Actions, as far as this workflow writes them: `**` is
    anything, `*` anything within one folder."""
    assert not set(pattern) & set("!?+[]"), f"not understood here: {pattern}"
    parts = {"**": ".*", "*": "[^/]*"}
    regex = "".join(parts.get(p, re.escape(p)) for p in re.split(r"(\*\*|\*)", pattern))
    return re.fullmatch(regex, file) is not None


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_a_change_to_any_file_the_workflow_uses_starts_it(event: str) -> None:
    patterns = _workflow()["on"][event]["paths"]

    missed = sorted(
        file
        for file in _files_the_workflow_uses()
        if not any(_matches(pattern, file) for pattern in patterns)
    )

    assert missed == []


def test_the_files_the_workflow_uses_are_found() -> None:
    # One for each way a file is found, so that a way that stops finding does not pass.
    assert _files_the_workflow_uses() >= {
        ".github/ci-evidence/evidence.sh",  # a step runs it
        "setup",
        "deploy/upstream.sh",  # a script names it
        "deploy/lib.sh",
        "deploy/values/key-proxy-anthropic.yaml",
        "deploy/values/key-proxy-mock.yaml",
        "deploy/charts/amp-key-proxy/templates/deployment.yaml",  # a chart of the helmfile
        "crates/token-refresher/src/main.rs",  # copied into an image
    }


def test_the_runs_are_of_full_mode() -> None:
    # Why the lite mode Worker (workers/) does not count among the files above.
    setups = [
        step["run"]
        for job in _jobs().values()
        for step in job["steps"]
        if "./setup " in str(step.get("run", ""))
    ]

    assert setups
    assert all("--mode full " in run for run in setups)
