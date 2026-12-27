"""``amp evidence``: every building block's evidence as code (spec, Evidence; ticket #24).

::

    amp evidence list
    amp evidence render BLOCK... [--dry-run] [--playwright local|container]
        [--setup-log FILE] [--live-demo-url https://...] [--kubectl CMD]
    amp evidence index [--check]

:data:`BLOCKS` is the catalog: the spec's ten building blocks, each with the files that
prove it, what makes each file, what that needs, and what only the maintainer can record.
``render`` runs a block's renderers (:data:`RENDERERS`): VHS tapes in VHS's pinned
container image, Playwright scripts (``docs/evidence/playwright/``) with the local
Playwright or in its pinned container image, and the evals. A renderer whose input is
missing (a running platform, a setup log, the deployed demo's URL) says what it needs and
renders nothing: evidence is never made up. ``index`` writes ``docs/evidence/README.md``
from the catalog; ``--check`` fails when the committed one differs.

Exit codes: 0 rendered (or nothing left to do), 1 a render step failed, 2 a block cannot
be rendered here (unknown, maintainer only, or an input is missing).
"""

import argparse
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, TextIO, cast

#: VHS, as the CI evidence workflow pins it (a T1 test keeps the two equal).
VHS_IMAGE = (
    "ghcr.io/charmbracelet/vhs:v0.12.1"
    "@sha256:ea49a6a1c529be83153e88321892b5585964418f0b9055e8c1e0d732194234a3"
)
#: Playwright's image (browsers and their system libraries), the same version as the
#: package in docs/evidence/playwright/package-lock.json. Pushed 2026-09-04.
PLAYWRIGHT_IMAGE = (
    "mcr.microsoft.com/playwright:v1.66.1-noble"
    "@sha256:6e51ecafc37cbc4a35e851b5610767561f89e7f0de7d2e91032b74a24f854199"
)

Need = Literal[
    "nothing", "docker", "playwright", "eval", "platform", "monitoring", "workflow", "owner"
]

_EXIT_FAILED = 1
_EXIT_CANNOT = 2


@dataclass(frozen=True)
class Item:
    """One piece of evidence: a file in the repository or an artefact."""

    path: str
    what: str
    made_by: str
    needs: Need
    committed: bool = False
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class Block:
    """A building block of the spec with its evidence."""

    number: int
    slug: str
    name: str
    tickets: tuple[int, ...]
    spec_evidence: str
    items: tuple[Item, ...]
    renderers: tuple[str, ...] = ()
    owner: tuple[str, ...] = ()


_E = "docs/evidence"
_PW = f"{_E}/playwright"
_SETUP_JSON = "./setup (its smoke test)"
#: The one run whose evidence may come from the maintainer's machine (ADR-0006). The ADR wants
#: this said wherever the result is shown.
_PROOF_RUN = (
    "AMP's run of #128 on the maintainer's machine, not in CI, on 2026-12-26 "
    "(AMP `3119a86`, `claude-sonnet-5-5`)"
)

