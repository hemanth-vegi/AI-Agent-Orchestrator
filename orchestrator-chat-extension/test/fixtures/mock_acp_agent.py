"""Network-free ACP fixture used by the extension/orchestrator integration tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def send(value: dict) -> None:
    print(json.dumps(value), flush=True)


def send_text(session_id: str, text: str, request_id: int) -> None:
    send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    })
    send({
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {"stopReason": "end_turn"},
    })


def main() -> int:
    mode, capture_path = sys.argv[1:3]
    pending_prompt_id = None
    session_id = "offline-extension-session"
    workspace = Path.cwd()
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "offline-extension-fixture", "version": "1"},
                    "agentCapabilities": {},
                },
            })
        elif method == "session/new":
            workspace = Path((message.get("params") or {}).get("cwd") or workspace)
            send({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"sessionId": session_id},
            })
        elif method == "session/prompt":
            params = message.get("params") or {}
            prompt = "\n".join(
                str(part.get("text", ""))
                for part in params.get("prompt", [])
                if isinstance(part, dict)
            )
            Path(capture_path).write_text(prompt, encoding="utf-8")
            pending_prompt_id = request_id

            if mode == "handoff":
                send_text(
                    session_id,
                    "OFFLINE_HANDOFF_PROGRESS\nORCHESTRATOR_STATUS: HANDOFF",
                    request_id,
                )
            elif mode in {"complete", "edit"}:
                if mode == "edit":
                    (workspace / "offline_edit.txt").write_text("edited\n", encoding="utf-8")
                send_text(
                    session_id,
                    "OFFLINE_AGENT_COMPLETE\nORCHESTRATOR_STATUS: COMPLETE",
                    request_id,
                )
            else:
                command = (
                    "git reset --hard"
                    if mode == "safety_block"
                    else "python safe_check.py"
                )
                send({
                    "jsonrpc": "2.0",
                    "id": 9001,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "options": [
                            {"name": "Allow once", "kind": "allow_once", "optionId": "allow-once"},
                            {"name": "Deny once", "kind": "reject_once", "optionId": "deny-once"},
                        ],
                        "toolCall": {
                            "title": "Run Command",
                            "kind": "execute",
                            "rawInput": {"command": command},
                        },
                    },
                })
        elif request_id == 9001 and pending_prompt_id is not None:
            outcome = (message.get("result") or {}).get("outcome") or {}
            if mode == "approval":
                text = "OFFLINE_AGENT_APPROVED\nORCHESTRATOR_STATUS: COMPLETE"
            elif mode == "safety_block":
                text = "OFFLINE_SAFETY_BLOCKED\nORCHESTRATOR_STATUS: COMPLETE"
            else:
                text = "OFFLINE_AGENT_DENIED\nORCHESTRATOR_STATUS: COMPLETE"
            if outcome.get("optionId") == "allow-once":
                text = "OFFLINE_AGENT_APPROVED\nORCHESTRATOR_STATUS: COMPLETE"
            send_text(session_id, text, pending_prompt_id)
            pending_prompt_id = None
        elif method == "initialized":
            continue

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
