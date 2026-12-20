"""The RAG agent: retrieve, ask the model through the PII service, check the citations, trace.

For each question:

1. The retriever picks the ``k`` best postings.
2. The model gets them in the system prompt and the question as the only user message,
   through the PII service (:class:`amp_rag_agent.model.ModelClient`), and answers with
   ``submit_answer`` (:mod:`amp_rag_agent.answer`).
3. Citations that do not hold are dropped; with none left, or when the model refuses,
   the agent refuses.
4. One trace: the retrieval, the model call with tokens, cost and latency, and the
   question, answer and quotes in pseudonymized form with counts per entity type.
"""

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from amp_corpus import Posting

from amp_rag_agent.answer import ANSWER_TOOL, citation_holds, parse_answer, system_blocks
from amp_rag_agent.metrics import RagMetrics
from amp_rag_agent.model import ModelClient, ModelPathError, ModelReply, TokenSource
from amp_rag_agent.pii import PiiTraceClient
from amp_rag_agent.retrieval import Hit, Retriever
from amp_rag_agent.tracing import Json, Observation, Tracer, session_digest

DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_K = 5
REFUSAL = "The job postings I have do not answer this question."

#: USD per million input and output tokens, for the cost in traces. Claude Haiku 5.5 is
#: priced for prompts up to 100K tokens; a RAG prompt with five postings stays far below.
PRICES: Mapping[str, tuple[float, float]] = {"claude-haiku-5-5": (0.10, 0.50)}

RefusalReason = Literal["model", "no_valid_citation", "no_structured_answer"]


@dataclass(frozen=True)
class Citation:
    """A citation that holds: the posting, its title and the supporting quote."""

    posting_id: str
    title: str
    quote: str


@dataclass(frozen=True)
class Answer:
    """What the agent answers, and what the eval measures."""

    answer: str
    citations: tuple[Citation, ...]
    refused: bool
    refusal_reason: RefusalReason | None
    retrieved: tuple[Hit, ...]
    proposed_citations: int
    rejected_citations: int


def cost(model: str, input_tokens: int, output_tokens: int) -> dict[str, float] | None:
    """The call's cost in USD, if the model's price is known."""
    price = PRICES.get(model)
    if price is None:
        return None
    return {
        "input": input_tokens * price[0] / 1e6,
        "output": output_tokens * price[1] / 1e6,
        "total": (input_tokens * price[0] + output_tokens * price[1]) / 1e6,
    }


