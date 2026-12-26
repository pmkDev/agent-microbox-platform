"""The T2 job's own scripts (``.github/t2``), without a platform: which steps a run needs
(``changes.py``, ticket #37) and whether Langfuse's trace holds clear text
(``check-trace.py``), and that the disk cleanup stays off anyone's own machine."""

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

T2 = Path(__file__).resolve().parents[3] / ".github" / "t2"


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(  # noqa: S603
        ["/usr/bin/git", "-c", "user.name=T1", "-c", "user.email=t1@example.com",
         "-c", "commit.gpgsign=false", *arguments],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip


BASE = {
    "crates/key-proxy/src/main.rs": "fn main() {}\n",
    "docs/evidence/setup/setup.tape": "Set Height 800\n",
    "docs/setup.md": "# Setup\n",
}


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "--all")
    _git(repo, "commit", "--quiet", "--message", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    root.mkdir()
    _git(root, "init", "--quiet", "--initial-branch", "main")
    for path, text in BASE.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    _commit(root, "base")
    return root


def _pull_request(repo: Path, changes: Mapping[str, str | None]) -> None:
    """HEAD as actions/checkout leaves it: the merge of a pull request into its base."""
    _git(repo, "switch", "--quiet", "--create", "topic")
    for path, text in changes.items():
        file = repo / path
        if text is None:
            file.unlink()
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
    _commit(repo, "topic")
    # The base moved on with an evidence file: not the pull request's change.
    _git(repo, "switch", "--quiet", "main")
    (repo / "docs/evidence/README.md").write_text("# Evidence\n")
    _commit(repo, "main moved on")
    _git(repo, "merge", "--quiet", "--no-ff", "--message", "merge", "topic")


def _needs(repo: Path, event: str = "pull_request", base: str = "main") -> dict[str, str]:
    output = repo.parent / "github-output"
    output.touch()
    subprocess.run(  # noqa: S603
        [sys.executable, str(T2 / "changes.py")],
        cwd=repo,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_BASE_REF": base,
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
    )
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.mark.parametrize(
    "path",
    [
        ".github/t2/check-monitoring.sh",
        ".github/workflows/t2-setup.yml",
        "deploy/charts/amp-monitoring-base/dashboards/amp-platform.json",
        "deploy/helmfile.yaml",
        "deploy/pins.env",
        "deploy/values/langfuse.yaml",
        "deploy/lib.sh",
        "docs/evidence/playwright/monitoring.cjs",
        "packages/amp-cli/src/amp_cli/evidence.py",
        "setup",
    ],
)
def test_a_pull_request_on_monitoring_or_evidence_files_renders_the_evidence(
    repo: Path, path: str
) -> None:
    _pull_request(repo, {path: "changed\n", "docs/setup.md": "changed\n"})

    assert _needs(repo)["evidence"] == "true"


@pytest.mark.parametrize(
    "path", ["crates/key-proxy/src/main.rs", "docs/setup.md", "deploy/charts/amp-smoke/new.yaml"]
)
def test_any_other_pull_request_does_not(repo: Path, path: str) -> None:
    _pull_request(repo, {path: "changed\n"})

    assert _needs(repo)["evidence"] == "false"


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md"],
        ["docs/setup.md", "AGENTS.md", "docs/evidence/setup/setup.gif", "docs/adr/0015-new.md"],
    ],
)
def test_a_pull_request_on_text_and_images_only_needs_no_platform(
    repo: Path, paths: list[str]
) -> None:
    _pull_request(repo, dict.fromkeys(paths, "changed\n"))

    assert _needs(repo)["platform"] == "false"


@pytest.mark.parametrize(
    "path",
    [
        "LICENSE",
        ".github/FUNDING.yml",
        ".github/pull_request_template.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/PULL_REQUEST_TEMPLATE/release.md",
        ".github/ISSUE_TEMPLATE/bug.md",
        ".github/ISSUE_TEMPLATE/bug.yml",
        ".github/ISSUE_TEMPLATE/config.yml",
        "renovate.json",
    ],
)
def test_a_pull_request_on_a_file_nothing_reads_needs_no_platform(repo: Path, path: str) -> None:
    _pull_request(repo, {path: "changed\n"})

    assert _needs(repo) == {"platform": "false", "evidence": "false"}


