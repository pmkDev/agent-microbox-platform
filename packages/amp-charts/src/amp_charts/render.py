"""Render AMP's own releases of ``deploy/helmfile.yaml`` with the pinned helm, as ``./setup``
would apply them, without a cluster and without helmfile.

The helmfile's default environment gives the state values; a test overrides some of them
as ``./setup`` does (``--state-values-set``, ``--state-values-file``). Each release with a
local chart (``./charts/...``) whose ``condition`` holds is rendered with ``helm template``
and its values files: plain YAML as they are, ``*.gotmpl`` first rendered as helmfile
would, with the state values as ``.Values`` (through helm itself, in a throwaway chart:
the templates use only functions helm has too). Third-party releases (Redis, Postgres,
the Prometheus stack, Langfuse) are left out; they come from registries.

helm is the version pinned in ``deploy/pins.env``: ``AMP_HELM`` names a binary, else the
one ``./setup`` installed in its state directory if it reports the pinned version, else
it is downloaded once from get.helm.sh into ``~/.cache/amp-charts`` and refused unless
its SHA-256 matches the pin.
"""

import copy
import hashlib
import importlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

#: PyYAML has no type stubs; it is used through this one handle.
yaml: Any = importlib.import_module("yaml")

REPOSITORY = Path(__file__).resolve().parents[4]
DEPLOY = REPOSITORY / "deploy"
HELMFILE = DEPLOY / "helmfile.yaml"
PINS = DEPLOY / "pins.env"
CACHE = Path.home() / ".cache" / "amp-charts"
_PIN = re.compile(r'^(HELM_VERSION|HELM_SHA256)="([^"]+)"$')

Manifest = dict[str, Any]


class RenderError(RuntimeError):
    """helm could not be found or installed, or a chart did not render."""


@dataclass(frozen=True)
class Release:
    name: str
    namespace: str
    chart: Path
    values: tuple[Path, ...]
    condition: str | None


def _pins() -> tuple[str, str]:
    found: dict[str, str] = {}
    for line in PINS.read_text().splitlines():
        match = _PIN.match(line.strip())
        if match is not None:
            found[match.group(1)] = match.group(2)
    return found["HELM_VERSION"], found["HELM_SHA256"]


def _reports(helm: Path, version: str) -> bool:
    try:
        shown = subprocess.run(  # noqa: S603 - a helm binary, fixed arguments
            [str(helm), "version", "--template", "{{.Version}}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    return shown.returncode == 0 and shown.stdout.strip() == version


def helm_binary(environment: Mapping[str, str] = os.environ) -> Path:
    """The pinned helm: ``AMP_HELM``, setup's own, or downloaded and checked."""
    configured = environment.get("AMP_HELM")
    if configured:
        return Path(configured)
    version, sha256 = _pins()
    state = Path(
        environment.get("AMP_STATE_DIR")
        or Path(environment.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "amp"
    )
    installed = state / "tools" / "bin" / "helm"
    if installed.exists() and _reports(installed, version):
        return installed
    cached = CACHE / f"helm-{version}" / "helm"
    if cached.exists():
        return cached
    url = f"https://get.helm.sh/helm-{version}-linux-amd64.tar.gz"
    cached.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=CACHE) as scratch:
        archive = Path(scratch) / "helm.tgz"
        try:
            with urllib.request.urlopen(url, timeout=300) as response:
                archive.write_bytes(response.read())
        except OSError as error:
            raise RenderError(f"cannot download {url}: {error} (or set AMP_HELM)") from error
        if hashlib.sha256(archive.read_bytes()).hexdigest() != sha256:
            raise RenderError(f"{url} does not match HELM_SHA256 in deploy/pins.env")
        with tarfile.open(archive) as bundle:
            member = bundle.extractfile("linux-amd64/helm")
            if member is None:
                raise RenderError(f"{url} holds no linux-amd64/helm")
            binary = Path(scratch) / "helm"
            binary.write_bytes(member.read())
        binary.chmod(0o755)
        shutil.move(binary, cached)
    return cached


def _merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            merged[key] = _merge(cast(dict[str, Any], current), cast(Mapping[str, Any], value))
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _documents(text: str) -> list[Any]:
    return [document for document in yaml.safe_load_all(text) if document is not None]


def state_values(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The helmfile's default environment values, with ``overrides`` merged in."""
    environments = _documents(HELMFILE.read_text())[0]["environments"]
    values: dict[str, Any] = {}
    for item in environments["default"]["values"]:
        values = _merge(values, cast(dict[str, Any], item))
    return _merge(values, overrides or {})


def releases() -> list[Release]:
    """The helmfile's releases with a local chart, in file order."""
    spec = _documents(HELMFILE.read_text())[-1]
    found: list[Release] = []
    for release in spec["releases"]:
        chart = str(release["chart"])
        if not chart.startswith("./"):
            continue
        found.append(
            Release(
                name=release["name"],
                namespace=release["namespace"],
                chart=DEPLOY / chart,
                values=tuple(DEPLOY / v for v in release.get("values", [])),
                condition=release.get("condition"),
            )
        )
    return found


def _lookup(values: Mapping[str, Any], dotted: str) -> Any:
    current: Any = values
    for part in dotted.split("."):
        current = (
            cast(Mapping[str, Any], current).get(part) if isinstance(current, Mapping) else None
        )
    return current


class Renderer:
    """Renders releases with one helm binary and one set of state values."""

    def __init__(self, helm: Path, values: Mapping[str, Any]) -> None:
        self._helm = helm
        self._values = dict(values)

    def _helm_run(self, *arguments: str) -> str:
        done = subprocess.run(  # noqa: S603 - the pinned helm, arguments built here
            [str(self._helm), *arguments], capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            raise RenderError(f"helm {arguments[0]} failed: {done.stderr.strip()}")
        return done.stdout

    def _gotmpl(self, template: Path, scratch: Path) -> Path:
        chart = scratch / f"gotmpl-{template.stem}"
        (chart / "templates").mkdir(parents=True)
        (chart / "Chart.yaml").write_text("apiVersion: v2\nname: gotmpl\nversion: 0.0.0\n")
        (chart / "templates" / "values.yaml").write_text(template.read_text())
        state = scratch / f"state-{template.stem}.yaml"
        state.write_text(yaml.safe_dump(self._values))
        rendered = self._helm_run("template", "gotmpl", str(chart), "--values", str(state))
        body = "\n".join(
            line for line in rendered.splitlines() if not line.startswith(("---", "# Source:"))
        )
        output = scratch / f"{template.stem}.rendered.yaml"
        output.write_text(body + "\n")
        return output

    def render(self, release: Release) -> list[Manifest]:
        """The release's manifests; a missing ``metadata.namespace`` is the release's."""
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            arguments = ["template", release.name, str(release.chart)]
            arguments += ["--namespace", release.namespace]
            for values_file in release.values:
                if values_file.suffix == ".gotmpl":
                    values_file = self._gotmpl(values_file, scratch)
                arguments += ["--values", str(values_file)]
            manifests = cast(list[Manifest], _documents(self._helm_run(*arguments)))
        for manifest in manifests:
            metadata = manifest.setdefault("metadata", {})
            metadata.setdefault("namespace", release.namespace)
        return manifests

    def platform(self) -> list[Manifest]:
        """Every manifest of every local release whose condition holds."""
        manifests: list[Manifest] = []
        for release in releases():
            if release.condition is not None and not _lookup(self._values, release.condition):
                continue
            manifests += self.render(release)
        return manifests
