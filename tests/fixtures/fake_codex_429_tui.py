#!/usr/bin/env python3
"""Interactive Codex-like pane used by isolated recovery acceptance tests."""

from __future__ import annotations

import itertools


def main() -> None:
    request_ids = itertools.count(1)
    print("• Synthetic Codex 429 recovery fixture ready.", flush=True)
    while True:
        try:
            message = input("› ").strip()
        except EOFError:
            return
        if message == "fail429":
            request_id = next(request_ids)
            print(
                "■ exceeded retry limit, last status: 429 Too Many Requests, request id:\n"
                f"req_fixture_{request_id}",
                flush=True,
            )
        elif message == "继续":
            print("• Recovery successful: resumed after the synthetic 429.", flush=True)
        elif message:
            print(f"• Echo: {message}", flush=True)


if __name__ == "__main__":
    main()
