#!/usr/bin/env python3
"""T2: Langfuse's trace of a question with planted personal data holds pseudonyms only.

    check-trace.py <observations.json> <words of the question> <planted value>...

The file is Langfuse's answer to ``/api/public/v2/observations`` with the inputs and
outputs. The words tell the question's trace from others. Exit codes: 0 the question's
trace is there with a pseudonym, and no trace holds a planted value, 1 a trace holds one
in clear text, 3 neither yet.
"""

import json
import sys


def main() -> int:
    path, question, *planted = sys.argv[1:]
    if not planted:
        sys.exit("check-trace.py: no planted value to look for")
    with open(path, encoding="utf-8") as file:
        observations = json.load(file).get("data") or []
    texts = [
        json.dumps([seen.get("input"), seen.get("output")], ensure_ascii=False)
        for seen in observations
    ]
    leaked = [value for value in planted if any(value in text for text in texts)]
    if leaked:
        print(f"the trace holds clear text: {', '.join(leaked)}", file=sys.stderr)
        return 1
    there = any(question in text and "[[PERSON_" in text for text in texts)
    return 0 if there else 3


if __name__ == "__main__":
    sys.exit(main())