@pytest.mark.parametrize(
    "path",
    [
        ".github/CODEOWNERS",
        ".github/check-rust-toolchain.sh",
        ".github/image-scan-ignore.json",
        ".github/ci-evidence/evidence.sh",
        ".github/t2/scan-images.sh",
        # Builds and `git ls-files` read it.
        ".gitignore",
        # Named almost like a file on the list.
        ".github/release.md",
        ".github/ISSUE_TEMPLATE/form.py",
        ".github/ISSUE_TEMPLATE/nested/bug.md",
        ".github/PULL_REQUEST_TEMPLATE/release.yml",
        "ISSUE_TEMPLATE/bug.yml",
        "crates/key-proxy/LICENSE",
        "LICENSE.sh",
        "docs/renovate.json",
    ],
)
def test_a_file_next_to_the_unread_ones_needs_the_platform(repo: Path, path: str) -> None:
    _pull_request(repo, {path: "changed\n", "docs/setup.md": "changed\n"})

    assert _needs(repo)["platform"] == "true"


def test_a_template_changed_with_a_workflow_needs_everything(repo: Path) -> None:
    _pull_request(
        repo,
        {
            ".github/pull_request_template.md": "changed\n",
            ".github/workflows/t2-setup.yml": "changed\n",
        },
    )

    assert _needs(repo) == {"platform": "true", "evidence": "true"}


@pytest.mark.parametrize(
    "path",
    [
        "crates/key-proxy/src/main.rs",
        # Under docs/, but neither text nor image.
        "docs/evidence/setup/setup.tape",
        "docs/evidence/playwright/monitoring.cjs",
        "docs/evidence/setup/smoke.json",
        "docs/README.md.sh",
        # Text and images elsewhere can be part of an image or a chart.
        "crates/key-proxy/README.md",
        "logo.png",
        ".github/workflows/ci.yml",
    ],
)
def test_any_other_file_needs_the_platform(repo: Path, path: str) -> None:
    _pull_request(repo, {path: "changed\n", "docs/setup.md": "changed\n"})

    assert _needs(repo)["platform"] == "true"


@pytest.mark.parametrize("base", ["amp/other-topic", ""])
def test_a_pull_request_into_another_branch_than_main_needs_everything(
    repo: Path, base: str
) -> None:
    # Pointed at main later, it brings the other branch's changes along and keeps the
    # checks it has: GitHub starts no new run for that.
    _pull_request(repo, {"docs/setup.md": "changed\n"})

    assert _needs(repo, base=base) == {"platform": "true", "evidence": "true"}


@pytest.mark.parametrize("path", ["docs/link.md", "LICENSE", ".github/pull_request_template.md"])
def test_a_link_named_like_text_is_not_text(repo: Path, path: str) -> None:
    _git(repo, "switch", "--quiet", "--create", "links")
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).symlink_to(repo / "crates/key-proxy/src/main.rs")
    _commit(repo, "a link")
    _git(repo, "switch", "--quiet", "main")
    _git(repo, "merge", "--quiet", "--no-ff", "--message", "merge", "links")

    assert _needs(repo)["platform"] == "true"


def test_a_file_moved_or_deleted_counts_where_it_was(repo: Path) -> None:
    source = "crates/key-proxy/src/main.rs"
    _pull_request(repo, {source: None, "docs/main.md": BASE[source]})

    assert _needs(repo)["platform"] == "true"


def test_a_file_name_that_is_not_utf_8_is_just_another_file(repo: Path) -> None:
    _pull_request(repo, {os.fsdecode(b"docs/caf\xe9.md"): "changed\n"})

    assert _needs(repo)["evidence"] == "false"


def test_an_evidence_file_moved_away_or_deleted_counts_as_changed(repo: Path) -> None:
    tape = "docs/evidence/setup/setup.tape"
    _pull_request(repo, {tape: None, "docs/setup.tape": BASE[tape]})

    assert _needs(repo)["evidence"] == "true"


@pytest.mark.parametrize("event", ["push", "workflow_dispatch", "schedule"])
def test_every_run_but_a_pull_request_s_needs_everything(repo: Path, event: str) -> None:
    _pull_request(repo, {"docs/setup.md": "changed\n"})

    assert _needs(repo, event) == {"platform": "true", "evidence": "true"}


def test_a_checkout_that_is_not_a_merge_commit_needs_everything(repo: Path) -> None:
    # For example actions/checkout without fetch-depth: 2, or on the pull request's head.
    (repo / "docs/setup.md").write_text("changed\n")
    _commit(repo, "a plain commit")

    assert _needs(repo) == {"platform": "true", "evidence": "true"}


