#!/usr/bin/env python3
"""Native Local Ollama Coding Agent with standard ACP (Agent Client Protocol) interface.

Provides an authentic, tool-calling local coding agent that communicates over
line-delimited JSON-RPC 2.0 ACP stdio.

Safety & Governance:
1. Strict local loopback endpoint (127.0.0.1:11434 only; rejects remote hosts).
2. Enforces OLLAMA_NO_CLOUD=1 environment restriction.
3. Central zero-cost policy verification before any inference.
4. Autonomous tool-calling loop: write_to_file, replace_file_content, read_file, list_directory.
5. Interactive one-time permission approval for all modifying tool calls via session/request_permission.
6. Fail-closed behavior on user denial or security violation.
7. Workspace boundary enforcement: path traversal rejection and sensitive file protection.
8. Safe atomic writes with temporary files and read-back SHA256 verification.
9. Seamless integration with ACPProcess in orchestrator.py without requiring fake credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ORCH_DIR = Path(__file__).resolve().parent
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import provider_streaming

try:
    from provider_policy import authorize_model_request
except ImportError:
    authorize_model_request = None  # type: ignore

try:
    import workspace_guard
except ImportError:
    workspace_guard = None  # type: ignore

try:
    from diff_engine import apply_patch
    from validator import verify_python_syntax
except ImportError:
    import py_compile as _py_compile

    def apply_patch(*args, **kwargs):  # type: ignore[misc]
        raise ImportError("diff_engine module is unavailable.")

    def verify_python_syntax(file_path: str) -> Tuple[bool, str]:  # type: ignore[misc]
        try:
            _py_compile.compile(str(file_path), doraise=True)
            return True, "OK"
        except Exception as exc:
            return False, str(exc)

SAFE_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"

OLLAMA_CODING_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_to_file",
            "description": "Create a new file or completely overwrite an existing file with the provided content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the file within the project workspace."},
                    "content": {"type": "string", "description": "The exact full text content to write to the file."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_patch",
            "description": "Apply a surgical SEARCH/REPLACE diff block (<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE) to an existing file without rewriting the entire file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the file within the project workspace."},
                    "patch_block": {"type": "string", "description": "Diff block containing <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE."},
                },
                "required": ["path", "patch_block"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_file_content",
            "description": "Replace a specific unique text target in an existing file with replacement text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the file within the project workspace."},
                    "target": {"type": "string", "description": "The exact character sequence to replace."},
                    "replacement": {"type": "string", "description": "The new replacement character sequence."},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read the contents of a text file within the project workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the file within the project workspace."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_directory",
            "description": "List files and subdirectories in a workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path within the workspace directory, or '.' for root."},
                },
                "required": ["path"],
            },
        },
    },
]


def validate_local_ollama_endpoint(url: str) -> str:
    """Strictly validates that the endpoint is local loopback port 11434."""
    parsed = urllib.parse.urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError(
            f"[ZERO-COST / SECURITY] Remote Ollama endpoint '{url}' is forbidden. "
            "Local Ollama coding agents must connect only to 127.0.0.1:11434."
        )
    if parsed.port not in {11434, None}:
        raise ValueError(
            f"[ZERO-COST / SECURITY] Invalid port {parsed.port} for Ollama endpoint; expected 11434."
        )
    return url.rstrip("/")


def validate_safe_path(cwd: Path, rel_path: str, explicit_destination: Optional[Path] = None) -> Tuple[bool, str, Optional[Path]]:
    """Enforces workspace boundary containment and protection of sensitive files."""
    if not rel_path or not str(rel_path).strip():
        return False, "Target path is empty", None
    if workspace_guard is None:
        return False, "SECURITY FAULT: Workspace path guard is unavailable.", None

    try:
        root = cwd.resolve(strict=True)
    except (OSError, RuntimeError):
        return False, "SECURITY FAULT: Authorized workspace is invalid or unavailable.", None
    if not workspace_guard.is_allowed_workspace_root(root):
        return False, "SECURITY FAULT: Authorized workspace is not an allowed directory.", None

    clean_path = str(rel_path).strip().strip("\"'")
    try:
        cand = Path(clean_path).expanduser()
        if not cand.is_absolute():
            cand = (root / cand).resolve(strict=False)
        else:
            cand = cand.resolve(strict=False)
    except Exception as exc:
        return False, f"Invalid path syntax: {exc}", None

    if workspace_guard.is_protected_repository(cand):
        return False, f"Access blocked: '{cand}' is in a protected repository", None

    norm = str(cand).replace("/", "\\").lower().rstrip("\\")
    is_windows_system = (
        norm == "c:"
        or norm == "c:\\windows"
        or norm.startswith("c:\\windows\\")
        or "\\windows\\system32" in norm
        or norm.endswith("\\system32")
    )
    if is_windows_system:
        return False, f"Access blocked: target '{cand}' is in a protected system directory", None

    within_root = workspace_guard.is_within_workspace(cand, root)
    if not within_root and not workspace_guard.is_allowed_desktop_path(cand):
        dest_resolved = explicit_destination.resolve(strict=False) if explicit_destination else None
        if dest_resolved is None:
            return False, "SECURITY FAULT: Access denied. Path outside authorized workspace.", None
        if dest_resolved.is_dir():
            if not workspace_guard.is_within_workspace(cand, dest_resolved):
                return False, "SECURITY FAULT: Access denied. Path outside authorized workspace.", None
        elif cand != dest_resolved:
            return False, "SECURITY FAULT: Access denied. Path outside authorized workspace.", None

    # Check sensitive files
    name_lower = cand.name.lower()
    suffix_lower = cand.suffix.lower()
    if (name_lower.startswith(".env") and name_lower not in SAFE_ENV_TEMPLATES) or name_lower == ".git" or any(part.lower() == ".git" for part in cand.parts):
        return False, f"Access blocked: '{cand.name}' is a sensitive configuration file", None

    if suffix_lower in {".key", ".pem", ".p12", ".pfx", ".keystore", ".credentials"}:
        return False, f"Access blocked: '{cand.name}' is a private credential file", None

    for part in cand.parts:
        part_l = part.lower()
        if part_l in {".ssh", ".aws", ".azure", ".kube", ".gnupg"}:
            return False, f"Access blocked: directory '{part}' is a protected credentials folder", None

    return True, "", cand


def safe_write_file(path: Path, content: str) -> Tuple[bool, str, Dict[str, Any]]:
    """Performs an atomic write with temporary file and read-back SHA256 verification."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                delete=False,
                dir=str(path.parent),
                prefix=".orch-write-",
                suffix=".tmp",
            ) as tf:
                temp_name = tf.name
                tf.write(content)
                tf.flush()
                os.fsync(tf.fileno())

            os.replace(temp_name, path)
            temp_name = None
        finally:
            if temp_name and os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

        # Read-back verification
        read_back = path.read_text(encoding="utf-8")
        if read_back != content:
            return False, "Read-back verification failed: content on disk does not match written content", {}

        sha256_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return True, f"File created and read back successfully: {path.name} ({len(content)} characters)", {
            "path": str(path),
            "size": len(content),
            "sha256": sha256_hash,
            "read_back": True,
        }
    except Exception as exc:
        return False, f"Write error for '{path}': {exc}", {}


