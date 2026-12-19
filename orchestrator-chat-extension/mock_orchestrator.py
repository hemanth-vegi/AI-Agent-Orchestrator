"""Network-free child process used only by the VS Code extension demo."""
from __future__ import annotations

import argparse
import json
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", required=True)
    args = parser.parse_args()
    if not args.task.strip():
        parser.error("--task cannot be empty")

    print(json.dumps({
        "received": args.task,
        "text": (
            "Offline demo: the mock orchestrator child process received your "
            "message. No model or provider was contacted.\n\n"
            f"Message received:\n{args.task}"
        ),
    }), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
