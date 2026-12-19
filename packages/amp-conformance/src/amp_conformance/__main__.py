"""Run the core cases against a chain that is already listening, without writing pytest code.

python -m amp_conformance --entry http://127.0.0.1:8081 --upstream http://127.0.0.1:8080
"""

import argparse
import sys
from collections.abc import Sequence

from amp_conformance.cases import CORE_CASES
from amp_conformance.chain import HopChain
from amp_conformance.check import check_case


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Messages API hop conformance suite.")
    parser.add_argument("--entry", required=True, help="base URL where requests enter the chain")
    parser.add_argument("--upstream", required=True, help="base URL of the upstream, direct")
    parser.add_argument("--case", action="append", help="run only this case (repeatable)")
    args = parser.parse_args(argv)
    chain = HopChain(entry_url=args.entry, upstream_url=args.upstream)
    selected = [case for case in CORE_CASES if not args.case or case.name in args.case]
    failures = 0
    for case in selected:
        try:
            check_case(chain, case)
        except AssertionError as error:
            failures += 1
            print(f"FAIL {case.name}: {error}")
        else:
            print(f"PASS {case.name}")
    return 1 if failures or not selected else 0


if __name__ == "__main__":
    sys.exit(main())
