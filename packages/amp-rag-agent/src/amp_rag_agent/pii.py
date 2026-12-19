"""Texts for traces, in the pseudonymized form the model saw.

The PII service pseudonymizes the model call and re-identifies the answer, so the agent
holds only clear text. Before anything goes into a trace, the agent sends it to the PII
service's ``POST /amp/v1/pseudonymize`` in the same session as the model call and gets it
back with the session's pseudonyms and counts per entity type. If that fails, the trace
gets no text at all: never clear text.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

import httpx2

from amp_rag_agent.model import TokenSource

PSEUDONYMIZE = "/amp/v1/pseudonymize"
_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class Pseudonymized:
    """Texts in pseudonymized form, in the order given, and pseudonyms per entity type."""

    texts: tuple[str, ...]
    counts: Mapping[str, int]


class PiiTraceClient:
    """Asks the PII service at ``pii_service_url`` for the pseudonymized form of texts."""

    def __init__(self, pii_service_url: str, *, token: TokenSource) -> None:
        self._token = token
        # trust_env=False: no proxy or netrc from the environment.
        self._http = httpx2.AsyncClient(
            base_url=pii_service_url, timeout=_TIMEOUT_SECONDS, trust_env=False
        )

    async def pseudonymize(
        self, texts: Sequence[str], *, session: str, visitor: str | None = None
    ) -> Pseudonymized | None:
        """``texts`` as the model saw them in ``session``, or None if that is not known."""
        headers = {"authorization": f"Bearer {self._token()}", "x-amp-session": session}
        if visitor is not None:
            headers["x-amp-visitor"] = visitor
        try:
            answer = await self._http.post(
                PSEUDONYMIZE, json={"texts": list(texts)}, headers=headers
            )
            if answer.status_code != 200:
                return None
            body = answer.json()
        except (httpx2.HTTPError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        body = cast(dict[str, Any], body)
        returned = body.get("texts")
        counts = body.get("counts")
        if (
            not isinstance(returned, list)
            or len(cast(list[Any], returned)) != len(texts)
            or not all(isinstance(t, str) for t in cast(list[Any], returned))
            or not isinstance(counts, dict)
            or not all(
                isinstance(v, int) and not isinstance(v, bool)
                for v in cast(dict[str, Any], counts).values()
            )
        ):
            return None
        return Pseudonymized(
            texts=tuple(cast(list[str], returned)),
            counts={str(k): int(v) for k, v in cast(dict[str, Any], counts).items()},
        )

    async def aclose(self) -> None:
        await self._http.aclose()
