"""The decisions of ``.github/workflows/images.yml`` (docs/setup.md, Published images; spec,
Supply chain, user story 83): that only a push to main of this repository publishes and
signs, that a pull request, another branch or a fork builds and scans only, that only the
publishing job can write packages or mint an OIDC token, that the Grype scan gates the
push and, as the required check `images`, every merge, that no other workflow scans, that
every image AMP builds is published under one name, and that the signatures are verified
against exactly this workflow on main. The job and step conditions are
evaluated, and the push and verify steps' scripts are run with stand-in tools, against the
workflow file itself."""

import importlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from amp_eval.testing.github_expressions import evaluate

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "images.yml"
REPOSITORY = "pmkDev/agent-microbox-platform"
FORK = "someone/agent-microbox-platform"
IDENTITY = (
    "https://github.com/pmkDev/agent-microbox-platform/.github/workflows/images.yml@refs/heads/main"
)
ISSUER = "https://token.actions.githubusercontent.com"
SHA = "0123456789abcdef0123456789abcdef01234567"
DIGEST = "sha256:" + "ab" * 32


def _workflow() -> dict[str, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # YAML 1.1 reads the key `on` as true.
    if True in loaded:
        loaded["on"] = loaded.pop(True)
    return loaded


def _jobs() -> dict[str, dict[str, Any]]:
    return _workflow()["jobs"]


def _step(job: str, name: str) -> dict[str, Any]:
    [found] = [step for step in _jobs()[job]["steps"] if step.get("name") == name]
    return found


def _run(event: str, ref: str, repository: str = REPOSITORY) -> dict[str, str]:
    return {"github.event_name": event, "github.ref": ref, "github.repository": repository}


# Whether each run publishes.
RUNS: dict[str, tuple[dict[str, str], bool]] = {
    "push to main": (_run("push", "refs/heads/main"), True),
    "push to a branch": (_run("push", "refs/heads/amp/a26-image-signing"), False),
    "push of a tag": (_run("push", "refs/tags/v1.0.0"), False),
    "pull request from this repository": (_run("pull_request", "refs/pull/7/merge"), False),
    # A fork's pull request runs in this repository's context, as a pull_request event.
    "pull request from a fork": (_run("pull_request", "refs/pull/8/merge"), False),
    "pull request into main": (_run("pull_request", "refs/heads/main"), False),
    "push to main in a fork": (_run("push", "refs/heads/main", FORK), False),
    "dispatch on main": (_run("workflow_dispatch", "refs/heads/main"), False),
}


def _publishing_conditions() -> dict[str, str]:
    jobs = _jobs()
    conditions = {name: jobs[name]["if"] for name in ("publish", "verify")}
    for step in jobs["build"]["steps"]:
        if "if" in step:
            conditions[f"build: {step.get('name', step.get('uses'))}"] = step["if"]
    return conditions


@pytest.mark.parametrize("run", RUNS)
def test_only_a_push_to_main_of_this_repository_publishes(run: str) -> None:
    context, publishes = RUNS[run]
    conditions = _publishing_conditions()

    # The publish and verify jobs, and the build steps that keep the image for publish.
    assert len(conditions) == 4, conditions
    for where, condition in conditions.items():
        assert evaluate(condition, context) is publishes, where


def test_no_trigger_gives_a_fork_or_a_dispatch_the_repository_s_privileges() -> None:
    assert set(_workflow()["on"]) == {"push", "pull_request"}


def test_only_the_publishing_job_can_write_packages_or_mint_an_oidc_token() -> None:
    workflow = _workflow()

    assert workflow["permissions"] == {}
    assert workflow["jobs"]["publish"]["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    assert workflow["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["verify"]["permissions"] == {
        "contents": "read",
        "packages": "read",
        "attestations": "read",
    }
    # The required check only reads the builds' result.
    assert workflow["jobs"]["images"]["permissions"] == {}
    assert set(workflow["jobs"]) == {"build", "images", "publish", "verify"}


def test_the_publishing_job_builds_nothing_and_runs_no_repository_code() -> None:
    publish = _jobs()["publish"]
    text = yaml.safe_dump(publish)
    uses = {str(step["uses"]).split("@")[0] for step in publish["steps"] if "uses" in step}

    assert not re.search(r"docker (buildx )?build\s", text)
    assert "checkout" not in text
    assert uses == {
        "actions/download-artifact",
        "sigstore/cosign-installer",
        "actions/attest",
        "actions/upload-artifact",
    }


def test_the_image_scan_gates_the_push() -> None:
    jobs = _jobs()
    steps = jobs["build"]["steps"]
    names = [step.get("name", step.get("uses")) for step in steps]
    scan = _step("build", "Image scan")
    keep = _step("build", "Keep the scanned image for publish")
    upload = next(step for step in steps if "upload-artifact" in str(step.get("uses", "")))

    # The scan of every image comes before it is kept, and publish needs every image's build.
    assert names.index("Build") < names.index("Image scan") < steps.index(keep)
    assert steps.index(keep) < steps.index(upload)
    assert scan == {
        "name": "Image scan",
        "run": '.github/t2/scan-images.sh "$RUNNER_TEMP/image/ref"',
    }
    assert jobs["publish"]["needs"] == "build"
    assert jobs["verify"]["needs"] == "publish"
    assert "continue-on-error" not in yaml.safe_dump(jobs)


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped"])
def test_the_required_check_passes_only_when_every_image_was_built_and_scanned(
    result: str,
) -> None:
    jobs = _jobs()
    job = jobs["images"]
    [step] = job["steps"]

    # The ruleset of main requires the check by this name; a `name` would rename it.
    assert "name" not in job
    assert job["needs"] == "build"
    # GitHub skips a job whose needs failed, and a skipped required check counts as passed.
    assert job["if"] == "always()"
    assert step["env"] == {"RESULT": "${{ needs.build.result }}"}
    # The builds' result is the matrix's: every image in one job, none left out or excused.
    assert "exclude" not in jobs["build"]["strategy"]["matrix"]
    assert "if" not in jobs["build"]
    run = subprocess.run(  # noqa: S603
        ["/bin/bash", "-e", "-c", step["run"]],
        env={"RESULT": result},
        capture_output=True,
        check=False,
    )
    assert (run.returncode == 0) is (result == "success")


def test_images_are_scanned_in_this_workflow_only() -> None:
    scanning = {
        path.name
        for path in WORKFLOW.parent.glob("*.y*ml")
        if re.search(r"scan-images|grype", path.read_text(encoding="utf-8"), re.IGNORECASE)
    }

    assert scanning == {WORKFLOW.name}


def _built() -> list[dict[str, str]]:
    return _jobs()["build"]["strategy"]["matrix"]["include"]


def test_every_image_amp_builds_is_published_under_one_name() -> None:
    built = _built()
    names = [image["name"] for image in built]
    tracked = subprocess.run(  # noqa: S603
        ["/usr/bin/git", "-C", str(ROOT), "ls-files", "--", "*Dockerfile*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    dockerfiles = {path for path in tracked if not path.endswith(".dockerignore")}
    setup = dict(
        re.findall(r'"([a-z-]+) ((?:crates|packages)/[^"]+)"', (ROOT / "setup").read_text())
    )

    assert {image["dockerfile"] for image in built} == dockerfiles
    assert len(set(names)) == len(names)
    # ./setup's images keep their names: localhost/amp/<name> is ghcr.io/pmkdev/amp-<name>.
    assert len(setup) == 10
    assert setup.items() <= {(image["name"], image["dockerfile"]) for image in built}
    assert _jobs()["publish"]["strategy"]["matrix"]["name"] == names
    assert (
        _step("verify", "Verify every signature and attestation against this workflow on main")[
            "env"
        ]["IMAGES"].split()
        == names
    )
    assert _workflow()["env"]["REGISTRY"] == "ghcr.io/pmkdev"


def test_the_verification_pins_exactly_this_workflow_on_main() -> None:
    step = _step("verify", "Verify every signature and attestation against this workflow on main")

    assert step["env"]["IDENTITY"] == IDENTITY
    assert step["env"]["ISSUER"] == ISSUER
    assert step["env"]["SIGNER_REPOSITORY"] == REPOSITORY
    assert step["env"]["SIGNER_WORKFLOW"] == f"{REPOSITORY}/.github/workflows/images.yml"
    assert '--certificate-identity "$IDENTITY"' in step["run"]
    assert '--certificate-oidc-issuer "$ISSUER"' in step["run"]
    assert "--source-ref refs/heads/main" in step["run"]
    assert "regexp" not in step["run"]
    # The identity names this file.
    assert IDENTITY.split("/.github/workflows/")[1].split("@")[0] == WORKFLOW.name


def test_every_action_is_pinned_by_commit() -> None:
    for job in _jobs().values():
        for step in job["steps"]:
            uses = str(step.get("uses", ""))
            if uses:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), uses


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(
        f'#!/bin/bash\nprintf "%s\\n" "{name} $*" >> "$STUB_LOG"\n{body}\n', encoding="utf-8"
    )
    path.chmod(0o755)


def _bash(script: str, tmp_path: Path, variables: dict[str, str]) -> tuple[int, str, list[str]]:
    log = tmp_path / "calls.log"
    log.touch()
    environment = {
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
        "STUB_LOG": str(log),
        "RUNNER_TEMP": str(tmp_path / "runner"),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_SHA": SHA,
        "REGISTRY": _workflow()["env"]["REGISTRY"],
        **variables,
    }
    done = subprocess.run(  # noqa: S603
        # As the runner runs a step: bash --noprofile --norc -eo pipefail.
        ["/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout, log.read_text().splitlines()


def _push(tmp_path: Path, loaded_id: str) -> tuple[int, str, list[str]]:
    (tmp_path / "bin").mkdir()
    image = tmp_path / "runner" / "image"
    image.mkdir(parents=True)
    (image / "ref").write_text(f"ghcr.io/pmkdev/amp-key-proxy:sha-{SHA}\n")
    (image / "image-id").write_text("sha256:" + "11" * 32 + "\n")
    (image / "image.tar").write_text("")
    _stub(
        tmp_path / "bin",
        "docker",
        f"""case "$1 $2" in
  "image inspect") echo "{loaded_id}" ;;
  "buildx imagetools") echo "{DIGEST}" ;;
esac""",
    )
    step = _step("publish", "Push the scanned image")
    return _bash(step["run"], tmp_path, {"NAME": "key-proxy"})


def test_the_push_publishes_the_scanned_image_and_reports_its_digest(tmp_path: Path) -> None:
    code, _, calls = _push(tmp_path, "sha256:" + "11" * 32)
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())

    assert code == 0
    assert f"docker load --input {tmp_path}/runner/image/image.tar" in calls
    assert calls[-3:] == [
        f"docker push ghcr.io/pmkdev/amp-key-proxy:sha-{SHA}",
        "docker push ghcr.io/pmkdev/amp-key-proxy:main",
        f"docker buildx imagetools inspect ghcr.io/pmkdev/amp-key-proxy:sha-{SHA}"
        " --format {{.Manifest.Digest}}",
    ]
    assert outputs == {"repository": "ghcr.io/pmkdev/amp-key-proxy", "digest": DIGEST}


def test_an_image_other_than_the_scanned_one_is_never_pushed(tmp_path: Path) -> None:
    code, stdout, calls = _push(tmp_path, "sha256:" + "22" * 32)

    assert code == 1
    assert "not the image build scanned" in stdout
    assert not [call for call in calls if call.startswith("docker push")]


def test_signing_uses_the_digest_reference() -> None:
    step = _step("publish", "Sign with cosign (keyless)")

    assert step["env"]["REF"] == (
        "${{ steps.push.outputs.repository }}@${{ steps.push.outputs.digest }}"
    )
    assert 'cosign sign --yes "$REF"' in step["run"]
    for name in ("Attest provenance", "Attest SBOM"):
        attest = _step("publish", name)["with"]
        assert attest["subject-digest"] == "${{ steps.push.outputs.digest }}"
        assert attest["push-to-registry"] is True
    assert "sbom-path" in _step("publish", "Attest SBOM")["with"]
    assert "sbom-path" not in _step("publish", "Attest provenance")["with"]
    assert _step("build", "SBOM")["with"]["format"] == "spdx-json"


def _verify(tmp_path: Path, refs: dict[str, str], cosign: str = "") -> tuple[int, str, list[str]]:
    (tmp_path / "bin").mkdir()
    digests = tmp_path / "runner" / "digests"
    digests.mkdir(parents=True)
    for name, ref in refs.items():
        (digests / name).write_text(ref + "\n")
    _stub(tmp_path / "bin", "cosign", cosign)
    _stub(tmp_path / "bin", "gh", "")
    step = _step("verify", "Verify every signature and attestation against this workflow on main")
    variables = {key: value for key, value in step["env"].items() if key != "GH_TOKEN"}
    return _bash(step["run"], tmp_path, variables)


def _all_published() -> dict[str, str]:
    return {image["name"]: f"ghcr.io/pmkdev/amp-{image['name']}@{DIGEST}" for image in _built()}


def test_every_published_image_is_verified_against_the_exact_identity(tmp_path: Path) -> None:
    refs = _all_published()

    code, _, calls = _verify(tmp_path, refs)

    assert code == 0
    for ref in refs.values():
        assert (
            f"cosign verify {ref} --certificate-identity {IDENTITY}"
            f" --certificate-oidc-issuer {ISSUER}"
        ) in calls
        for predicate in ("https://slsa.dev/provenance/v1", "https://spdx.dev/Document/v2.3"):
            assert (
                f"gh attestation verify oci://{ref} --repo {REPOSITORY} --signer-workflow"
                f" {REPOSITORY}/.github/workflows/images.yml --source-ref refs/heads/main"
                f" --predicate-type {predicate}"
            ) in calls
    recorded = json.loads((tmp_path / "runner/image-digests/image-digests.json").read_text())
    assert recorded == {
        "commit": SHA,
        "images": {f"amp-{name}": ref for name, ref in refs.items()},
    }


def test_a_missing_image_fails_the_verification(tmp_path: Path) -> None:
    refs = _all_published()
    del refs["pii-service"]

    code, stdout, _ = _verify(tmp_path, refs)

    assert code == 1
    assert "amp-pii-service was not published" in stdout


def test_a_tag_instead_of_a_digest_fails_the_verification(tmp_path: Path) -> None:
    refs = _all_published()
    refs["cli"] = "ghcr.io/pmkdev/amp-cli:main"

    code, stdout, _ = _verify(tmp_path, refs)

    assert code == 1
    assert "not a digest reference" in stdout


def test_a_refused_signature_fails_the_verification(tmp_path: Path) -> None:
    code, _, calls = _verify(tmp_path, _all_published(), cosign="exit 1")

    assert code == 1
    assert len([call for call in calls if call.startswith("cosign verify")]) == 1
    assert not (tmp_path / "runner/image-digests/image-digests.json").exists()
