"""Deterministic built-in local worker used by the controlled executor."""

from __future__ import annotations

from hashlib import sha256
import json
import sys


MAX_INPUT_BYTES = 1_000_000


def main() -> int:
    payload = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(payload) > MAX_INPUT_BYTES:
        print(json.dumps({"error": "input_limit_exceeded"}, sort_keys=True))
        return 2
    result = {
        "input_bytes": len(payload),
        "prompt_sha256": sha256(payload).hexdigest(),
        "status": "processed-locally",
    }
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
