#!/usr/bin/env python3
"""Small shell-facing entry point for canonical EBill URL policy."""

from __future__ import annotations

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from moss.providers import EBILL, ModelProtocol


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: ebill_provider.py openai-root|anthropic-root|models-url <base-url>", file=sys.stderr)
        return 2
    operation, base_url = argv
    if operation == "openai-root":
        print(EBILL.openai_api_root(base_url))
    elif operation == "anthropic-root":
        print(EBILL.anthropic_api_root(base_url))
    elif operation == "models-url":
        print(EBILL.api_url(base_url, ModelProtocol.OPENAI_RESPONSES, "models"))
    else:
        print(f"unsupported operation: {operation}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
