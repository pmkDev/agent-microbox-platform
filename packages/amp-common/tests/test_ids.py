"""The identifiers every AMP service checks on its own: run ids, session ids, the dummy key."""

from datetime import UTC, datetime

from amp_common.ids import DUMMY_CREDENTIAL, RUN_ID, SESSION_ID, new_run_id, started_at


def test_a_new_run_id_is_in_agent_microboxs_format() -> None:
    run_id = new_run_id(datetime(2026, 12, 20, 9, 30, 5, tzinfo=UTC))

    assert run_id.startswith("20261220T093005Z-")
    assert RUN_ID.fullmatch(run_id)
    assert new_run_id() != new_run_id()


def test_run_ids_of_another_shape_do_not_match() -> None:
    for text in ("20261220T093005Z-ABCDEF0123456789", "20261220T093005Z-0123", "run-1", ""):
        assert RUN_ID.fullmatch(text) is None
    # Digits, but not ASCII's.
    assert RUN_ID.fullmatch("\u0662\u0660\u0662\u06661220T093005Z-0123456789abcdef") is None


def test_a_run_id_says_when_its_run_started() -> None:
    started = datetime(2026, 12, 20, 9, 30, 5, tzinfo=UTC)

    assert started_at("20261220T093005Z-0123456789abcdef") == started
    # No such month, and no run id.
    assert started_at("20261320T093005Z-0123456789abcdef") is None
    assert started_at("20261220T093005Z") is None


def test_session_ids_are_1_to_128_safe_characters() -> None:
    assert SESSION_ID.fullmatch("chat-0001")
    assert SESSION_ID.fullmatch("20261220T093005Z-0123456789abcdef")
    assert SESSION_ID.fullmatch("a" * 129) is None
    assert SESSION_ID.fullmatch("chat 1") is None
    assert SESSION_ID.fullmatch("") is None


def test_the_dummy_credential_is_an_obvious_dummy() -> None:
    assert DUMMY_CREDENTIAL == "dummy-secret-0000"