class RagAgent:
    def __init__(
        self,
        *,
        retriever: Retriever,
        model: ModelClient,
        pii: PiiTraceClient,
        tracer: Tracer,
        k: int = DEFAULT_K,
        metrics: RagMetrics | None = None,
    ) -> None:
        self._retriever = retriever
        self._model = model
        self._pii = pii
        self._tracer = tracer
        self._k = k
        self._metrics = metrics

    @classmethod
    def through_pii_service(
        cls,
        pii_service_url: str,
        *,
        token: TokenSource,
        retriever: Retriever,
        tracer: Tracer,
        model: str = DEFAULT_MODEL,
        k: int = DEFAULT_K,
        metrics: RagMetrics | None = None,
    ) -> "RagAgent":
        """The agent with its model calls and trace texts going to the PII service only."""
        return cls(
            retriever=retriever,
            model=ModelClient(pii_service_url, token=token, model=model),
            pii=PiiTraceClient(pii_service_url, token=token),
            tracer=tracer,
            k=k,
            metrics=metrics,
        )

    async def ask(self, question: str, *, session: str, visitor: str | None = None) -> Answer:
        """Answer ``question`` in chat ``session``. Raises ``ModelPathError``."""
        trace = self._tracer.start("rag-question", session=session_digest(session))
        retrieval = trace.child("retrieval", "retriever")
        # In a thread: on pgvector, retrieval waits for Postgres.
        hits = await asyncio.to_thread(self._retriever.retrieve, question, self._k)
        given: dict[str, Posting] = {}
        for hit in hits:
            posting = self._retriever.posting(hit.posting_id)
            if posting is not None:
                given[posting.id] = posting
        retrieval.end(
            output={"postings": [{"id": h.posting_id, "score": h.score} for h in hits]},
            metadata={"k": self._k},
        )
        call = trace.child("model", "generation", model=self._model.model)
        started = time.perf_counter()
        try:
            reply = await self._model.complete(
                system=system_blocks(list(given.values())),
                messages=[{"role": "user", "content": question}],
                tools=[ANSWER_TOOL],
                session=session,
                visitor=visitor,
            )
        except Exception as problem:
            if self._metrics is not None:
                status = problem.status if isinstance(problem, ModelPathError) else None
                self._metrics.model_call("error", time.perf_counter() - started, status)
            failure: dict[str, Json] = {"error": type(problem).__name__}
            call.end(metadata=failure)
            trace.end(metadata=failure)
            raise
        answer = self._checked(reply, given, tuple(hits))
        if self._metrics is not None:
            self._metrics.model_call("ok", time.perf_counter() - started)
            self._metrics.answer("refused" if answer.refused else "answered")
        await self._trace(trace, call, reply, question, answer, session, visitor)
        return answer

    def _checked(
        self, reply: ModelReply, given: Mapping[str, Posting], hits: tuple[Hit, ...]
    ) -> Answer:
        proposed = parse_answer(reply.content)
        if proposed is None:
            return Answer(REFUSAL, (), True, "no_structured_answer", hits, 0, 0)
        held = [c for c in proposed.citations if citation_holds(c, given)]
        rejected = len(proposed.citations) - len(held)
        if proposed.refused:
            text = proposed.answer.strip() or REFUSAL
            return Answer(text, (), True, "model", hits, len(proposed.citations), rejected)
        if not held:
            return Answer(
                REFUSAL, (), True, "no_valid_citation", hits, len(proposed.citations), rejected
            )
        citations: list[Citation] = []
        for citation in held:
            if all(c.posting_id != citation.posting_id for c in citations):
                title = given[citation.posting_id].title
                citations.append(Citation(citation.posting_id, title, citation.quote))
        return Answer(
            proposed.answer, tuple(citations), False, None, hits, len(proposed.citations), rejected
        )

    async def _trace(
        self,
        trace: Observation,
        call: Observation,
        reply: ModelReply,
        question: str,
        answer: Answer,
        session: str,
        visitor: str | None,
    ) -> None:
        texts = [question, answer.answer, *(c.quote for c in answer.citations)]
        pseudonymized = await self._pii.pseudonymize(texts, session=session, visitor=visitor)
        if pseudonymized is None:
            question_text: Json = None
            answer_text: Json = None
            quotes: list[Json] = [None for _ in answer.citations]
            pii: Json = None
        else:
            question_text, answer_text, *rest = pseudonymized.texts
            quotes = list(rest)
            pii = dict(pseudonymized.counts)
        output: dict[str, Json] = {
            "answer": answer_text,
            "refused": answer.refused,
            "citations": [
                {"posting_id": c.posting_id, "quote": quote}
                for c, quote in zip(answer.citations, quotes, strict=True)
            ],
        }
        usage = {"input": reply.input_tokens, "output": reply.output_tokens}
        call.end(
            input={"question": question_text, "postings": [h.posting_id for h in answer.retrieved]},
            output=output,
            metadata={"latency_ms": reply.latency_ms, "pii": pii},
            usage=usage,
            cost=cost(reply.model, reply.input_tokens, reply.output_tokens),
            end_ns=reply.ended_ns,
        )
        trace.end(
            input={"question": question_text},
            output=output,
            metadata={
                "pii": pii,
                "pii_unavailable": pseudonymized is None,
                "refusal_reason": answer.refusal_reason,
                "proposed_citations": answer.proposed_citations,
                "rejected_citations": answer.rejected_citations,
            },
        )

    async def aclose(self) -> None:
        await self._model.aclose()
        await self._pii.aclose()
