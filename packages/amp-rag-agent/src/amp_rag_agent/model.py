"""The model path: the Messages API through the PII service, and nothing else.

:class:`ModelClient` is the only place in the RAG agent that talks to a model. It builds
the Anthropic SDK client with the PII service as its base URL and the agent's
service-account token as its only credential, so the SDK never reads a key, a base URL
or a profile from the environment. Its OpenTelemetry spans are switched off: they would
carry the re-identified answer past the PII service. The PII service sends the call on
through the key proxy to the upstream (the mock model, Ollama or Claude).
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast

import anthropic
from anthropic.types import MessageParam, TextBlockParam, ToolParam

#: Reads the agent's current service-account token (projected tokens rotate).
TokenSource = Callable[[], str]
_TIMEOUT_SECONDS = 120.0


class ModelPathError(Exception):
    """The PII service, the key proxy or the upstream refused or failed the call."""

    def __init__(self, status: int, kind: str, retry_after: str | None = None) -> None:
        super().__init__(f"the model path answered {status} {kind}")
        self.status = status
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class ModelReply:
    """What the model answered: content blocks as JSON, the model, tokens and timing."""

    content: list[dict[str, Any]]
    model: str
    input_tokens: int
    output_tokens: int
    started_ns: int
    ended_ns: int

    @property
    def latency_ms(self) -> float:
        return round((self.ended_ns - self.started_ns) / 1e6, 3)


class ModelClient:
    """Messages API calls through the PII service at ``pii_service_url``.

    Every call names its chat session (``X-Amp-Session``) and, if known, the visitor
    (``X-Amp-Visitor``), and authenticates with ``token()``.
    """

    def __init__(
        self,
        pii_service_url: str,
        *,
        token: TokenSource,
        model: str,
        max_tokens: int = 4096,
        max_retries: int = 2,
    ) -> None:
        if not pii_service_url.startswith(("http://", "https://")):
            raise ValueError(f"the PII service URL must be http(s): {pii_service_url!r}")
        self._token = token
        self.model = model
        self._max_tokens = max_tokens
        self._client = anthropic.AsyncAnthropic(
            base_url=pii_service_url,
            # A placeholder: every call replaces it with the current token (with_options).
            auth_token="unset",  # noqa: S106 - not a credential
            max_retries=max_retries,
            timeout=_TIMEOUT_SECONDS,
            open_telemetry=False,
        )

    async def complete(
        self,
        *,
        system: Sequence[TextBlockParam],
        messages: Sequence[MessageParam],
        tools: Sequence[ToolParam],
        session: str,
        visitor: str | None = None,
    ) -> ModelReply:
        headers = {"x-amp-session": session}
        if visitor is not None:
            headers["x-amp-visitor"] = visitor
        client = self._client.with_options(auth_token=self._token())
        started = time.time_ns()
        try:
            message = await client.messages.create(
                model=self.model,
                max_tokens=self._max_tokens,
                system=list(system),
                messages=list(messages),
                tools=list(tools),
                extra_headers=headers,
            )
        except anthropic.APIStatusError as problem:
            body: object = problem.body
            error = cast(dict[str, Any], body).get("error") if isinstance(body, dict) else None
            kind = cast(dict[str, Any], error).get("type") if isinstance(error, dict) else None
            raise ModelPathError(
                problem.status_code,
                kind if isinstance(kind, str) else "api_error",
                problem.response.headers.get("retry-after"),
            ) from problem
        except anthropic.APIError as problem:
            raise ModelPathError(502, "api_error") from problem
        ended = time.time_ns()
        return ModelReply(
            content=[block.model_dump(mode="json") for block in message.content],
            model=message.model,
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
            started_ns=started,
            ended_ns=ended,
        )

    async def aclose(self) -> None:
        await self._client.close()
