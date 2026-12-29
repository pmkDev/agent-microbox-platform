"""The README is the stranger's guide (spec user stories 73, 77, 78; ticket #24): every
command in its ``sh`` blocks must exist as written, every relative link must resolve, and
the parts the spec asks for must be there."""

import re
import shlex
import subprocess
from pathlib import Path

import pytest
from amp_cli import evidence
from amp_cli.main import _parser as amp_parser  # pyright: ignore[reportPrivateUsage]

ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "README.md"

#: Commands the README may use that come from elsewhere, each with what it is.
EXTERNAL = {
    "git": "git",
    "cd": "the shell",
    "export": "the shell",
    "curl": "curl",
    "k3s": "k3s, installed by ./setup",
    "cosign": "cosign, to verify a published image's signature",
    "gh": "the GitHub CLI, to verify a published image's attestations",
}


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _sh_commands() -> list[str]:
    commands: list[str] = []
    for block in re.findall(r"^```sh\n(.*?)^```", _readme(), re.MULTILINE | re.DOTALL):
        for line in block.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                commands.append(line)
    return commands


def _words(command: str) -> list[str]:
    """The command's words, without a trailing comment, a background `&` or environment."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars="|&")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    words = list(lexer)
    if "|" in words:
        words = words[: words.index("|")]
    while words and words[-1] == "&":
        words.pop()
    while words and re.fullmatch(r"[A-Z_]+=.*", words[0]):
        words.pop(0)
    return words


def _setup_options(script: str) -> set[str]:
    usage = subprocess.run(  # noqa: S603
        [str(ROOT / script), "--help"], capture_output=True, text=True, check=True
    ).stdout
    return set(re.findall(r"--[a-z-]+", usage)) | {"--help"}


def test_the_readme_has_what_the_spec_asks_for_at_the_top() -> None:
    text = _readme()
    first_paragraph = text.split("\n\n")[1]
    assert first_paragraph.startswith("AMP is a self-hosted AI platform")
    assert first_paragraph.count(". ") == 0  # one sentence
    assert "VIDEO SLOT" in text
    assert "```mermaid" in text
    assert text.index("```mermaid") < text.index("## Set it up")


@pytest.mark.parametrize(
    "heading",
    ["## Architecture", "## Set it up", "### Windows 11 with WSL2", "## Try it", "## Evals",
     "## Live demo", "## Evidence", "## Limits"],
)  # fmt: skip
def test_the_readme_has_the_guides_sections(heading: str) -> None:
    assert f"\n{heading}\n" in _readme()


def test_the_limits_are_stated_openly() -> None:
    limits = _readme().split("## Limits", 1)[1].split("\n## ", 1)[0]
    for needed in [
        "isolate less than microVMs",
        "PII detection is never complete",
        "No behavioral drift alerts while your machine is off",
        "weaker than Claude",
        "ADR-0010",
        "ADR-0012",
        "agent-microbox/issues/34",
        "agent-microbox/issues/35",
        "docs/limits.md",
    ]:
        assert needed in limits, needed


def test_every_sh_command_exists_as_written() -> None:
    setup_options = _setup_options("setup")
    teardown_options = _setup_options("teardown")
    blocks = {block.slug for block in evidence.BLOCKS} | {str(b.number) for b in evidence.BLOCKS}
    commands = _sh_commands()
    assert commands
    for command in commands:
        words = _words(command)
        assert words, command
        program = words[0]
        if program in ("./setup", "./teardown"):
            allowed = setup_options if program == "./setup" else teardown_options
            for word in words[1:]:
                if word.startswith("--"):
                    assert word in allowed, f"{command}: {program} has no {word}"
        elif words[:3] == ["uv", "run", "--locked"]:
            tool = words[3]
            if tool == "amp":
                arguments = words[4:]
                if arguments[0] == "evidence":
                    if arguments[1] == "render":
                        for name in arguments[2:]:
                            assert name.startswith("--") or name in blocks, command
                    continue
                if arguments[0] == "eval":
                    assert arguments[1] in ("pii", "rag"), command
                    continue
                amp_parser().parse_args(arguments)  # exits on an unknown command or option
            else:
                assert tool == "amp-pii-models", command
        elif words[:2] == ["uv", "sync"]:
            assert words == ["uv", "sync", "--locked", "--all-packages"], command
        else:
            assert program in EXTERNAL, f"{command}: {program} is not a command the README may use"


def test_every_service_the_readme_forwards_to_exists() -> None:
    """Each service is one ./setup or a T2 check port-forwards to, as named there."""
    sources = [
        ROOT / "setup",
        ROOT / "docs" / "setup.md",
        *sorted((ROOT / ".github/t2").glob("*.sh")),
    ]
    known = "\n".join(source.read_text(encoding="utf-8") for source in sources)
    for service in re.findall(r"svc/([a-z0-9-]+)", _readme()):
        assert f"svc/{service}" in known, service


def test_every_relative_link_resolves() -> None:
    for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", _readme()):
        if re.match(r"[a-z]+://", target):
            continue
        assert (ROOT / target).exists(), target


def _anchors(page: Path) -> set[str]:
    """The anchors GitHub gives the page's headings."""
    text = re.sub(r"^```.*?^```", "", page.read_text(encoding="utf-8"), flags=re.M | re.S)
    headings = re.findall(r"^#+ (.+)$", text, re.MULTILINE)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-") for heading in headings}


def test_every_proof_the_page_for_regulated_companies_links_to_exists() -> None:
    """Its claims are only as good as their proofs, down to the section. Links to the other
    two repositories are not checked."""
    page = ROOT / "docs" / "regulated-companies.md"
    links = re.findall(r"\]\(([^)#\s]+)(?:#([^)]*))?\)", page.read_text(encoding="utf-8"))
    local = [(target, anchor) for target, anchor in links if "://" not in target]
    assert local
    for target, anchor in local:
        linked = page.parent / target
        assert linked.is_file(), target  # a folder stays when the proof in it goes
        assert not anchor or anchor in _anchors(linked), f"{target}#{anchor}"


def test_every_scenario_the_readme_runs_is_in_the_catalog() -> None:
    for command in _sh_commands():
        words = _words(command)
        # An option in the scenario's place: a run of its own, without a scenario.
        if words[:5] == ["uv", "run", "--locked", "amp", "run"] and not words[5].startswith("-"):
            assert words[5] in ("forbidden-host", "key-hunt", "coding-task", "pii-round-trip")
