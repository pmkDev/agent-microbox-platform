#!/usr/bin/env python3
"""T2: Langfuse's trace of a question with planted personal data holds pseudonyms only.

    check-trace.py [--in NAME,...] <observations.json> <words of the question> <planted word>...

The file is Langfuse's answer to ``/api/public/v2/observations`` with inputs, outputs and
metadata. The words tell the question's trace from others, and ``--in`` names the
observations that must hold them: by default those of a question to the RAG agent. A planted
word is searched in every observation, in any case, so half a name is a leak too.

Exit codes: 0 the question's trace is there, with a pseudonym, and no planted word is
anywhere; 4 a planted word is there in clear text; 3 neither, or not an answer of
Langfuse's: ask again.
"""

import json
import sys
from typing import Any

#: The observations that hold the question: the trace's root and the model call.
HOLD_THE_QUESTION = {"rag-question", "model"}

CLEAN = 0
NOT_YET = 3
CLEAR_TEXT = 4


def _observations(path: str) -> list[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)["data"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"no answer of Langfuse's: {error!r}")
        return []
    return data if isinstance(data, list) else []


def main() -> int:
    arguments = sys.argv[1:]
    holding = HOLD_THE_QUESTION
    if arguments[0] == "--in":
        holding = set(arguments[1].split(","))
        arguments = arguments[2:]
    path, question, *planted = arguments
    if not planted:
        sys.exit("check-trace.py: no planted word to look for")
    texts = [
        (seen.get("name"), json.dumps(seen, ensure_ascii=False)) for seen in _observations(path)
    ]
    leaked = [word for word in planted if any(word.lower() in text.lower() for _, text in texts)]
    if leaked:
        print(f"the trace holds clear text: {', '.join(leaked)}", file=sys.stderr)
        return CLEAR_TEXT
    clean = {name for name, text in texts if question in text and "[[PERSON_" in text}
    return CLEAN if clean >= holding else NOT_YET


if __name__ == "__main__":
    sys.exit(main())
