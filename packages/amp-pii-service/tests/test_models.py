"""Installing the pinned spaCy models: checked against their SHA-256, unpacked, idempotent.

A fake release server stands in for GitHub; the real download is exercised by the
``detector`` fixture, which installs the pinned models before the other tests use them.
"""

import hashlib
import io
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from amp_conformance import serve_asgi
from amp_pii_service.models import ModelError, ModelPin, install, pinned_models
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


def fake_wheel(name: str, version: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as wheel:
        wheel.writestr(f"{name}/__init__.py", "")
        wheel.writestr(f"{name}/{name}-{version}/config.cfg", "[nlp]\n")
        wheel.writestr(f"{name}/{name}-{version}/ner/model", "weights")
        wheel.writestr(f"{name}-{version}.dist-info/METADATA", "Name: x\n")
    return buffer.getvalue()


WHEEL = fake_wheel("xx_test_sm", "1.2.3")


@pytest.fixture
def releases() -> Iterator[tuple[str, list[str]]]:
    downloads: list[str] = []

    async def asset(request: Request) -> Response:
        downloads.append(request.url.path)
        return Response(WHEEL, media_type="application/octet-stream")

    app = Starlette(routes=[Route("/{path:path}", asset)])
    with serve_asgi(app) as url:
        yield url, downloads


def pin(sha256: str) -> ModelPin:
    return ModelPin(language="xx", name="xx_test_sm", version="1.2.3", sha256=sha256)


def test_the_pins_name_one_model_per_language_with_a_digest() -> None:
    pins = pinned_models()

    assert {p.language for p in pins} == {"en", "de"}
    assert {p.name for p in pins} == {"en_core_web_lg", "de_core_news_md"}
    assert all(len(p.sha256) == 64 for p in pins)
    assert pins[0].url().startswith("https://github.com/explosion/spacy-models/releases/download/")


def test_a_model_is_downloaded_checked_and_unpacked(
    releases: tuple[str, list[str]], tmp_path: Path
) -> None:
    url, downloads = releases
    model = pin(hashlib.sha256(WHEEL).hexdigest())

    [path] = install(tmp_path, [model], base_url=url)

    assert path == tmp_path / "xx_test_sm-1.2.3"
    assert (path / "config.cfg").read_text() == "[nlp]\n"
    assert (path / "ner" / "model").read_text() == "weights"
    assert downloads == ["/xx_test_sm-1.2.3/xx_test_sm-1.2.3-py3-none-any.whl"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["xx_test_sm-1.2.3"]


def test_an_installed_model_is_not_downloaded_again(
    releases: tuple[str, list[str]], tmp_path: Path
) -> None:
    url, downloads = releases
    model = pin(hashlib.sha256(WHEEL).hexdigest())

    install(tmp_path, [model], base_url=url)
    install(tmp_path, [model], base_url=url)

    assert len(downloads) == 1


def test_a_wheel_with_another_digest_is_refused_and_nothing_is_installed(
    releases: tuple[str, list[str]], tmp_path: Path
) -> None:
    url, _ = releases

    with pytest.raises(ModelError, match="SHA-256"):
        install(tmp_path, [pin("0" * 64)], base_url=url)

    assert list(tmp_path.iterdir()) == []
