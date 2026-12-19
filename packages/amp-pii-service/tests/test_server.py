"""The command line: what it refuses to start with."""

import pytest
from amp_pii_service.server import build, parser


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
