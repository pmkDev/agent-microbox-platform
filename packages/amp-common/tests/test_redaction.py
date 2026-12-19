"""Behaviour of redact() at its public interface."""

from amp_common.redaction import REDACTED, redact

DUMMY = "dummy-secret-0000"


def test_credential_headers_are_redacted_whatever_their_case() -> None:
    headers = {"Authorization": f"Bearer {DUMMY}", "X-Api-Key": DUMMY, "content-type": "json"}

    assert redact(headers) == {
        "Authorization": REDACTED,
        "X-Api-Key": REDACTED,
        "content-type": "json",
    }


def test_tokens_secrets_passwords_and_cookies_are_redacted() -> None:
    fields = {
        "access_token": DUMMY,
        "client_secret": DUMMY,
        "password": DUMMY,
        "Cookie": DUMMY,
        "Set-Cookie": DUMMY,
    }

    assert redact(fields) == dict.fromkeys(fields, REDACTED)


def test_token_counts_are_kept() -> None:
    usage = {"input_tokens": 12, "output_tokens": 34, "max_tokens": 1024}

    assert redact(usage) == usage


def test_nested_mappings_and_lists_are_redacted_without_changing_the_input() -> None:
    record = {
        "status": 200,
        "request": {"headers": {"authorization": DUMMY, "accept": "text/event-stream"}},
        "upstreams": [{"name": "mock", "api_key": DUMMY}],
    }

    redacted = redact(record)

    assert redacted == {
        "status": 200,
        "request": {"headers": {"authorization": REDACTED, "accept": "text/event-stream"}},
        "upstreams": [{"name": "mock", "api_key": REDACTED}],
    }
    assert DUMMY not in repr(redacted)
    assert record["upstreams"] == [{"name": "mock", "api_key": DUMMY}]
