"""Renovate's rules name a pin as Renovate detects it, or they never match (#167)."""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest
from amp_cli import evidence

ROOT = Path(__file__).resolve().parents[3]


def detected_image(path: str, pattern: str) -> str:
    """The image name as it stands in the file, which is the name Renovate matches."""
    names = set(re.findall(pattern, (ROOT / path).read_text(), re.MULTILINE))
    assert len(names) == 1, f"{path}: {names}"
    return names.pop()


def matches(package: str, pattern: str) -> bool:
    """Exact name, glob or /regex/, as Renovate's matchPackageNames; its negation is not in use."""
    assert not pattern.startswith("!"), f"teach this test the negated pattern {pattern}"
    if pattern.startswith("/"):
        return re.search(pattern[1:-1], package) is not None
    return fnmatchcase(package, pattern)


def settings(package: str, update_type: str) -> dict[str, Any]:
    """What the rules by name and update type say; as in Renovate, the last match wins."""
    config = json.loads((ROOT / "renovate.json").read_text())
    result = {key: config[key] for key in ("automerge", "prConcurrentLimit")}
    for rule in config["packageRules"]:
        matchers = {key for key in rule if key.startswith("match")}
        if not matchers <= {"matchPackageNames", "matchUpdateTypes"}:
            continue
        if not any(matches(package, name) for name in rule.get("matchPackageNames", ["*"])):
            continue
        if update_type not in rule.get("matchUpdateTypes", [update_type]):
            continue
        result |= {key: rule[key] for key in result if key in rule}
    return result


@pytest.mark.parametrize("update_type", ["major", "minor", "patch", "digest"])
@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        pytest.param(
            "packages/amp-sandbox/Dockerfile.microvm-runner",
            r"^COPY --from=(\S*microbox\S*?):v",
            id="microbox (ADR-0001)",
        ),
        pytest.param(
            "deploy/charts/amp-kvm-device-plugin/values.yaml",
            r"^(?:  repository: |.*depName=)(\S+)$",
            id="KVM device plugin (ADR-0011)",
        ),
    ],
)
def test_a_reviewed_pin_never_automerges(path: str, pattern: str, update_type: str) -> None:
    image = detected_image(path, pattern)

    assert settings(image, update_type) == {"automerge": False, "prConcurrentLimit": 2}


def test_only_a_new_version_of_the_playwright_image_may_come_without_a_release_date() -> None:
    """Its registry gives none, and the npm package of the same version keeps the release age."""
    config = json.loads((ROOT / "renovate.json").read_text())
    key = "minimumReleaseAgeBehaviour"
    exceptions = [
        (rule.get("matchPackageNames"), rule.get("matchUpdateTypes"))
        for rule in config["packageRules"]
        if rule.get(key) == "timestamp-optional"
    ]

    assert key not in config
    assert exceptions == [
        ([evidence.PLAYWRIGHT_IMAGE.partition(":")[0]], ["major", "minor", "patch"])
    ]