BLOCKS: tuple[Block, ...] = (
    Block(
        1,
        "setup",
        "Wizard and setup skeleton",
        (15,),
        "VHS tape of `./setup`",
        (
            Item(
                f"{_E}/setup/setup.gif",
                "`./setup --non-interactive --mode lite` as it ran in T2: its log, replayed",
                "VHS `setup.tape` from the T2 job's setup log",
                "docker",
                sources=(f"{_E}/setup/setup.tape",),
            ),
            Item(
                f"{_E}/setup/smoke-pii-round-trip.json",
                "the smoke test's scenario (c): PII service and key proxy, checked",
                _SETUP_JSON,
                "platform",
                committed=True,
            ),
            Item(
                f"{_E}/setup/smoke-<scenario>.json, smoke-scenarios.json, alert-test.json",
                "the scenario runs and the alert test of the last `./setup`",
                _SETUP_JSON,
                "platform",
            ),
        ),
        renderers=("setup-tape",),
    ),
    Block(
        2,
        "monitoring",
        "Monitoring",
        (16,),
        "Grafana screenshot, phone screenshot",
        (
            Item(
                f"{_E}/monitoring/grafana-dashboard.png",
                "Grafana's dashboard AMP platform after the T2 job's runs and drift",
                "Playwright `monitoring.cjs`",
                "monitoring",
                sources=(f"{_PW}/monitoring.cjs",),
            ),
            Item(
                f"{_E}/monitoring/slack-alert-phone.png",
                "an AMP alert in Slack on a phone",
                "the maintainer, by hand",
                "owner",
            ),
        ),
        renderers=("monitoring",),
        owner=(
            "A phone screenshot of an AMP alert in Slack (e.g. after "
            "`AMP_SLACK_WEBHOOK_URL=<url> ./setup --rerun-smoke`), saved as "
            "docs/evidence/monitoring/slack-alert-phone.png.",
        ),
    ),
    Block(
        3,
        "rag-agent",
        "RAG agent with the mock model",
        (11, 12),
        "Trace screenshot",
        (
            Item(
                f"{_E}/rag-agent/langfuse-trace.png",
                "Langfuse's trace of one question to the RAG agent",
                "Playwright `monitoring.cjs`",
                "monitoring",
                sources=(f"{_PW}/monitoring.cjs",),
            ),
        ),
        renderers=("monitoring",),
    ),
    Block(
        4,
        "evals",
        "Evals with the CI gate",
        (11, 12, 20),
        "Eval comparison, badge",
        (
            Item(
                f"{_E}/evals/pii-eval.txt",
                "`amp eval pii`: recall and precision per entity type and language, "
                "against the baseline",
                "`amp eval pii`",
                "eval",
                committed=True,
            ),
            Item(
                f"{_E}/evals/rag-eval.txt",
                "`amp eval rag`: retrieval, citations and refusals on the mock model, "
                "against the baseline",
                "`amp eval rag`",
                "eval",
                committed=True,
            ),
            Item(
                f"{_E}/evals/evals.gif",
                "both evals' comparison with their baselines",
                "VHS `evals.tape`",
                "docker",
                sources=(f"{_E}/evals/evals.tape",),
            ),
            Item(
                "artefact `eval-report` of the workflow evals",
                "the real-model eval on Claude: report, scores, cost",
                "the workflow evals (T3), once the maintainer has set up its federation",
                "workflow",
            ),
        ),
        renderers=("evals",),
        owner=(
            "Run the workflow evals once by dispatch on main (docs/evals.md, the maintainer's "
            "one-time setup) and commit its baseline-candidate.json as the real-model baseline.",
        ),
    ),
    Block(
        5,
        "pii",
        "PII service and key proxy",
        (6, 7, 8, 9, 10),
        "Clip: clear text in, pseudonyms in Langfuse, clear text out",
        (
            Item(
                f"{_E}/rag-agent/pii-question.json",
                "a question with invented personal data: the answer in clear, "
                "the trace checked to hold pseudonyms only",
                "Playwright `monitoring.cjs` (Langfuse's API)",
                "monitoring",
                sources=(f"{_PW}/monitoring.cjs",),
            ),
            Item(
                f"{_E}/rag-agent/langfuse-trace.webm",
                "the clip: that question's trace in Langfuse, with pseudonyms",
                "Playwright `monitoring.cjs`",
                "monitoring",
                sources=(f"{_PW}/monitoring.cjs",),
            ),
            Item(
                f"{_E}/setup/smoke-pii-round-trip.json",
                "what the model received (pseudonyms) and that both answers "
                "hold the clear text again",
                _SETUP_JSON,
                "platform",
                committed=True,
            ),
        ),
        renderers=("monitoring",),
    ),
    Block(
        6,
        "microvm-backend",
        "Sandbox interface and service (microVM backend)",
        (13, 18),
        "VHS tape: malicious agent, denial event, dummy key",
        (
            Item(
                f"{_E}/microvm-backend/scenarios.gif",
                "scenarios (a), (b), (d) in microVMs: the forbidden hosts denied, "
                "only the dummy key found, the patch",
                "VHS `scenarios.tape` from the recorded runs",
                "docker",
                sources=(f"{_E}/microvm-backend/scenarios.tape",),
            ),
            Item(
                f"{_E}/microvm-backend/scenario-forbidden-host.json",
                "scenario (a), recorded by t2-microvm-backend",
                "./setup --mode full in t2-microvm-backend",
                "workflow",
                committed=True,
            ),
            Item(
                f"{_E}/microvm-backend/scenario-key-hunt.json",
                "scenario (b), recorded by t2-microvm-backend",
                "./setup --mode full in t2-microvm-backend",
                "workflow",
                committed=True,
            ),
            Item(
                f"{_E}/microvm-backend/scenario-coding-task.json",
                "scenario (d), recorded by t2-microvm-backend",
                "./setup --mode full in t2-microvm-backend",
                "workflow",
                committed=True,
            ),
            Item(
                f"{_E}/microvm-backend/t2-kvm-runner.json",
                "the SandboxBackend contract suite against microVMs on a KVM runner",
                "t2-microvm-backend",
                "workflow",
                committed=True,
            ),
        ),
        renderers=("scenarios-microvm",),
    ),
    Block(
        7,
        "drift",
        "Exporter and behavioral drift",
        (14, 19),
        "Clip of the alert",
        (
            Item(
                f"{_E}/drift/alertmanager-drift-alert.png",
                "Alertmanager with AmpDriftFirstSeenHosts firing after the provoked drift",
                "Playwright `monitoring.cjs`",
                "monitoring",
                sources=(f"{_PW}/monitoring.cjs",),
            ),
            Item(
                f"{_E}/drift/drift-alert.json",
                "the alert's labels and annotations, from Alertmanager's API",
                "Playwright `monitoring.cjs`",
                "monitoring",
                sources=(f"{_PW}/monitoring.cjs",),
            ),
        ),
        renderers=("monitoring",),
        owner=(
            "The drift alert in Slack on the phone is the phone screenshot of block 2, if the "
            "maintainer takes it of a drift alert.",
        ),
    ),
    Block(
        8,
        "quality-drift",
        "Quality drift",
        (20,),
        "Screenshot of the eval history",
        (
            Item(
                f"{_E}/quality-drift/eval-history.png",
                "the real-model eval's runs over time (Langfuse dataset amp-rag-real) "
                "or its drift issue",
                "the maintainer, after real-model eval runs",
                "owner",
            ),
        ),
        owner=(
            "After a few runs of the workflow evals (a drill included: dispatch with drill: true), "
            "a screenshot of the dataset runs of amp-rag-real in Langfuse Cloud, or of the "
            "[drill] Quality drift issue, saved as docs/evidence/quality-drift/eval-history.png. "
            "It needs the maintainer's Langfuse and federation setup; nothing renders it "
            "without them.",
        ),
    ),
    Block(
        9,
        "live-demo",
        "Lite mode and live demo",
        (21, 22),
        "Link and screenshot",
        (
            Item(
                f"{_E}/live-demo/page.png",
                "the demo's page, seeded: its own app code with the node tests' fakes behind it",
                "Playwright `live-demo.cjs`",
                "playwright",
                committed=True,
                sources=(f"{_PW}/live-demo.cjs", "workers/sandbox/test/demo-server.ts"),
            ),
            *(
                Item(
                    f"{_E}/live-demo/{scenario}.png",
                    f"scenario {label}'s result on that page, seeded",
                    "Playwright `live-demo.cjs`",
                    "playwright",
                    committed=True,
                    sources=(f"{_PW}/live-demo.cjs",),
                )
                for scenario, label in (
                    ("forbidden-host", "(a)"),
                    ("key-hunt", "(b)"),
                    ("pii-round-trip", "(c)"),
                    ("coding-task", "(d)"),
                )
            ),
            Item(
                f"{_E}/live-demo/pii-round-trip.webm",
                "a clip of scenario (c) on that page, seeded (artefact of the workflow evidence)",
                "Playwright `live-demo.cjs`",
                "playwright",
                sources=(f"{_PW}/live-demo.cjs",),
            ),
            Item(
                f"{_E}/live-demo/deployed-page.png",
                "the deployed demo's page as a visitor first sees it",
                "Playwright `live-demo.cjs --url`",
                "owner",
                sources=(f"{_PW}/live-demo.cjs",),
            ),
            Item(
                f"{_E}/container-backend/scenarios.gif",
                "scenarios (a), (b), (d) in containers under wrangler dev",
                "VHS `scenarios.tape` from the recorded runs",
                "docker",
                sources=(f"{_E}/container-backend/scenarios.tape",),
            ),
            Item(
                f"{_E}/container-backend/t2-wrangler-dev.json",
                "the contract suite and the egress test under wrangler dev",
                "t2-container-backend",
                "workflow",
                committed=True,
            ),
        ),
        renderers=("live-demo-seeded", "live-demo-deployed", "scenarios-container"),
        owner=(
            "Deploy the live demo (docs/live-demo.md), put its URL and one public Langfuse trace "
            "in the README, and render the deployed page: "
            "`uv run --locked amp evidence render live-demo --live-demo-url https://<demo>`.",
        ),
    ),
    Block(
        10,
        "showcase",
        "Showcase",
        (5, 23, 24, 64),
        "Demo video, architecture diagram",
        (
            Item(
                "README.md",
                "the architecture diagram (Mermaid, rendered by GitHub) and the stranger's guide",
                "README.md",
                "nothing",
                committed=True,
            ),
            Item(
                "docs/showcase/demo-video-script.md",
                "the demo video's shot list and voice-over",
                "docs/showcase/demo-video-script.md",
                "nothing",
                committed=True,
            ),
            Item(
                "README attachment",
                "the 60 to 90 second demo video",
                "the maintainer, with OBS, from the script",
                "owner",
            ),
            Item(
                f"{_E}/ci-evidence/mock-run.json",
                "the CI evidence workflow's mock path, end to end",
                "ci-evidence (evidence-mock)",
                "workflow",
                committed=True,
            ),
            Item(
                f"{_E}/ci-evidence/claude-run.json",
                "real Claude Code in a microVM: checks, calls, tokens and cost",
                "ci-evidence (evidence-claude)",
                "workflow",
                committed=True,
            ),
            Item(
                "artefact `ci-evidence` with coding-task.gif",
                "real Claude in full mode: the recording, event file and patch",
                "ci-evidence (evidence-claude)",
                "workflow",
                sources=(f"{_E}/ci-evidence/coding-task.tape",),
            ),
            Item(
                f"{_E}/own-repository/README.md",
                "AMP solves a ticket of its own repository: where the evidence was made, "
                "and what was left out of it",
                f"by hand, about {_PROOF_RUN}",
                "owner",
                committed=True,
            ),
            *(
                Item(f"{_E}/own-repository/{name}", what, _PROOF_RUN, "owner", committed=True)
                for name, what in (
                    ("patch.diff", "that run's patch, the first commit of PR #129"),
                    ("checks.jsonl", "the repository's seven checks on that patch, all passed"),
                    (
                        "log.jsonl.gz",
                        "that run's log with process starts, without Claude Code's system prompt",
                    ),
                    ("events.jsonl", "agent-microbox's events of that run, two denials included"),
                    ("summary.json", "how that run ended"),
                    ("factory-state.json", "the versions behind that run"),
                )
            ),
        ),
        owner=(
            "Record the demo video with OBS from docs/showcase/demo-video-script.md and attach "
            "it to the README (the video slot).",
            "Copy coding-task.gif from the artefact ci-evidence of a passing Claude run "
            "(docs/ci-evidence.md) into docs/evidence/ci-evidence/.",
        ),
    ),
)


