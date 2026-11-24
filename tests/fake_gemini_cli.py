"""Offline process fixture that emulates the bounded Gemini CLI contract."""

from __future__ import annotations

import json
import os
import sys
import time


def main() -> int:
    behavior = sys.argv[1]
    version = sys.argv[2]
    if "--version" in sys.argv[3:]:
        print(version)
        return 0

    prompt = sys.stdin.buffer.read()
    if behavior == "timeout":
        time.sleep(5)
        return 0
    if behavior == "output-limit":
        sys.stdout.write("x" * 100_000)
        return 0
    if behavior == "failure":
        sys.stderr.write("private-provider-error: do-not-persist")
        return 7
    if behavior == "provider-error":
        print(
            json.dumps(
                {
                    "error": {"message": "private remote rejection"},
                    "stats": {"input_tokens": 12, "output_tokens": 0},
                }
            )
        )
        return 0
    if behavior == "environment":
        response = json.dumps(sorted(os.environ))
        stats: object = {}
    elif behavior == "no-usage":
        response = "response without usage"
        stats = {}
    else:
        response = "private fake response"
        stats = {
            "models": {
                "gemini-fake": {
                    "tokens": {
                        "prompt": 120,
                        "candidates": 40,
                        "thoughts": 5,
                        "cached": 10,
                        "total": 175,
                    }
                }
            }
        }
    print(
        json.dumps(
            {
                "response": response,
                "stats": stats,
                "received_bytes": len(prompt),
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
