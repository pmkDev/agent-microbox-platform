"""The pinned spaCy models: which ones, and installing them into a directory.

The pins live in ``spacy-models.env`` next to this module (a plain-text pin Renovate
watches). ``amp-pii-models install DIR`` downloads each model's wheel from the GitHub
release of explosion/spacy-models, refuses it unless its SHA-256 matches the pin, and
unpacks the model data to ``DIR/<name>-<version>``, which spaCy loads by path. The image
build runs it once; the PII service itself never downloads anything.
"""

import argparse
import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

import httpx

RELEASES = "https://github.com/explosion/spacy-models/releases/download"
#: Where tests and local development keep the models (``AMP_SPACY_MODELS_DIR`` overrides).
DEFAULT_CACHE = Path.home() / ".cache" / "amp-pii-service" / "spacy-models"
_PIN = re.compile(r'^SPACY_MODEL_([A-Z]{2})(_SHA256)?="?([^"\s]+)"?$')
_DOWNLOAD_TIMEOUT = httpx.Timeout(600.0, connect=30.0)


class ModelError(RuntimeError):
    """A model could not be installed as pinned."""


@dataclass(frozen=True)
class ModelPin:
    """One pinned model: ``<name>-<version>``, for ``language``, with its wheel's SHA-256."""

    language: str
    name: str
    version: str
    sha256: str

    @property
    def tag(self) -> str:
        return f"{self.name}-{self.version}"

    def url(self, base_url: str = RELEASES) -> str:
        return f"{base_url}/{self.tag}/{self.tag}-py3-none-any.whl"


def pinned_models() -> list[ModelPin]:
    """The models pinned in ``spacy-models.env``, in file order."""
    text = resources.files("amp_pii_service").joinpath("spacy-models.env").read_text()
    tags: dict[str, str] = {}
    digests: dict[str, str] = {}
    for line in text.splitlines():
        match = _PIN.match(line.strip())
        if match is not None:
            language, is_digest, value = match.groups()
            (digests if is_digest else tags)[language.lower()] = value
    pins: list[ModelPin] = []
    for language, tag in tags.items():
        name, _, version = tag.rpartition("-")
        pins.append(ModelPin(language, name, version, digests[language]))
    return pins


def model_dir(models_dir: Path, pin: ModelPin) -> Path:
    """Where ``pin`` is installed under ``models_dir``: the path spaCy loads."""
    return models_dir / pin.tag


def _download(url: str, target: Path) -> str:
    digest = hashlib.sha256()
    with (
        httpx.stream("GET", url, follow_redirects=True, timeout=_DOWNLOAD_TIMEOUT) as response,
        target.open("wb") as sink,
    ):
        if response.status_code != 200:
            raise ModelError(f"{url}: HTTP {response.status_code}")
        for chunk in response.iter_bytes():
            digest.update(chunk)
            sink.write(chunk)
    return digest.hexdigest()


def install(
    models_dir: Path, pins: Sequence[ModelPin] | None = None, *, base_url: str = RELEASES
) -> list[Path]:
    """Install every pinned model that is not installed yet; return their directories."""
    models_dir.mkdir(parents=True, exist_ok=True)
    installed: list[Path] = []
    for pin in pinned_models() if pins is None else pins:
        target = model_dir(models_dir, pin)
        if not (target / "config.cfg").is_file():
            _install_one(models_dir, pin, target, base_url)
        installed.append(target)
    return installed


def _install_one(models_dir: Path, pin: ModelPin, target: Path, base_url: str) -> None:
    with tempfile.TemporaryDirectory(dir=models_dir, prefix=".download-") as scratch:
        wheel = Path(scratch) / "model.whl"
        actual = _download(pin.url(base_url), wheel)
        if actual != pin.sha256:
            raise ModelError(f"{pin.tag}: SHA-256 {actual} does not match the pin {pin.sha256}")
        prefix = f"{pin.name}/{pin.tag}/"
        unpacked = Path(scratch) / pin.tag
        with zipfile.ZipFile(wheel) as archive:
            for member in archive.infolist():
                if member.is_dir() or not member.filename.startswith(prefix):
                    continue
                relative = Path(member.filename.removeprefix(prefix))
                if relative.is_absolute() or ".." in relative.parts:
                    raise ModelError(f"{pin.tag}: unsafe path in the wheel: {member.filename}")
                destination = unpacked / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, destination.open("wb") as sink:
                    shutil.copyfileobj(source, sink)
        if not (unpacked / "config.cfg").is_file():
            raise ModelError(f"{pin.tag}: the wheel holds no model at {prefix}")
        unpacked.rename(target)


def default_models_dir() -> Path:
    """``AMP_SPACY_MODELS_DIR`` if set, else :data:`DEFAULT_CACHE`."""
    configured = os.environ.get("AMP_SPACY_MODELS_DIR")
    return Path(configured) if configured else DEFAULT_CACHE


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="amp-pii-models")
    commands = parser.add_subparsers(dest="command", required=True)
    install_command = commands.add_parser("install", help="install the pinned spaCy models")
    install_command.add_argument("directory", type=Path, nargs="?", default=None)
    args = parser.parse_args(argv)
    directory = args.directory if args.directory is not None else default_models_dir()
    try:
        for path in install(directory):
            print(path)
    except (ModelError, httpx.HTTPError, OSError) as problem:
        parser.exit(1, f"amp-pii-models: {problem}\n")