# --- pages -------------------------------------------------------------------------------


def scenario_page(recorded: Mapping[str, Any]) -> str:
    """A terminal page of one recorded scenario run: command, checks, denials."""
    result = cast(Mapping[str, Any], recorded["result"])
    checks = cast(list[Mapping[str, Any]], result.get("checks", []))
    denials = cast(list[str], result.get("denials", []))
    lines = [
        f"recorded run: {recorded['command']}",
        "",
        f"  {recorded['evidence']}",
        f"  recorded {recorded['recorded_at']}"
        + (f", {recorded['workflow_run']}" if "workflow_run" in recorded else ""),
        "",
        f"scenario {result['scenario']}: {'passed' if result['passed'] else 'FAILED'}"
        f" (run status: {result.get('status', '?')})",
    ]
    lines += [f"  {'ok  ' if check['passed'] else 'FAIL'} {check['name']}" for check in checks]
    lines += ["", f"denial events: {len(denials)}"]
    lines += [f"  {denial}" for denial in denials]
    return "\n".join(lines) + "\n"


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def setup_log_page(log: str, *, home: str) -> str:
    """A setup log as the recording shows it: setup's own lines only (its steps and what
    each says, not the image builds' or installers' output), no colour codes, the home
    directory as ~."""
    kept: list[str] = []
    for line in _ANSI.sub("", log).splitlines():
        line = line.rstrip()
        if not line:
            if kept and kept[-1]:
                kept.append("")
            continue
        if line.startswith(_SETUP_OWN_LINES):
            kept.append(line)
    text = "\n".join(kept).strip("\n") + "\n"
    if home and home != "/":
        text = text.replace(home.rstrip("/"), "~")
    return text


