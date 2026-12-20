"""The command line: what it refuses to start with."""

import json

import pytest
from amp_pii_service.detection import Detector
from amp_pii_service.models import default_models_dir
from amp_pii_service.server import build, parser

_STARTABLE = [
    "--upstream",
    "http://key-proxy:8080",
    "--store",
    "memory",
    "--rag-agent-account",
    "system:serviceaccount:amp:rag-agent",
    "--models-dir",
    str(default_models_dir()),
]


def test_a_service_that_would_accept_no_caller_does_not_start(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build(["--upstream", "http://key-proxy:8080", "--store", "memory"])

    assert exit_info.value.code == 2
    assert "--forwarder-account" in capsys.readouterr().err


def test_a_malformed_limit_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        build(["--upstream", "http://key-proxy:8080", "--limit-key", "fast"])

    assert "PER_SECOND:BURST" in capsys.readouterr().err


def test_streamed_answers_are_re_identified_while_they_stream_by_default() -> None:
    default = parser().parse_args(["--upstream", "http://key-proxy:8080"])
    buffered = parser().parse_args(
        ["--upstream", "http://key-proxy:8080", "--stream-mode", "buffered"]
    )

    assert default.stream_mode == "true-streaming"
    assert buffered.stream_mode == "buffered"


def test_an_unknown_stream_mode_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        build(["--upstream", "http://key-proxy:8080", "--stream-mode", "eventually"])

    assert "--stream-mode" in capsys.readouterr().err


def test_unscanned_media_is_refused_unless_explicitly_allowed() -> None:
    default = parser().parse_args(["--upstream", "http://key-proxy:8080"])
    allowed = parser().parse_args(
        ["--upstream", "http://key-proxy:8080", "--allow-unscanned-media"]
    )

    assert default.allow_unscanned_media is False
    assert allowed.allow_unscanned_media is True


def test_allowing_unscanned_media_is_logged_as_a_warning_at_startup(
    detector: Detector, capsys: pytest.CaptureFixture[str]
) -> None:
    build([*_STARTABLE, "--allow-unscanned-media"])

    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    warnings = [line for line in lines if line.get("level") == "warning"]
    assert [line["event"] for line in warnings] == ["unscanned_media_allowed"]


def test_no_warning_is_logged_when_unscanned_media_is_refused(
    detector: Detector, capsys: pytest.CaptureFixture[str]
) -> None:
    build(_STARTABLE)

    assert "unscanned_media_allowed" not in capsys.readouterr().err
