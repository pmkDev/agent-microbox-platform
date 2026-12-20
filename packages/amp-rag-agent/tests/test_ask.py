"""``POST /ask`` at its HTTP seam: answers with citations, refusals, and bad requests.

The model is the mock, scripted per test; the PII service between them is the real one.
"""

import httpx
import pytest
from amp_mock_model import Fixture
from amp_rag_agent.testing import ServePlatform, answer_tool

QUESTION = "Wie viel verdient man als Data Engineer bei Blauwalden Analytics in Haselbrück?"
SALARY = "Vergütung: 77–90 Tsd. € p. a."  # noqa: RUF001 - the corpus writes an en dash


def ask(url: str, question: str, session: str = "chat-0001") -> httpx.Response:
    return httpx.post(f"{url}/ask", json={"question": question, "session": session}, timeout=60)


def test_an_answer_cites_the_posting_it_comes_from(serve_platform: ServePlatform) -> None:
    reply = answer_tool("77.000 bis 90.000 € im Jahr.", [("de-021", SALARY)])
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        answer = ask(platform.url, QUESTION)

    assert answer.status_code == 200
    assert answer.json() == {
        "answer": "77.000 bis 90.000 € im Jahr.",
        "citations": [{"posting_id": "de-021", "title": "Data Engineer (m/w/d)", "quote": SALARY}],
        "refused": False,
    }


def test_the_model_sees_the_retrieved_postings_and_the_question_only_as_data(
    serve_platform: ServePlatform,
) -> None:
    reply = answer_tool("77.000 bis 90.000 € im Jahr.", [("de-021", SALARY)])
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        ask(platform.url, QUESTION)

    (request,) = platform.model_received.bodies
    assert request["model"] == "claude-haiku-5-5"
    assert request["messages"] == [{"role": "user", "content": QUESTION}]
    postings = [block["text"] for block in request["system"][1:]]
    assert len(postings) == 5
    assert postings[0].startswith('<posting id="de-021">\nData Engineer (m/w/d)\n')
    assert [tool["name"] for tool in request["tools"]] == ["submit_answer"]
    assert request["tools"][0]["strict"] is True


def test_a_question_the_corpus_cannot_answer_is_refused(serve_platform: ServePlatform) -> None:
    question = "What does an airline pilot earn in Brightwater?"
    reply = answer_tool("The postings do not say.", [], refused=True)
    with serve_platform([Fixture(when=question, content=reply)]) as platform:
        answer = ask(platform.url, question)

    assert answer.status_code == 200
    assert answer.json() == {
        "answer": "The postings do not say.",
        "citations": [],
        "refused": True,
    }


@pytest.mark.parametrize(
    "citations",
    [
        [("de-021", "Firmenwagen auch zur privaten Nutzung")],  # not in the posting
        [("de-999", SALARY)],  # no such posting
        [("en-021", "Lead a team of eight on the night shift")],  # real, but not retrieved
        [],  # an answer without a citation
    ],
    ids=["invented-quote", "unknown-posting", "not-retrieved", "no-citation"],
)
def test_an_answer_without_a_valid_citation_is_refused(
    serve_platform: ServePlatform, citations: list[tuple[str, str]]
) -> None:
    reply = answer_tool("Es gibt einen Firmenwagen.", citations)
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        answer = ask(platform.url, QUESTION)

    assert answer.status_code == 200
    body = answer.json()
    assert body["refused"] is True
    assert body["citations"] == []
    assert "Firmenwagen" not in body["answer"]


def test_invalid_citations_are_dropped_and_valid_ones_kept(serve_platform: ServePlatform) -> None:
    reply = answer_tool("77.000 bis 90.000 € im Jahr.", [("de-999", SALARY), ("de-021", SALARY)])
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        body = ask(platform.url, QUESTION).json()

    assert body["refused"] is False
    assert [c["posting_id"] for c in body["citations"]] == ["de-021"]


def test_a_reply_that_does_not_use_the_answer_tool_is_refused(
    serve_platform: ServePlatform,
) -> None:
    reply = [{"type": "text", "text": "Ungefähr 80.000 €."}]
    with serve_platform([Fixture(when=QUESTION, content=reply)]) as platform:
        body = ask(platform.url, QUESTION).json()

    assert body["refused"] is True
    assert body["citations"] == []


def test_a_json_answer_in_text_is_accepted_from_models_without_tool_use(
    serve_platform: ServePlatform,
) -> None:
    text = (
        '```json\n{"answer": "77.000 bis 90.000 € im Jahr.", "citations": '
        f'[{{"posting_id": "de-021", "quote": "{SALARY}"}}], "refused": false}}\n```'
    )
    with serve_platform(
        [Fixture(when=QUESTION, content=[{"type": "text", "text": text}])]
    ) as platform:
        body = ask(platform.url, QUESTION).json()

    assert body["refused"] is False
    assert body["citations"][0]["posting_id"] == "de-021"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"question": "", "session": "chat-0001"},
        {"question": "x" * 2001, "session": "chat-0001"},
        {"question": "Hi?", "session": "bad session id"},
        {"question": 7, "session": "chat-0001"},
        [],
    ],
    ids=["empty", "no-question", "too-long", "bad-session", "not-a-string", "not-an-object"],
)
def test_malformed_requests_are_refused_before_anything_is_called(
    serve_platform: ServePlatform, body: object
) -> None:
    with serve_platform() as platform:
        answer = httpx.post(f"{platform.url}/ask", json=body)

    assert answer.status_code == 400
    assert answer.json()["error"]["type"] == "invalid_request_error"
    assert platform.model_received.bodies == []


def test_an_error_on_the_model_path_is_reported_as_bad_gateway(
    serve_platform: ServePlatform,
) -> None:
    with serve_platform(upstream="http://127.0.0.1:9") as platform:  # nothing listens there
        answer = ask(platform.url, QUESTION)

    assert answer.status_code == 502
    assert answer.json()["error"]["type"] == "api_error"


def test_only_ask_is_served(serve_platform: ServePlatform) -> None:
    with serve_platform() as platform:
        assert httpx.get(f"{platform.url}/ask").status_code == 404
        assert httpx.post(f"{platform.url}/v1/messages", json={}).status_code == 404
