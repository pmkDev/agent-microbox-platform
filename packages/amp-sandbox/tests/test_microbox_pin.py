"""The microbox image whose signature is verified is the one whose binary is copied (#169).

The run image's Dockerfile names it twice, and Renovate updates only the ``COPY`` line."""

import re
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile.microvm-runner"
#: Lite mode's image, with the toolchains of the same release.
LITE_DOCKERFILE = Path(__file__).resolve().parents[3] / "workers/sandbox/container/Dockerfile"
RELEASE = "https://github.com/pmkDev/agent-microbox/.github/workflows/release.yml@refs/tags/"
IMAGE = "ghcr.io/pmkdev/microbox-cli"

VERIFIED = re.compile(
    rf"RUN cosign verify --certificate-identity {re.escape(RELEASE)}(\S+) "
    r"--certificate-oidc-issuer https://token\.actions\.githubusercontent\.com "
    rf"{re.escape(IMAGE)}@(sha256:[0-9a-f]{{64}}) >/dev/null"
)
COPIED = re.compile(rf"COPY --from={re.escape(IMAGE)}:([^\s@]+)@(sha256:[0-9a-f]{{64}}) .+")


def pins(dockerfile: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Tag and digest of the image that is verified, then of the one that is copied."""
    code = re.sub(r"^\s*#.*\n", "", dockerfile, flags=re.MULTILINE)
    instructions = [" ".join(line.split()) for line in code.replace("\\\n", " ").splitlines()]
    named = [line for line in instructions if "microbox-cli" in line]
    assert len(named) == 2, f"one instruction verifies the image, one copies from it: {named}"
    verified, copied = VERIFIED.fullmatch(named[0]), COPIED.fullmatch(named[1])
    assert verified, f"not the verification this test knows: {named[0]}"
    assert copied, f"not a copy from a tag and a digest: {named[1]}"
    return (verified[1], verified[2]), (copied[1], copied[2])


def test_the_copied_microbox_image_is_the_verified_one() -> None:
    verified, copied = pins(DOCKERFILE.read_text())

    assert verified == copied, (
        "raise the tag in --certificate-identity and the digest of `cosign verify` in "
        f"{DOCKERFILE.name} together with the COPY line"
    )


def test_both_modes_have_the_toolchains_of_the_same_release() -> None:
    verified, _ = pins(DOCKERFILE.read_text())
    release = re.findall(r"^# MICROBOX_RELEASE=(\S+)$", LITE_DOCKERFILE.read_text(), re.MULTILINE)

    assert release == [verified[0]], (
        "full mode has another agent-microbox: compare images/toolchain-digests.json of that"
        f" release with the digests and versions in {LITE_DOCKERFILE}, and then raise"
        " MICROBOX_RELEASE there"
    )


@pytest.mark.parametrize(
    ("tag", "digest"),
    [
        pytest.param("v9.9.9", "sha256:" + "0" * 64, id="a new release"),
        pytest.param("v9.9.9", None, id="the tag alone"),
        pytest.param(None, "sha256:" + "0" * 64, id="the digest alone"),
    ],
)
def test_an_update_of_the_copy_line_alone_is_noticed(tag: str | None, digest: str | None) -> None:
    dockerfile = DOCKERFILE.read_text()
    _, (old_tag, old_digest) = pins(dockerfile)
    new = (tag or old_tag, digest or old_digest)
    updated = dockerfile.replace(
        f"COPY --from={IMAGE}:{old_tag}@{old_digest}", f"COPY --from={IMAGE}:{new[0]}@{new[1]}"
    )

    verified, copied = pins(updated)

    assert copied == new
    assert verified != copied