def _observation(question: str, answer: str = "65.000 Euro") -> dict[str, object]:
    return {"name": "rag-question", "input": {"question": question}, "output": answer}


def _check_trace(
    tmp_path: Path, observations: Sequence[Mapping[str, object]], *options: str
) -> subprocess.CompletedProcess[str]:
    body = tmp_path / "langfuse.json"
    body.write_text(json.dumps({"data": list(observations)}))
    return subprocess.run(  # noqa: S603
        [sys.executable, str(T2 / "check-trace.py"), *options, str(body), "Prognosemodelle",
         "Erika", "Mustermann"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip


PSEUDONYMOUS = "Ich bin [[PERSON_1]] ([[EMAIL_1]]). Gehalt Data Scientist Prognosemodelle?"


MODEL_CALL = {**_observation(PSEUDONYMOUS), "name": "model"}


def test_a_trace_that_holds_pseudonyms_only_passes(tmp_path: Path) -> None:
    done = _check_trace(tmp_path, [MODEL_CALL, _observation(PSEUDONYMOUS)])

    assert done.returncode == 0, done.stderr


def test_the_observations_that_must_hold_the_words_can_be_named(tmp_path: Path) -> None:
    of_a_run = {**MODEL_CALL, "name": "model-call"}

    assert _check_trace(tmp_path, [of_a_run], "--in", "model-call").returncode == 0
    assert _check_trace(tmp_path, [MODEL_CALL], "--in", "model-call").returncode == 3


@pytest.mark.parametrize(
    "leaking",
    [
        _observation("Ich bin [[PERSON_1]] (erika.mustermann@example.com)."),
        _observation(PSEUDONYMOUS, answer="Guten Tag, Erika Mustermann"),
        _observation("Ich bin Erika Mustermann (erika.mustermann@example.com)."),
        # Half a name, or half an address, is a leak too.
        _observation("Ich bin [[PERSON_1]] Mustermann."),
        _observation("Ich bin [[PERSON_1]] ([[PERSON_1]].mustermann@example.com)."),
        {**_observation(PSEUDONYMOUS), "name": "model", "metadata": {"user": "Erika"}},
    ],
)
def test_a_trace_that_holds_a_planted_value_fails(
    tmp_path: Path, leaking: dict[str, object]
) -> None:
    done = _check_trace(tmp_path, [MODEL_CALL, _observation(PSEUDONYMOUS), leaking])

    assert done.returncode == 4
    assert "clear text" in done.stderr


@pytest.mark.parametrize(
    "observations",
    [
        [],
        # The model call is not there yet: it holds the question too.
        [_observation(PSEUDONYMOUS)],
        [_observation("Gehalt Data Scientist Prognosemodelle?")],
        # The trace of another question, for example the evidence's.
        [_observation("Ich bin [[PERSON_1]]. Gehalt Projektleiter:in Tiefbau?")],
    ],
)
def test_no_trace_of_the_question_yet_is_neither(
    tmp_path: Path, observations: list[dict[str, object]]
) -> None:
    assert _check_trace(tmp_path, observations).returncode == 3


@pytest.mark.parametrize("body", ["", "<html>Bad gateway</html>", "[]", '{"data": 1}', None])
def test_an_answer_that_is_not_langfuse_s_is_no_trace_yet(tmp_path: Path, body: str | None) -> None:
    file = tmp_path / "langfuse.json"
    if body is not None:
        file.write_text(body)
    done = subprocess.run(  # noqa: S603
        [sys.executable, str(T2 / "check-trace.py"), str(file), "Prognosemodelle", "Erika"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip

    assert done.returncode == 3, done.stderr


@pytest.mark.parametrize(
    "runner", [{}, {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"}]
)
def test_the_disk_cleanup_refuses_any_machine_but_a_github_hosted_runner(
    tmp_path: Path, runner: dict[str, str]
) -> None:
    for name in ("sudo", "rm"):
        (tmp_path / name).write_text(f"#!/bin/bash\ntouch {tmp_path}/deleted\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(  # noqa: S603
        [str(T2 / "free-disk-space.sh")],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", **runner},
        capture_output=True, text=True, check=False,
    )  # fmt: skip

    assert done.returncode == 1
    assert "GitHub-hosted runners only" in done.stderr
    assert not (tmp_path / "deleted").exists()