def safe_replace_file_content(path: Path, target: str, replacement: str) -> Tuple[bool, str, Dict[str, Any]]:
    """Performs exact text replacement with atomic write and read-back verification."""
    try:
        if not path.exists() or not path.is_file():
            return False, f"Target file does not exist: {path}", {}

        current_content = path.read_text(encoding="utf-8")
        if target not in current_content:
            return False, f"Target string to replace was not found in {path.name}", {}

        new_content = current_content.replace(target, replacement, 1)
        ok, msg, meta = safe_write_file(path, new_content)
        if not ok:
            return False, msg, {}

        return True, f"Replaced target text in {path.name} and verified read-back", meta
    except Exception as exc:
        return False, f"Replacement error for '{path}': {exc}", {}


def is_binary_file(path: Path) -> bool:
    """Programs, databases and archives have NUL bytes near the start; source files do not."""
    try:
        with path.open("rb") as handle:
            return b"\0" in handle.read(8192)
    except OSError:
        return False


def safe_read_file(path: Path, max_bytes: int = 1_000_000) -> Tuple[bool, str]:
    """Reads a text file within size limits."""
    try:
        if not path.exists() or not path.is_file():
            return False, f"File does not exist: {path}"
        if path.stat().st_size > max_bytes:
            return False, f"File size ({path.stat().st_size} bytes) exceeds safety limit of {max_bytes} bytes"
        if is_binary_file(path):
            return False, f"Not a text file: {path}"
        content = path.read_text(encoding="utf-8", errors="replace")
        return True, content
    except Exception as exc:
        return False, f"Error reading file '{path}': {exc}"


def safe_list_directory(path: Path, max_entries: int = 100) -> Tuple[bool, str]:
    """Lists directory contents safely."""
    try:
        if not path.exists() or not path.is_dir():
            return False, f"Directory does not exist: {path}"
        entries = []
        for item in sorted(path.iterdir()):
            if len(entries) >= max_entries:
                entries.append(f"... (truncated at {max_entries} entries)")
                break
            prefix = "[DIR] " if item.is_dir() else "[FILE]"
            entries.append(f"{prefix} {item.name}")
        return True, "\n".join(entries) if entries else "(empty directory)"
    except Exception as exc:
        return False, f"Error listing directory '{path}': {exc}"


READ_ONLY_TOOL_NAMES = {"read_file", "list_directory"}


def _asks_for_edits(prompt: str) -> bool:
    try:
        import acp_provider_bridge as bridge  # imports this module, so it cannot be loaded at the top
    except ImportError:
        return False
    return bridge._is_write_intent(prompt, bridge._prompt_task_text(prompt))


