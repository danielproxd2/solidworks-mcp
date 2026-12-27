"""Smoke-test the solidworks-harness in-process add-in over the named pipe.

Prerequisites: SolidWorks open with the solidworks-harness bridge add-in loaded
(Tools > Add-Ins). Then, from the repo root:

    uv run python tools/addin_ping.py

Sends `ping` and `capabilities` and prints the raw response envelopes. A
successful run confirms the whole bridge: Python -> named pipe -> add-in
background thread -> OnIdle dispatch on SolidWorks' main thread -> response.
"""

import json
import sys

from solidworks_harness.addin_client import _PipeClient


def main() -> int:
    pipe = _PipeClient()
    # Repeat the sequence so a single success isn't mistaken for a working
    # bridge: the original OnIdle-only bug let the FIRST call through and stalled
    # the SECOND. With the main-thread timer drain, every call must return.
    for round_ in (1, 2):
        for tool in ("ping", "capabilities"):
            try:
                resp = pipe.call(tool, {})
            except Exception as exc:  # noqa: BLE001
                print(f"[{round_}] {tool}: ERROR {type(exc).__name__}: {exc}")
                return 1
            print(f"[{round_}] {tool}: {json.dumps(resp, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
