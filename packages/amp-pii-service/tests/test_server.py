"""The command line: what it refuses to start with."""

import json

import pytest
from amp_pii_service.detection import Detector
from amp_pii_service.langfuse_traces import LangfuseRunTracer
from amp_pii_service.models import default_models_dir
from amp_pii_service.server import build, parser, run_tracer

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


def test_a_service_that_only_the_sandbox_service_could_call_does_not_start() -> None:
    account = "system:serviceaccount:amp:amp-sandbox-service"
    with pytest.raises(SystemExit):
        build(
            [
                *("--upstream", "http://key-proxy:8080", "--store", "memory"),
                *("--sandbox-service-account", account),
            ]
        )


def test_runs_are_traced_only_with_all_of_langfuses_variables() -> None:
    variables = {
        "LANGFUSE_PUBLIC_KEY": "pk-lf-server-0000",
        "LANGFUSE_SECRET_KEY": "dummy-secret-0000",
        "LANGFUSE_BASE_URL": "http://127.0.0.1:9",
    }

    tracer = run_tracer(variables)
    assert isinstance(tracer, LangfuseRunTracer)
    tracer.shutdown()
    for name in variables:
        assert run_tracer({**variables, name: ""}) is None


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


@pytest.mark.parametrize(
    "url",
    [
        "redis://:dummy-secret-0000@amp-pii-redis:6379/0",
        "redis://default:dummy-secret-0000@amp-pii-redis:6379/0",
        "rediss://amp-pii-redis:6379/0?password=dummy-secret-0000",
    ],
    ids=["password", "user-and-password", "password-in-query"],
)
def test_a_redis_url_with_a_password_is_refused(
    url: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build([*_STARTABLE[:2], "--rag-agent-account", "a", "--redis-url", url])

    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "--redis-password-file" in err
    assert "dummy-secret-0000" not in err


def test_a_redis_url_with_a_user_but_no_password_is_accepted() -> None:
    args = parser().parse_args(
        ["--upstream", "http://key-proxy:8080", "--redis-url", "redis://amp@amp-pii-redis:6379/0"]
    )

    assert args.redis_url == "redis://amp@amp-pii-redis:6379/0"