#: What ./setup prints itself (deploy/lib.sh): step headers, its indented lines, the end.
_SETUP_OWN_LINES = (
    "==> ",
    "    ",
    "setup: ",
    "Use the platform:",
    "  k3s kubectl ",
    "Remove everything",
)


_REPLAY = """#!/usr/bin/env bash
# Prints a recorded log one step at a time (a line starting with "==> " starts a step),
# with a short pause before each, so that the recording can be followed. The pacing is
# not the run's. One pause per step, not per line: under load each sleep costs a fork.
first=1
while IFS= read -r line; do
  if [[ $line == "==> "* ]]; then
    [ "$first" = 1 ] || sleep 0.5
    first=0
  fi
  printf '%s\\n' "$line"
done < "$1"
"""


# --- rendering ---------------------------------------------------------------------------


class Runner(Protocol):
    def __call__(self, command: Sequence[str], env: Mapping[str, str] | None = None) -> int: ...


def _subprocess_runner(command: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    merged = None if env is None else {**os.environ, **env}
    return subprocess.run(list(command), env=merged, check=False).returncode  # noqa: S603


class CannotRenderError(Exception):
    """The renderer's input is missing here; nothing was rendered."""


@dataclass
class Context:
    root: Path
    run: Runner
    out: TextIO
    dry_run: bool
    playwright: Literal["local", "container"]
    view_root: Path
    setup_log: Path | None = None
    live_demo_url: str | None = None
    kubectl: str = "k3s kubectl"
    failed: list[str] = field(default_factory=lambda: list[str]())

    def say(self, line: str) -> None:
        print(line, file=self.out, flush=True)  # before the output of what it runs

    def command(self, command: Sequence[str], env: Mapping[str, str] | None = None) -> None:
        names = f"[env: {', '.join(sorted(env))}] " if env else ""
        self.say(f"  $ {names}{shlex.join(command)}")
        if self.dry_run:
            return
        code = self.run(command, env)
        if code != 0:
            self.failed.append(f"{shlex.join(command)} exited {code}")
            raise _StepFailedError

    def write(self, path: Path, text: str, *, executable: bool = False) -> None:
        shown = path.relative_to(self.root) if path.is_relative_to(self.root) else path
        self.say(f"  write {shown}")
        if self.dry_run:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if executable:
            path.chmod(0o755)

    def vhs(self, tape: str) -> None:
        self.command(
            [
                "docker", "run", "--rm", "--env", "VHS_NO_SANDBOX=true",
                "--volume", f"{self.root}:/vhs", "--workdir", "/vhs",
                VHS_IMAGE, tape,
            ]
        )  # fmt: skip

    def playwright_script(
        self, script: str, args: Sequence[str], env: Mapping[str, str] | None = None
    ) -> None:
        path = f"{_PW}/{script}"
        if self.playwright == "local":
            self.command(["node", path, *args], env)
            return
        inner = (
            f"npm ci --prefix {_PW} --ignore-scripts --no-audit --no-fund >/dev/null && "
            + shlex.join(["node", path, *args])
        )
        passed: list[str] = []
        for name in sorted(env or {}):
            passed += ["--env", name]  # the value comes from this process's environment
        self.command(
            [
                "docker", "run", "--rm", "--ipc=host", "--network", "host",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "--env", "HOME=/tmp", "--env", "npm_config_cache=/tmp/.npm", *passed,
                "--volume", f"{self.root}:/work", "--workdir", "/work",
                PLAYWRIGHT_IMAGE, "sh", "-c", inner,
            ],
            env,
        )  # fmt: skip


class _StepFailedError(Exception):
    pass


def _scenario_tape(directory: str) -> Callable[[Context], None]:
    def render(context: Context) -> None:
        view = context.view_root / directory / "view"
        for index, scenario in enumerate(("forbidden-host", "key-hunt", "coding-task"), start=1):
            source = context.root / _E / directory / f"scenario-{scenario}.json"
            recorded = cast(Mapping[str, Any], json.loads(source.read_text(encoding="utf-8")))
            context.write(view / f"{index}-{scenario}.txt", scenario_page(recorded))
        context.vhs(f"{_E}/{directory}/scenarios.tape")

    return render


def _setup_tape(context: Context) -> None:
    if context.setup_log is None:
        raise CannotRenderError(
            "the setup recording replays a log of ./setup: pass --setup-log FILE "
            "(./setup ... 2>&1 | tee FILE; t2-setup renders it from its own)"
        )
    log = context.setup_log.read_text(encoding="utf-8", errors="replace")
    view = context.view_root / "setup" / "view"
    context.write(view / "setup.log", setup_log_page(log, home=str(Path.home())))
    context.write(view / "replay", _REPLAY, executable=True)
    context.vhs(f"{_E}/setup/setup.tape")


def _evals(context: Context) -> None:
    for dataset in ("pii", "rag"):
        target = context.root / _E / "evals" / f"{dataset}-eval.txt"
        context.say(f"  $ amp eval {dataset} > {target.relative_to(context.root)}")
        if context.dry_run:
            continue
        try:  # imported here: it loads Presidio and spaCy
            from amp_eval.cli import main as eval_main
        except ImportError as error:
            raise CannotRenderError(
                "the evals need the amp-eval package (amp-cli[eval])"
            ) from error
        captured, errors = io.StringIO(), io.StringIO()
        code = eval_main([dataset], out=captured, err=errors)
        if code != 0:
            context.failed.append(f"amp eval {dataset} exited {code}: {errors.getvalue().strip()}")
            raise _StepFailedError
        context.write(target, f"$ uv run --locked amp eval {dataset}\n{captured.getvalue()}")
    context.vhs(f"{_E}/evals/evals.tape")


def _live_demo_seeded(context: Context) -> None:
    context.playwright_script("live-demo.cjs", ["--out", f"{_E}/live-demo"])


def _live_demo_deployed(context: Context) -> None:
    if context.live_demo_url is None:
        context.say(
            "  left out: the deployed demo's page "
            "(--live-demo-url https://<demo>, the maintainer's)"
        )
        return
    if not context.live_demo_url.startswith("https://"):
        raise CannotRenderError("--live-demo-url must be the deployed demo's https:// URL")
    context.playwright_script(
        "live-demo.cjs", ["--out", f"{_E}/live-demo", "--url", context.live_demo_url]
    )


#: The port-forwards the monitoring shots use: (namespace, service, local:remote).
FORWARDS = (
    ("amp-monitoring", "amp-grafana", "3001:80"),
    ("amp-monitoring", "amp-langfuse-web", "3000:3000"),
    ("amp-monitoring", "amp-prom-alertmanager", "9093:9093"),
    ("amp", "amp-rag-agent", "8081:8080"),
)
#: Logins the monitoring shots read from the cluster: variable -> (namespace, Secret, key).
LOGINS = {
    "AMP_GRAFANA_PASSWORD": ("amp-monitoring", "amp-grafana-admin", "admin-password"),
    "AMP_LANGFUSE_PASSWORD": ("amp-monitoring", "amp-langfuse", "admin-password"),
    "AMP_LANGFUSE_PUBLIC_KEY": ("amp", "amp-langfuse-keys", "public-key"),
    "AMP_LANGFUSE_SECRET_KEY": ("amp", "amp-langfuse-keys", "secret-key"),
}


@contextmanager
def _port_forwards(context: Context) -> Generator[None]:
    kubectl = shlex.split(context.kubectl)
    processes: list[subprocess.Popen[bytes]] = []
    for namespace, service, ports in FORWARDS:
        command = [*kubectl, "port-forward", "--namespace", namespace, f"svc/{service}", ports]
        context.say(f"  $ {shlex.join(command)} &")
        if not context.dry_run:
            processes.append(
                subprocess.Popen(  # noqa: S603
                    command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            )
    try:
        if processes:
            time.sleep(5)
        yield
    finally:
        for process in processes:
            process.terminate()
            process.wait(timeout=10)


def _monitoring(context: Context) -> None:
    kubectl = shlex.split(context.kubectl)
    logins: dict[str, str] = {}
    for variable, (namespace, secret, key) in LOGINS.items():
        command = [
            *kubectl, "get", "secret", "--namespace", namespace, secret,
            "--output", f'go-template={{{{index .data "{key}" | base64decode}}}}',
        ]  # fmt: skip
        context.say(f"  {variable} <- $ {shlex.join(command)}")
        if context.dry_run:
            logins[variable] = ""
            continue
        done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
        if done.returncode != 0 or not done.stdout:
            raise CannotRenderError(
                f"cannot read Secret {namespace}/{secret}: the monitoring shots need a running "
                "platform with monitoring (./setup) and its kubeconfig (KUBECONFIG)"
            )
        logins[variable] = done.stdout
    with _port_forwards(context):
        context.playwright_script(
            "monitoring.cjs",
            [
                "--out", _E,
                "--grafana", "http://127.0.0.1:3001",
                "--langfuse", "http://127.0.0.1:3000",
                "--alertmanager", "http://127.0.0.1:9093",
                "--rag", "http://127.0.0.1:8081",
            ],
            logins,
        )  # fmt: skip


RENDERERS: dict[str, Callable[[Context], None]] = {
    "setup-tape": _setup_tape,
    "monitoring": _monitoring,
    "evals": _evals,
    "scenarios-microvm": _scenario_tape("microvm-backend"),
    "scenarios-container": _scenario_tape("container-backend"),
    "live-demo-seeded": _live_demo_seeded,
    "live-demo-deployed": _live_demo_deployed,
}


# --- the index ---------------------------------------------------------------------------

_NEEDS = {
    "nothing": "nothing",
    "docker": "Docker (VHS's pinned image)",
    "playwright": "Playwright (local, or its pinned image)",
    "eval": "the evals' spaCy models",
    "platform": "a running platform (./setup)",
    "monitoring": "a running platform with monitoring",
    "workflow": "a CI workflow run",
    "owner": "the maintainer",
}


def _link(item: Item) -> str:
    """A link for a committed file of docs/evidence; a code span for anything else."""
    path = item.path
    if item.committed and path.startswith(f"{_E}/"):
        relative = path.removeprefix(f"{_E}/")
        return f"[`{relative}`]({relative})"
    if item.committed:
        return f"[`{path}`](../../{path})"
    return f"`{path.removeprefix(f'{_E}/')}`" if "/" in path or "." in path else path


def index_markdown() -> str:
    """docs/evidence/README.md, written from :data:`BLOCKS`."""
    lines = [
        "# Evidence",
        "",
        "<!-- Written by `uv run --locked amp evidence index` from amp_cli/evidence.py; "
        "a T1 test fails when it is stale. -->",
        "",
        "Every building block of the [spec](../spec/amp.md#building-blocks) with the files "
        "that prove it, what makes each, and what that needs. Scripts re-render the evidence; "
        "what only a credential or a person can produce says so, and nothing stands in for it.",
        "",
        "```sh",
        "uv run --locked amp evidence list                   # blocks, files, what each needs",
        "uv run --locked amp evidence render evals live-demo # re-render what this machine can",
        "uv run --locked amp evidence render 6 --dry-run     # what a render would run",
        "```",
        "",
        "| Renders in | What |",
        "|---|---|",
        "| [`evidence`](../../.github/workflows/evidence.yml) | evals, the scenario recordings "
        "of blocks 6 and 9, the live demo's page (seeded); on every change to them |",
        "| [`t2-setup`](../../.github/workflows/t2-setup.yml) | the setup recording and the "
        "monitoring, trace, PII and drift shots, against the platform it set up; on main and on "
        "pull requests that touch monitoring or evidence files other than text and images |",
        "| [`ci-evidence`](../../.github/workflows/ci-evidence.yml) | real Claude in full mode, "
        "weekly and on dispatch, once the maintainer approves the run |",
        "",
        "Each workflow uploads what it rendered as an artefact; a pull request copies it here "
        "when it changes. Committed: the files marked so below.",
        "",
    ]
    for block in BLOCKS:
        tickets = ", ".join(f"#{number}" for number in block.tickets)
        lines += [
            f"## {block.number}. {block.name}",
            "",
            f"Spec: {block.spec_evidence}. Tickets: {tickets}. "
            f"Render: `amp evidence render {block.slug}`"
            + ("" if block.renderers else " (nothing to render: maintainer only)")
            + ".",
            "",
            "| Evidence | What it shows | Made by | Needs | Committed |",
            "|---|---|---|---|---|",
        ]
        lines += [
            f"| {_link(item)} | {item.what} | {item.made_by} | {_NEEDS[item.needs]} | "
            f"{'yes' if item.committed else 'no'} |"
            for item in block.items
        ]
        if block.owner:
            lines += ["", "Maintainer:", ""]
            lines += [f"- {step}" for step in block.owner]
        lines.append("")
    return "\n".join(lines)


# --- the command -------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amp evidence", description="Every building block's evidence, and its rendering."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="the blocks, their evidence and what each needs")
    render = commands.add_parser("render", help="re-render blocks' evidence")
    render.add_argument("blocks", nargs="+", metavar="BLOCK", help="slug or number (see list)")
    render.add_argument("--dry-run", action="store_true", help="say what would run, run nothing")
    render.add_argument(
        "--playwright",
        choices=["local", "container"],
        default="local",
        help="the Playwright on this machine, or its pinned container image (CI)",
    )
    render.add_argument("--setup-log", type=Path, help="setup: a log of ./setup to replay")
    render.add_argument("--live-demo-url", help="live-demo: the deployed demo (https://)")
    render.add_argument(
        "--kubectl",
        default=os.environ.get("AMP_KUBECTL", "k3s kubectl"),
        help="monitoring: the kubectl command (with KUBECONFIG set)",
    )
    index = commands.add_parser("index", help="write docs/evidence/README.md from the catalog")
    index.add_argument("--check", action="store_true", help="fail if the committed one differs")
    return parser


def _block(name: str) -> Block | None:
    for block in BLOCKS:
        if name in (block.slug, str(block.number)):
            return block
    return None


def _list(out: TextIO, root: Path) -> int:
    for block in BLOCKS:
        print(
            f"{block.number:>2} {block.slug}: {block.name} (spec: {block.spec_evidence})", file=out
        )
        for item in block.items:
            state = "committed" if item.committed else "not committed"
            if item.committed and not (root / item.path).is_file():
                state = "MISSING"
            print(f"     {item.path}  [{_NEEDS[item.needs]}; {state}]", file=out)
        for step in block.owner:
            print(f"     maintainer: {step}", file=out)
    return 0


def _render(args: argparse.Namespace, context: Context, err: TextIO) -> int:
    blocks: list[Block] = []
    for name in cast(list[str], args.blocks):
        block = _block(name)
        if block is None:
            print(f"amp evidence: no block {name!r} (amp evidence list)", file=err)
            return _EXIT_CANNOT
        blocks.append(block)
    cannot = False
    done: set[str] = set()
    for block in blocks:
        context.say(f"block {block.number} ({block.slug})")
        if not block.renderers:
            print(
                f"amp evidence: block {block.slug} has nothing to render; "
                "the maintainer records it:",
                file=err,
            )
            for step in block.owner:
                print(f"  - {step}", file=err)
            cannot = True
            continue
        for name in block.renderers:
            if name in done:
                context.say(f"  {name}: rendered above")
                continue
            done.add(name)
            context.say(f"  {name}:")
            try:
                RENDERERS[name](context)
            except CannotRenderError as error:
                print(f"amp evidence: {block.slug}: {error}", file=err)
                cannot = True
            except _StepFailedError:
                print(f"amp evidence: {block.slug}: {context.failed[-1]}", file=err)
    if context.failed:
        return _EXIT_FAILED
    return _EXIT_CANNOT if cannot else 0


def main(
    argv: Sequence[str],
    *,
    root: Path | None = None,
    run: Runner = _subprocess_runner,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
    view_root: Path | None = None,
) -> int:
    args = _parser().parse_args(argv)
    base = root if root is not None else find_root(Path.cwd())
    if args.command == "list":
        return _list(out, base)
    if args.command == "index":
        target = base / _E / "README.md"
        wanted = index_markdown()
        if args.check:
            current = target.read_text(encoding="utf-8") if target.is_file() else ""
            if current != wanted:
                print(f"{target} is stale: run uv run --locked amp evidence index", file=err)
                return _EXIT_FAILED
            return 0
        target.write_text(wanted, encoding="utf-8")
        print(f"wrote {target}", file=out)
        return 0
    context = Context(
        root=base,
        run=run,
        out=out,
        dry_run=cast(bool, args.dry_run),
        playwright=cast(Literal["local", "container"], args.playwright),
        view_root=view_root if view_root is not None else base / _E,
        setup_log=cast(Path | None, args.setup_log),
        live_demo_url=cast(str | None, args.live_demo_url),
        kubectl=cast(str, args.kubectl),
    )
    return _render(args, context, err)


def find_root(start: Path) -> Path:
    """The checkout: the nearest directory up from ``start`` with docs/evidence and ./setup."""
    for directory in (start, *start.parents):
        if (directory / _E).is_dir() and (directory / "setup").is_file():
            return directory
    raise SystemExit("amp evidence: run it inside AMP's checkout (no docs/evidence above here)")
