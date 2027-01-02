"""The microbox image whose signature is verified is the one whose binary is copied (#169).

The run image's Dockerfile names it three times, and Renovate updates only the ``COPY`` lines."""

import re
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile.microvm-runner"
#: Lite mode's image, with the toolchains of the same release.
LITE_DOCKERFILE = Path(__file__).resolve().parents[3] / "workers/sandbox/container/Dockerfile"
RELEASE = "https://github.com/pmkDev/agent-microbox/.github/workflows/release.yml@refs/tags/"
IMAGE = "ghcr.io/pmkdev/microbox-cli"
#: What the CLI image holds: the binary, and the licences of the crates in it, which go with it.
BINARY = "/usr/local/bin/microbox"
LICENCES = "/usr/share/doc/microbox/THIRD-PARTY-LICENSES.txt"

VERIFIED = re.compile(
    rf"RUN cosign verify --certificate-identity {re.escape(RELEASE)}(\S+) "
    r"--certificate-oidc-issuer https://token\.actions\.githubusercontent\.com "
    rf"{re.escape(IMAGE)}@(sha256:[0-9a-f]{{64}}) >/dev/null"
)
COPIED = re.compile(
    rf"COPY --from={re.escape(IMAGE)}:([^\s@]+)@(sha256:[0-9a-f]{{64}}) (\S+) (\S+)"
)


def pins(dockerfile: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Tag and digest of the image that is verified, then of the one that is copied from."""
    code = re.sub(r"^\s*#.*\n", "", dockerfile, flags=re.MULTILINE)
    instructions = [" ".join(line.split()) for line in code.replace("\\\n", " ").splitlines()]
    named = [line for line in instructions if "microbox-cli" in line]
    assert len(named) == 3, f"one instruction verifies the image, two copy from it: {named}"
    verified = VERIFIED.fullmatch(named[0])
    assert verified, f"not the verification this test knows: {named[0]}"
    copies = [COPIED.fullmatch(line) for line in named[1:]]
    assert all(copies), f"not copies from a tag and a digest: {named[1:]}"
    matches = [copy for copy in copies if copy]
    assert [(copy[3], copy[4]) for copy in matches] == [(BINARY, BINARY), (LICENCES, LICENCES)]
    images = {(copy[1], copy[2]) for copy in matches}
    assert len(images) == 1, f"both copies come from one image: {named[1:]}"
    return (verified[1], verified[2]), images.pop()


def test_the_copied_microbox_image_is_the_verified_one() -> None:
    verified, copied = pins(DOCKERFILE.read_text())

    assert verified == copied, (
        "raise the tag in --certificate-identity and the digest of `cosign verify` in "
        f"{DOCKERFILE.name} together with the COPY lines"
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
