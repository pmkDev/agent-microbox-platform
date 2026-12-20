"""Messages API hop conformance suite.

Every component on the model path speaks the Messages API. A hop chain (zero or more hops
in front of an upstream, each reachable by URL) must answer every case like the upstream
does when called directly. Python hops are served in-process with :func:`serve_asgi`;
other hops, such as Rust binaries, only need to listen on a port.
"""

from amp_mock_model import serve as serve_asgi

from amp_conformance.cases import CORE_CASES, MODEL, Case, answer_tool_calls, ask
from amp_conformance.chain import DUMMY_KEY, HopChain, default_headers, mock_upstream
from amp_conformance.check import (
    Exchange,
    check_case,
    normalize_block,
    normalize_exchange,
    run_case,
    send,
)
from amp_conformance.errors import ConformanceError
from amp_conformance.real_model import (
    REAL_MODEL_CASES,
    RealModelSuite,
    normalize_by_shape,
    ollama_like,
    real_model_cases,
)
from amp_conformance.streams import ServerSentEvent, StreamError, assemble_stream, parse_sse
from amp_conformance.suite import ConformanceSuite

__all__ = [
    "CORE_CASES",
    "DUMMY_KEY",
    "MODEL",
    "REAL_MODEL_CASES",
    "Case",
    "ConformanceError",
    "ConformanceSuite",
    "Exchange",
    "HopChain",
    "RealModelSuite",
    "ServerSentEvent",
    "StreamError",
    "answer_tool_calls",
    "ask",
    "assemble_stream",
    "check_case",
    "default_headers",
    "mock_upstream",
    "normalize_block",
    "normalize_by_shape",
    "normalize_exchange",
    "ollama_like",
    "parse_sse",
    "real_model_cases",
    "run_case",
    "send",
    "serve_asgi",
]