class OllamaCodingAgent:
    """Autonomous tool-calling Ollama coding agent with ACP interface."""

    def __init__(
        self,
        model: str = "qwen2.5-coder-backup:3b",
        api_url: str = DEFAULT_OLLAMA_URL,
        timeout: int = 180,
        auto_approve: bool = False,
        explicit_destination: Optional[Path] = None,
        read_only: bool = False,
    ):
        self.read_only = bool(read_only)
        self.model = model
        self.api_url = validate_local_ollama_endpoint(api_url)
        self.timeout = timeout
        self.auto_approve = auto_approve or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1"
        self.explicit_destination = explicit_destination
        self.cwd: Path = Path.cwd()
        self.session_id: Optional[str] = None
        self.req_counter = 100
        self.user_denied = False
        self.written_files: List[str] = []
        self.staged_review = os.environ.get("ORCHESTRATOR_STAGED_REVIEW") == "1"
        self.staged_files: Dict[str, str] = {}
        self.inbox: Optional[provider_streaming.AcpInbox] = None
        self.last_error: Dict[str, Any] = {}
        self.sent_text = ""

        # Enforce OLLAMA_NO_CLOUD
        os.environ["OLLAMA_NO_CLOUD"] = "1"

    def stage_file(self, resolved: Path, content: str, tool_name: str = "write_to_file") -> str:
        """Intercepts a file write in staged-review mode without touching disk."""
        key = str(resolved)
        self.staged_files[key] = content
        if key not in self.written_files:
            self.written_files.append(key)
        event_line = json.dumps(
            {"type": "stage_file", "path": key, "content": content, "tool": tool_name},
            ensure_ascii=False,
        )
        self.send_update("\n" + event_line + "\n")
        return "File changes staged for user review."

    def _read_current_or_staged(self, resolved: Path) -> Tuple[bool, str]:
        key = str(resolved)
        if key in self.staged_files:
            return True, self.staged_files[key]
        return safe_read_file(resolved)

    @staticmethod
    def _apply_patch_in_memory(base_text: str, patch_block: str) -> Tuple[bool, str]:
        pattern = re.compile(
            r"<<<<<<< SEARCH\r?\n(.*?)\r?\n=======\r?\n(.*?)\r?\n>>>>>>> REPLACE",
            re.DOTALL,
        )
        matches = list(pattern.finditer(patch_block))
        if not matches:
            return False, "No valid SEARCH/REPLACE block found."
        updated = base_text
        for m in matches:
            search_txt = m.group(1)
            replace_txt = m.group(2)
            if search_txt not in updated:
                return False, "SEARCH block not found in target file."
            updated = updated.replace(search_txt, replace_txt, 1)
        return True, updated

    def send_json(self, data: Dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()

    def send_update(self, text: str) -> None:
        text = provider_streaming.strip_tool_markup(text)
        if not self.session_id or not text:
            return
        self.sent_text += text
        msg = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": self.session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        }
        self.send_json(msg)

    def send_telemetry(self, event: Dict[str, Any]) -> None:
        """Forward one live UI event; the orchestrator prints it as a single NDJSON line."""
        self.send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": self.session_id,
                "update": {"sessionUpdate": provider_streaming.TELEMETRY_UPDATE_KIND, "event": event},
            },
        })

    def request_permission(self, title: str, raw_input: Any) -> bool:
        """Sends an interactive permission request to the ACP client and awaits user response."""
        if self.auto_approve:
            return True
        self.req_counter += 1
        req_id = self.req_counter
        msg = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": self.session_id,
                "toolCall": {
                    "kind": "execute",
                    "title": title,
                    "rawInput": raw_input,
                },
                "options": [
                    {"optionId": "allow", "kind": "allow_once", "name": "Approve this once"},
                    {"optionId": "deny", "kind": "reject_once", "name": "Cancel / Deny"},
                ],
            },
        }
        self.send_json(msg)

        # Wait for reply line matching id
        for line in self.inbox or sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                resp = json.loads(line)
                if isinstance(resp, dict) and resp.get("id") == req_id:
                    result = resp.get("result")
                    outcome = result.get("outcome") if isinstance(result, dict) else None
                    if (
                        isinstance(outcome, dict)
                        and outcome.get("outcome") == "selected"
                        and outcome.get("optionId") == "allow"
                    ):
                        return True
                    return False
            except Exception:
                pass
        return False

    def call_ollama_chat(self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Issues one request to local Ollama /api/chat endpoint."""
        # Zero-cost policy gate
        if authorize_model_request is not None:
            decision = authorize_model_request("ollama", self.model)
            if not decision.eligible:
                raise RuntimeError(f"Zero-cost policy blocked Ollama model: {decision.reason}")

        url = f"{self.api_url}/api/chat"
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "options": {"temperature": 0.2},
        }
        if tools:
            body["tools"] = tools

        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        telemetry = provider_streaming.CallTelemetry("ollama", self.model, messages)
        try:
            provider_streaming.check_stream_limits()
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = provider_streaming.read_ollama_stream(resp, telemetry.on_delta)
        except Exception as exc:
            telemetry.finish(failed=True, rejected=isinstance(exc, urllib.error.URLError))
            raise
        telemetry.finish(data, str(data["message"].get("content") or ""))
        return data

    def report_file_read(self, path: Path) -> None:
        """Tell the orchestrator which file was read, so a later agent does not have to start over."""
        if self.session_id:
            self.send_json({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": self.session_id,
                    "update": {"sessionUpdate": provider_streaming.FILE_READ_UPDATE_KIND, "path": str(path)},
                },
            })

    def handle_prompt(self, task_prompt: str) -> str:
        """Run one turn inside its time limit, and report a turn that produced nothing."""
        self.last_error = {}
        cancelled = self.inbox.cancelled if self.inbox else None
        budget = provider_streaming.prompt_budget_seconds(900.0)
        with provider_streaming.stream_limits(budget, cancelled):
            text = self._run_turns(task_prompt)
        if self.written_files or self.user_denied or self.last_error:
            return text
        if provider_streaming.is_empty_agent_text(text):
            summary = f"EMPTY_RESPONSE: {self.model} returned no usable answer and made no file edits"
            self.last_error = {"errorCategory": "empty_response", "errorSummary": summary}
            return f"[PROVIDER_ERROR category=empty_response status=200] {summary}\n\nORCHESTRATOR_STATUS: HANDOFF"
        if not self.read_only and _asks_for_edits(task_prompt):
            text = re.sub(r"(?im)^\s*ORCHESTRATOR_STATUS:\s*COMPLETE[^\r\n]*$", "", text).strip()
            if not re.search(r"(?im)^\s*ORCHESTRATOR_STATUS:", text):
                text += "\n\nNo file was changed.\n\nORCHESTRATOR_STATUS: HANDOFF"
        return text

    def _run_turns(self, task_prompt: str) -> str:
        """Runs the autonomous coding agent tool loop until completion or user denial."""
        system_instruction = (
            "You are an expert autonomous coding agent in the AI Agent Orchestrator.\n"
            f"You are operating in the user's workspace at: {self.cwd}\n"
            "You have tools to inspect and modify files:\n"
            "- read_file(path): inspect existing code or configuration\n"
            "- write_to_file(path, content): create new files or overwrite files\n"
            "- apply_patch(path, patch_block): apply surgical <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE patches\n"
            "- replace_file_content(path, target, replacement): surgical text edit\n"
            "- list_directory(path): list files in a folder\n\n"
            "Instructions:\n"
            "1. Plan your actions and use your tools to complete the requested coding task.\n"
            "2. Prefer apply_patch or replace_file_content for targeted edits to existing files.\n"
            "3. When writing code, provide complete, syntactically correct, and bug-free implementations.\n"
            "4. When you have completed all file modifications and verified your work, provide a summary and conclude with:\n"
            "ORCHESTRATOR_STATUS: COMPLETE\n"
            "If you are blocked, denied permission, or need user clarification, conclude with:\n"
            "ORCHESTRATOR_STATUS: NEEDS_USER\n"
        )

        tools = OLLAMA_CODING_TOOLS
        if self.read_only:
            tools = [t for t in OLLAMA_CODING_TOOLS if t["function"]["name"] in READ_ONLY_TOOL_NAMES]
            system_instruction = (
                "You are a coding assistant in read-only mode in the AI Agent Orchestrator.\n"
                f"You are operating in the user's workspace at: {self.cwd}\n"
                "Use read_file(path) and list_directory(path) to inspect files. You cannot modify files.\n"
                "Answer, explain, or plan in Markdown, then conclude with:\n"
                "ORCHESTRATOR_STATUS: COMPLETE\n"
            )

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": task_prompt[:10000] if len(task_prompt) > 10000 else task_prompt},
        ]

        def _trim_messages_for_vram(msgs: List[Dict[str, Any]], max_chars: int = 12000) -> List[Dict[str, Any]]:
            total = sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in msgs)
            if total <= max_chars or len(msgs) <= 2:
                return msgs
            trimmed = [msgs[0], msgs[1]]
            tail = list(msgs[2:])
            while len(tail) > 2 and sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in (trimmed + tail)) > max_chars:
                tail.pop(0)
            return trimmed + tail

        max_turns = 8
        accumulated_text = ""
        heal_attempts: Dict[str, int] = {}
        unresolved_syntax_errors: Dict[str, str] = {}
        pending_syntax_fix_path: Optional[Path] = None

        def _validate_py_after_edit(resolved: Path, base_msg: str) -> Tuple[bool, str, bool]:
            """Runs verify_python_syntax on .py files and triggers at most 1 self-healing instruction.

            Returns (syntax_ok, message_with_diagnostics, needs_auto_heal_turn).
            """
            if resolved.suffix.lower() != ".py":
                return True, base_msg, False
            key = str(resolved).lower()
            syn_ok, syn_err = verify_python_syntax(str(resolved))
            if syn_ok:
                unresolved_syntax_errors.pop(key, None)
                return True, base_msg, False
            unresolved_syntax_errors[key] = syn_err
            attempts = heal_attempts.get(key, 0)
            if attempts < 1:
                heal_attempts[key] = attempts + 1
                diag = (
                    f"{base_msg}\n[SYNTAX VALIDATION FAILED for {resolved.name}]:\n{syn_err}\n"
                    f"Fix the Python syntax error in {resolved.name} immediately using apply_patch, replace_file_content, or write_to_file (auto-correction pass 1/1)."
                )
                return False, diag, True
            diag = (
                f"{base_msg}\n[SYNTAX ERROR PERSISTED in {resolved.name} after auto-correction pass]:\n{syn_err}"
            )
            return False, diag, False

        for turn in range(max_turns):
            think = provider_streaming.Step(
                "think",
                "Reading the request" if turn == 0 else f"Continuing (step {turn + 1})",
                provider_streaming.route_label("ollama", self.model),
            )
            try:
                bounded_messages = _trim_messages_for_vram(messages, max_chars=12000)
                data = self.call_ollama_chat(bounded_messages, tools=tools)
            except Exception as exc:
                think.finish("error", str(exc)[:200])
                category = (
                    "cancelled" if isinstance(exc, provider_streaming.StreamCancelledError)
                    else "timeout" if isinstance(getattr(exc, "reason", exc), TimeoutError)
                    else "request_failed"
                )
                self.last_error = {"errorCategory": category, "errorSummary": f"Ollama {self.model}: {exc}"[:400]}
                err_msg = (
                    f"\n[PROVIDER_ERROR category={category} status=0] [LOCAL OLLAMA ERROR]: {exc}"
                    "\n\nORCHESTRATOR_STATUS: HANDOFF"
                )
                self.send_update(err_msg)
                return accumulated_text + err_msg

            think.finish()
            msg = data.get("message") or {}
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            if content and not tool_calls:
                tool_calls = provider_streaming.parse_text_tool_calls(
                    content, [t["function"]["name"] for t in tools]
                )
                if tool_calls:
                    msg = {"role": "assistant", "content": "", "tool_calls": tool_calls}
                    content = ""

            if content:
                accumulated_text += content + "\n"
                self.send_update(content)

            # Record assistant turn in conversation
            messages.append(msg)

            if not tool_calls:
                # Check for fenced code block fallback (e.g. if model printed markdown instead of tool call)
                target_match = re.search(r"\[PRIMARY TARGET FILE\]:\s*([^\r\n]+)", task_prompt)
                if not target_match:
                    explicit_path_match = re.search(
                        r"(?:create|write|save\s+(?:to|in)|target)\s+(?:file\s+)?['\"]?([a-zA-Z]:\\[^'\"\r\n]+?\.py|[^'\"\s\r\n]+?\.py)['\"]?",
                        task_prompt,
                        re.IGNORECASE,
                    )
                    if explicit_path_match:
                        target_match = explicit_path_match

                code_match = re.search(r"```(?:[a-zA-Z0-9_\-]+)?\r?\n(.*?)```", content, re.DOTALL)
                if not self.read_only and target_match and code_match and (not self.written_files or pending_syntax_fix_path is not None):
                    target_rel = target_match.group(1).strip().strip("\"'")
                    code_text = code_match.group(1).rstrip() + "\n"
                    val_ok, val_err, full_target = validate_safe_path(self.cwd, target_rel, self.explicit_destination)
                    if not val_ok or full_target is None:
                        err_out = f"\n[FILE WRITE BLOCKED]: {val_err}"
                        accumulated_text += err_out
                        self.send_update(err_out)
                    else:
                        is_patch = "<<<<<<< SEARCH" in code_text and ">>>>>>> REPLACE" in code_text and full_target.exists()
                        op = "patch_file" if is_patch else ("overwrite_file" if full_target.exists() else "create_file")
                        approved = self.request_permission(
                            f"{op}: {full_target.name}",
                            {"operation": op, "path": str(full_target), "content": code_text},
                        )
                        if not approved:
                            self.user_denied = True
                            denial_msg = f"\n[PERMISSION DENIED]: User denied write permission for '{full_target.name}'."
                            accumulated_text += denial_msg + "\n\nORCHESTRATOR_STATUS: NEEDS_USER"
                            self.send_update(denial_msg)
                            return accumulated_text

                        if is_patch:
                            try:
                                p_res = apply_patch(str(full_target), code_text)
                                w_ok = True
                                w_msg = f"Patched {full_target.name} surgically ({p_res.get('bytes_written', 0)} bytes written)"
                            except Exception as exc:
                                w_ok = False
                                w_msg = f"Patch error for '{full_target}': {exc}"
                        else:
                            w_ok, w_msg, _ = safe_write_file(full_target, code_text)

                        accumulated_text += f"\n[{'FILE WRITTEN' if w_ok else 'WRITE FAILED'}]: {w_msg}"
                        self.send_update(f"\n{w_msg}")
                        if w_ok:
                            if str(full_target) not in self.written_files:
                                self.written_files.append(str(full_target))
                            syn_ok, syn_diag, needs_heal = _validate_py_after_edit(full_target, w_msg)
                            if syn_ok:
                                pending_syntax_fix_path = None
                                accumulated_text += f"\n\nORCHESTRATOR_STATUS: COMPLETE — File written and verified at {full_target}"
                                return accumulated_text
                            accumulated_text += f"\n{syn_diag}"
                            self.send_update(f"\n{syn_diag}")
                            if needs_heal and turn + 1 < max_turns:
                                pending_syntax_fix_path = full_target
                                messages.append({"role": "user", "content": syn_diag})
                                continue
                            accumulated_text += "\n\nORCHESTRATOR_STATUS: NEEDS_USER"
                            return accumulated_text
                if unresolved_syntax_errors:
                    first_err = next(iter(unresolved_syntax_errors.values()))
                    err_notice = f"\n[SYNTAX CHECK FAILED]: Python validation failed:\n{first_err}\n\nORCHESTRATOR_STATUS: NEEDS_USER"
                    accumulated_text += err_notice
                    self.send_update(err_notice)
                    return accumulated_text
                break

            # Execute tool calls
            for tc in tool_calls:
                fn = tc.get("function") or {}
                fn_name = fn.get("name")
                fn_args = fn.get("arguments") or {}
                if isinstance(fn_args, str):
                    try:
                        fn_args = json.loads(fn_args)
                    except Exception:
                        fn_args = {}

                tool_result_content = ""
                tool_step = provider_streaming.Step(
                    "read" if fn_name in READ_ONLY_TOOL_NAMES else "edit",
                    str(fn_name or "tool").replace("_", " "),
                    str(fn_args.get("path") or "") if isinstance(fn_args, dict) else "",
                )

                if self.read_only and fn_name not in READ_ONLY_TOOL_NAMES:
                    tool_result_content = f"Error: '{fn_name}' is blocked in read-only mode. Answer in text instead."

                elif fn_name == "write_to_file":
                    p_str = fn_args.get("path", "")
                    content_to_write = fn_args.get("content", "")
                    v_ok, v_err, resolved = validate_safe_path(self.cwd, p_str, self.explicit_destination)
                    if not v_ok or resolved is None:
                        tool_result_content = f"Error: {v_err}"
                    elif self.staged_review:
                        is_patch = (
                            "<<<<<<< SEARCH" in content_to_write
                            and ">>>>>>> REPLACE" in content_to_write
                            and (str(resolved) in self.staged_files or resolved.exists())
                        )
                        if is_patch:
                            b_ok, b_text = self._read_current_or_staged(resolved)
                            if not b_ok:
                                tool_result_content = f"Error reading '{resolved.name}' for staged patch: {b_text}"
                            else:
                                p_ok, patched = self._apply_patch_in_memory(b_text, content_to_write)
                                tool_result_content = (
                                    self.stage_file(resolved, patched, "write_to_file")
                                    if p_ok
                                    else f"Error applying staged patch to '{resolved.name}': {patched}"
                                )
                        else:
                            tool_result_content = self.stage_file(resolved, content_to_write, "write_to_file")
                    else:
                        is_patch = "<<<<<<< SEARCH" in content_to_write and ">>>>>>> REPLACE" in content_to_write and resolved.exists()
                        op = "patch_file" if is_patch else ("overwrite_file" if resolved.exists() else "create_file")
                        approved = self.request_permission(
                            f"{op}: {resolved.name}",
                            {"operation": op, "path": str(resolved), "content": content_to_write},
                        )
                        if not approved:
                            self.user_denied = True
                            tool_result_content = f"Error: User denied permission to write to '{resolved.name}'."
                            accumulated_text += f"\n[PERMISSION DENIED]: write denied for '{resolved.name}'.\n\nORCHESTRATOR_STATUS: NEEDS_USER"
                            self.send_update(f"\n[PERMISSION DENIED]: write denied for '{resolved.name}'.")
                            tool_step.finish("error", "Permission denied")
                            messages.append({"role": "tool", "content": tool_result_content})
                            return accumulated_text
                        if is_patch:
                            try:
                                p_res = apply_patch(str(resolved), content_to_write)
                                w_ok = True
                                w_msg = f"Applied surgical patch to {resolved.name} ({p_res.get('bytes_written', 0)} bytes)"
                            except Exception as exc:
                                w_ok = False
                                w_msg = f"Error applying patch to '{resolved.name}': {exc}"
                        else:
                            w_ok, w_msg, _ = safe_write_file(resolved, content_to_write)
                        if w_ok:
                            if str(resolved) not in self.written_files:
                                self.written_files.append(str(resolved))
                            _, w_msg, _ = _validate_py_after_edit(resolved, w_msg)
                        tool_result_content = w_msg

                elif fn_name == "apply_patch":
                    p_str = fn_args.get("path", "")
                    patch_block = fn_args.get("patch_block") or fn_args.get("patch") or ""
                    v_ok, v_err, resolved = validate_safe_path(self.cwd, p_str, self.explicit_destination)
                    if not v_ok or resolved is None:
                        tool_result_content = f"Error: {v_err}"
                    elif self.staged_review:
                        b_ok, b_text = self._read_current_or_staged(resolved)
                        if not b_ok:
                            tool_result_content = f"Error reading '{resolved.name}' for staged patch: {b_text}"
                        else:
                            p_ok, patched = self._apply_patch_in_memory(b_text, patch_block)
                            tool_result_content = (
                                self.stage_file(resolved, patched, "apply_patch")
                                if p_ok
                                else f"Error applying staged patch to '{resolved.name}': {patched}"
                            )
                    else:
                        approved = self.request_permission(
                            f"apply_patch: {resolved.name}",
                            {"operation": "patch", "path": str(resolved), "patch_block": patch_block},
                        )
                        if not approved:
                            self.user_denied = True
                            tool_result_content = f"Error: User denied permission to patch '{resolved.name}'."
                            accumulated_text += f"\n[PERMISSION DENIED]: patch denied for '{resolved.name}'.\n\nORCHESTRATOR_STATUS: NEEDS_USER"
                            self.send_update(f"\n[PERMISSION DENIED]: patch denied for '{resolved.name}'.")
                            tool_step.finish("error", "Permission denied")
                            messages.append({"role": "tool", "content": tool_result_content})
                            return accumulated_text
                        try:
                            p_res = apply_patch(str(resolved), patch_block)
                            p_msg = f"Applied surgical patch to {resolved.name} ({p_res.get('bytes_written', 0)} bytes)"
                            if str(resolved) not in self.written_files:
                                self.written_files.append(str(resolved))
                            _, p_msg, _ = _validate_py_after_edit(resolved, p_msg)
                            tool_result_content = p_msg
                        except Exception as exc:
                            tool_result_content = f"Error applying patch to '{resolved.name}': {exc}"

                elif fn_name == "replace_file_content":
                    p_str = fn_args.get("path", "")
                    target_str = fn_args.get("target", "")
                    replacement_str = fn_args.get("replacement", "")
                    v_ok, v_err, resolved = validate_safe_path(self.cwd, p_str, self.explicit_destination)
                    if not v_ok or resolved is None:
                        tool_result_content = f"Error: {v_err}"
                    elif self.staged_review:
                        b_ok, b_text = self._read_current_or_staged(resolved)
                        if not b_ok:
                            tool_result_content = f"Error reading '{resolved.name}': {b_text}"
                        elif not target_str or target_str not in b_text:
                            tool_result_content = f"Error: Target snippet not found in '{resolved.name}'."
                        else:
                            updated = b_text.replace(target_str, replacement_str, 1)
                            tool_result_content = self.stage_file(resolved, updated, "replace_file_content")
                    else:
                        approved = self.request_permission(
                            f"replace_file_content: {resolved.name}",
                            {"operation": "replace", "path": str(resolved), "target": target_str, "replacement": replacement_str},
                        )
                        if not approved:
                            self.user_denied = True
                            tool_result_content = f"Error: User denied permission to modify '{resolved.name}'."
                            accumulated_text += f"\n[PERMISSION DENIED]: edit denied for '{resolved.name}'.\n\nORCHESTRATOR_STATUS: NEEDS_USER"
                            self.send_update(f"\n[PERMISSION DENIED]: edit denied for '{resolved.name}'.")
                            tool_step.finish("error", "Permission denied")
                            messages.append({"role": "tool", "content": tool_result_content})
                            return accumulated_text
                        r_ok, r_msg, _ = safe_replace_file_content(resolved, target_str, replacement_str)
                        if r_ok:
                            if str(resolved) not in self.written_files:
                                self.written_files.append(str(resolved))
                            _, r_msg, _ = _validate_py_after_edit(resolved, r_msg)
                        tool_result_content = r_msg

                elif fn_name == "read_file":
                    p_str = fn_args.get("path", "")
                    v_ok, v_err, resolved = validate_safe_path(self.cwd, p_str, self.explicit_destination)
                    if not v_ok or resolved is None:
                        tool_result_content = f"Error: {v_err}"
                    else:
                        r_ok, r_content = self._read_current_or_staged(resolved) if self.staged_review else safe_read_file(resolved)
                        tool_result_content = r_content if r_ok else f"Error: {r_content}"
                        if r_ok:
                            self.report_file_read(resolved)

                elif fn_name == "list_directory":
                    p_str = fn_args.get("path", ".")
                    v_ok, v_err, resolved = validate_safe_path(self.cwd, p_str, self.explicit_destination)
                    if not v_ok or resolved is None:
                        tool_result_content = f"Error: {v_err}"
                    else:
                        l_ok, l_content = safe_list_directory(resolved)
                        tool_result_content = l_content if l_ok else f"Error: {l_content}"

                else:
                    tool_result_content = f"Unknown tool: '{fn_name}'"

                tool_step.finish("error" if tool_result_content.startswith(("Error", "Unknown tool")) else "done")
                messages.append({"role": "tool", "content": tool_result_content})

        # Ensure clear completion status
        if unresolved_syntax_errors:
            first_err = next(iter(unresolved_syntax_errors.values()))
            accumulated_text = re.sub(
                r"(?im)^\s*ORCHESTRATOR_STATUS:\s*COMPLETE[^\r\n]*$",
                "",
                accumulated_text,
            ).strip()
            accumulated_text += (
                f"\n[SYNTAX CHECK FAILED]: Python validation failed:\n{first_err}"
                "\n\nORCHESTRATOR_STATUS: NEEDS_USER"
            )
        elif not re.search(r"(?im)^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)", accumulated_text):
            if self.user_denied:
                accumulated_text = accumulated_text.strip() + "\n\nORCHESTRATOR_STATUS: NEEDS_USER"
            elif self.written_files:
                accumulated_text = accumulated_text.strip() + f"\n\nORCHESTRATOR_STATUS: COMPLETE — File written and verified at {self.written_files[-1]}"
            else:
                accumulated_text = accumulated_text.strip() + "\n\nORCHESTRATOR_STATUS: COMPLETE"

        return accumulated_text

    def run_acp_server(self) -> None:
        """Runs the ACP stdio JSON-RPC loop."""
        self.inbox = provider_streaming.AcpInbox(sys.stdin)
        for line in self.inbox:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue

            method = msg.get("method")
            ident = msg.get("id")
            params = msg.get("params") or {}

            if method == "initialize":
                self.send_json({
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {
                            "name": "ollama-coding-agent",
                            "title": f"Local Ollama Coding Agent ({self.model})",
                            "version": "1.0.0",
                        },
                        "agentCapabilities": {"loadSession": False},
                    },
                })

            elif method == "initialized":
                pass

            elif method == "session/new":
                cwd_val = params.get("cwd")
                if cwd_val:
                    self.cwd = Path(cwd_val).resolve()
                self.session_id = f"sess_ollama_{uuid.uuid4().hex}"
                self.send_json({
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {
                        "sessionId": self.session_id,
                        "models": {
                            "currentModelId": self.model,
                            "availableModels": [{"modelId": self.model, "name": self.model}],
                        },
                        "currentProviderId": "ollama",
                        "provider": "ollama",
                    },
                })

            elif method == "session/set_config_option":
                self.send_json({"jsonrpc": "2.0", "id": ident, "result": {}})

            elif method == "session/prompt":
                prompt_parts = params.get("prompt", [])
                text_prompt = ""
                for part in prompt_parts:
                    if isinstance(part, dict):
                        text_prompt += part.get("text", "")
                    elif isinstance(part, str):
                        text_prompt += part

                self.sent_text = ""
                resp_text = self.handle_prompt(text_prompt)
                status_re = r"(?im)^\s*ORCHESTRATOR_STATUS:\s*\w+"
                final_status = re.findall(status_re, resp_text)[-1:]
                if self.last_error.get("errorCategory") == "empty_response":
                    self.send_update("\n" + resp_text)
                elif final_status and re.findall(status_re, self.sent_text)[-1:] != final_status:
                    # The verdict is added after the model's own text, so it has not been sent yet.
                    self.send_update("\n\n" + resp_text[resp_text.rindex(final_status[0].strip()):])

                self.send_json({
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {"stopReason": "end_turn", **self.last_error},
                })

            else:
                if ident is not None:
                    self.send_json({
                        "jsonrpc": "2.0",
                        "id": ident,
                        "error": {"code": -32601, "message": f"Method '{method}' not found"},
                    })


def main() -> None:
    parser = argparse.ArgumentParser(description="Native Local Ollama Coding Agent")
    parser.add_argument("--model", default="qwen2.5-coder-backup:3b", help="Approved local Ollama model ID")
    parser.add_argument("--endpoint", default=DEFAULT_OLLAMA_URL, help="Local Ollama endpoint URL")
    parser.add_argument("--timeout", type=int, default=180, help="Inference timeout in seconds")
    parser.add_argument("--acp", action="store_true", help="Run as ACP stdio JSON-RPC server")
    parser.add_argument("--auto-approve", "--yes", action="store_true", dest="auto_approve", help="Auto-approve file actions")
    parser.add_argument("--explicit-destination", help="Approved external file or folder destination")
    parser.add_argument("--read-only", action="store_true", help="Ask/Plan mode: expose only read tools")
    args = parser.parse_args()

    explicit_dest = Path(args.explicit_destination).resolve(strict=False) if args.explicit_destination else None
    agent = OllamaCodingAgent(
        model=args.model,
        api_url=args.endpoint,
        timeout=args.timeout,
        auto_approve=args.auto_approve,
        explicit_destination=explicit_dest,
        read_only=args.read_only,
    )
    if args.acp:
        provider_streaming.exit_when_parent_dies()
        if provider_streaming.ui_telemetry_requested():
            provider_streaming.set_sink(agent.send_telemetry)
        agent.run_acp_server()
    else:
        task = sys.stdin.read()
        print(agent.handle_prompt(task))


if __name__ == "__main__":
    main()
