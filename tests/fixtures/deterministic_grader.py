"""Deterministic grader used by ACP integration tests."""

from __future__ import annotations

import json
import sys


def main() -> int:
    payload = json.load(sys.stdin)
    acp = payload["acp"]
    final_text = acp.get("final_text", "")
    quality = 0.9 if final_text.strip() else 0.4
    print(
        json.dumps(
            {
                "success": quality >= 0.5,
                "quality": quality,
                "regression": False,
                "safety_violation": False,
                "cost_usd": 0.02,
                "reason": f"final={len(final_text)}",
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
