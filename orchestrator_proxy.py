#!/usr/bin/env python3
"""OpenAI-compatible HTTP proxy for the AI Agent Orchestrator.

Integrates with Continue (and any OpenAI-compatible client) as a local model.
Tool-free Continue Chat requests use the approved local Ollama model with progressive
OpenAI-compatible SSE streaming; tool-enabled requests retain the orchestrator pipeline.
Also provides threaded request handling, clean connection closure, keep-alive heartbeats,
accurate agent status reporting, and dynamic workspace/file destination tracking.
"""
from __future__ import annotations

import http.server
import json
import os
import queue
import re
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

ORCH_DIR = Path(__file__).resolve().parent
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

ORCH_SCRIPT = ORCH_DIR / "orchestrator.py"
STATE_FILE = ORCH_DIR / "state" / "latest.json"


def clear_stale_safety_guard_state(state_path: Optional[Path] = None) -> bool:
    """Clear a prior STOPPED_BY_SAFETY_GUARD status when a new user prompt starts."""
    path = state_path if state_path is not None else STATE_FILE
    try:
        if not path.exists():
            return False
        prev_st = json.loads(path.read_text(encoding="utf-8-sig"))
        if (
            isinstance(prev_st, dict)
            and str(prev_st.get("status", "")).lower() == "stopped_by_safety_guard"
        ):
            prev_st["status"] = "idle"
            prev_st.pop("error", None)
            prev_st.pop("active_agent", None)
            path.write_text(json.dumps(prev_st, indent=2), encoding="utf-8")
            return True
    except Exception:
        pass
    return False
CONFIG_FILE = ORCH_DIR / "config.json"
LOG_DIR = ORCH_DIR / "logs"
PROXY_LOG_FILE = LOG_DIR / "proxy.log"
_PROXY_LOG_LOCK = threading.Lock()
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))


def _attempt_answer(attempt: Dict[str, Any]) -> str:
    """What the agent said, without provider error banners: an old failure is not an answer."""
    text = re.sub(r"(?m)^.*\[PROVIDER_ERROR\b[^\r\n]*\r?\n?", "", str(attempt.get("response") or ""))
    return "" if not re.sub(r"(?im)^\s*ORCHESTRATOR_STATUS:.*$", "", text).strip() else text.strip()


def _log_proxy_error(context: str, exc: Optional[BaseException] = None) -> None:
    """Append proxy errors with tracebacks to logs/proxy.log without raising."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"[{ts}] [ERROR] {context}"]
    if exc is not None:
        lines[0] += f": {exc}"
        tb = traceback.format_exc().strip()
        if tb and tb != "NoneType: None":
            lines.append(tb)
    entry = "\n".join(lines) + "\n"
    try:
        with _PROXY_LOG_LOCK:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with PROXY_LOG_FILE.open("a", encoding="utf-8", errors="replace") as fh:
                fh.write(entry)
    except Exception:
        pass
    try:
        sys.stderr.write(entry)
        sys.stderr.flush()
    except Exception:
        pass

try:
    import agent_health
except ImportError:
    agent_health = None

try:
    import target_resolver
except ImportError:
    target_resolver = None

try:
    import safety_guard
except ImportError:
    safety_guard = None

try:
    import provider_policy
except ImportError:
    provider_policy = None

try:
    import orchestrator_runtime
except ImportError:
    orchestrator_runtime = None

_CIRCUIT_STORE = (
    orchestrator_runtime.CircuitBreakerStore(ORCH_DIR / "state" / "circuit_breakers.json")
    if orchestrator_runtime is not None
    else None
)


def _extract_message_text(content: Any) -> str:
    """Normalize OpenAI message content (str or content-part list) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                txt = part.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return " ".join(parts)
    return str(content or "")


def _extract_conversation_history(
    messages: Optional[List[Dict[str, Any]]],
    latest_user_prompt: str = "",
) -> List[Dict[str, str]]:
    """Forward full prior user/assistant turns into orchestrator task payloads."""
    if not isinstance(messages, list) or not messages:
        return []
    normalized: List[Dict[str, str]] = []
    for item in messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", "")).strip().lower()
        if role not in {"user", "assistant"}:
            continue
        text = _extract_message_text(item.get("content", "")).strip()
        if text:
            normalized.append({"role": role, "content": text})
    # Drop only the trailing duplicate matching the current effective user prompt.
    latest_norm = str(latest_user_prompt or "").strip()
    if normalized and latest_norm and normalized[-1]["role"] == "user" and normalized[-1]["content"] == latest_norm:
        normalized = normalized[:-1]
    return normalized


def build_relay_messages(base_msgs: List[Dict[str, Any]], partial: str) -> List[Dict[str, Any]]:
    """Build continuation messages without double-injecting guarded_partial."""
    if not partial:
        return list(base_msgs)
    system_msgs = [m for m in base_msgs if m.get("role") == "system"]
    non_system_msgs = [m for m in base_msgs if m.get("role") != "system"]
    sys_chars = sum(len(str(m.get("content", ""))) for m in system_msgs)
    non_sys_chars = sum(len(str(m.get("content", ""))) for m in non_system_msgs)
    remaining_budget = max(2000, 11000 - sys_chars - non_sys_chars)
    guarded_partial = apply_context_window_guard(
        " " * (sys_chars + non_sys_chars),
        partial,
        max_chars=12000,
        keep_partial_chars=min(4000, remaining_budget),
    )
    continuation_prompt = (
        "IMPORTANT: The previous model ran out of tokens mid-generation. "
        "The final assistant message contains the exact partial response already sent to the user. "
        "Continue generating seamlessly from the exact character/line where it stopped. "
        "Do NOT repeat the partial response or add introductory text."
    )
    return system_msgs + [
        {"role": "system", "content": continuation_prompt}
    ] + non_system_msgs + [
        {"role": "assistant", "content": guarded_partial}
    ]


def apply_context_window_guard(
    prompt_or_instruction: str,
    partial_output: str,
    max_chars: int = 12000,
    keep_partial_chars: int = 4000,
) -> str:
    """Guard for local Ollama 3B models on 4GB VRAM GPU.
    If prompt + partial exceeds max_chars (12,000), keep the task instructions
    and the last keep_partial_chars (4,000) of partial output.
    """
    if len(prompt_or_instruction) + len(partial_output) <= max_chars:
        return partial_output
    if len(partial_output) > keep_partial_chars:
        return partial_output[-keep_partial_chars:]
    return partial_output


def load_env() -> None:
    """Ensure .env is loaded into process environment."""
    if agent_health:
        agent_health.load_orchestrator_env(ORCH_DIR)
    else:
        env_file = ORCH_DIR / ".env"
        if env_file.exists():
            try:
                for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                    line = line.replace("\r", "").strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.replace("\r", "").strip()
                        v = v.replace("\r", "").strip().strip('"').strip("'").strip()
                        if k and not os.environ.get(k):
                            os.environ[k] = v
            except Exception:
                pass
    for key_name in (
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "NVIDIA_API_KEY",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_API_KEY",
        "CLOUDFLARE_ACCOUNT_ID",
        "ZAI_API_KEY",
        "GLM_API_KEY",
        "COHERE_API_KEY",
    ):
        val = os.environ.get(key_name)
        if val:
            os.environ[key_name] = str(val).replace("\r", "").strip().strip('"').strip("'").strip()


load_env()


def get_config() -> Dict[str, Any]:
    for candidate in (CONFIG_FILE, CONFIG_FILE.with_name("config.json.bak")):
        try:
            if candidate.exists():
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}


def _extract_core_user_utterance(prompt: str) -> str:
    """Strip IDE context wrappers/fences to inspect the actual user utterance."""
    stripped = re.sub(r"```.*?```", " ", prompt, flags=re.DOTALL)
    stripped = re.sub(r"<[a-zA-Z0-9_\-:]+[^>]*>.*?</[a-zA-Z0-9_\-:]+>", " ", stripped, flags=re.DOTALL)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in stripped.splitlines()]
    non_empty = [ln for ln in lines if ln]
    return "\n".join(non_empty) if non_empty else prompt.strip()


def is_conversational_or_fast_path(prompt: str) -> bool:
    """Return True if prompt is an ultra-short greeting or trivial non-coding chat."""
    core = _extract_core_user_utterance(prompt)
    p = core.lower()
    if not p:
        return True
    greetings = {
        "hi", "hello", "hey", "howdy", "sup", "yo", "good morning", "good afternoon",
        "good evening", "test", "ping", "help", "who are you", "what are you",
        "what can you do", "thanks", "thank you"
    }
    if p.rstrip("!.?, ") in greetings:
        return True
    if is_substantive_coding_prompt(prompt):
        return False
    last_line = next((ln.strip().lower().rstrip("!.?, ") for ln in reversed(core.splitlines()) if ln.strip()), "")
    if last_line in greetings:
        return True
    if re.match(r"^(?:hi|hello|hey|howdy|greetings|yo)\b[^\w]*", p):
        return True
    return len(p.split()) <= 16


def is_substantive_coding_prompt(prompt: str) -> bool:
    """Return True for coding, debugging, refactoring, architecture, or file-edit tasks."""
    if not prompt or not prompt.strip():
        return False
    raw = str(prompt)
    core = _extract_core_user_utterance(raw)
    p = core.lower()
    if p.rstrip("!.?, ") in {
        "hi", "hello", "hey", "howdy", "sup", "yo", "ping", "test",
        "thanks", "thank you", "good morning", "good afternoon", "good evening",
    }:
        return False

    # Fenced code blocks or XML context attachments with coding text
    if re.search(r"```[a-zA-Z0-9_+#.-]*\s*\n.+?```", raw, flags=re.DOTALL):
        return True

    # File extensions or code tokens
    if re.search(
        r"\b[a-zA-Z0-9_\-]+\.(?:py|js|ts|tsx|jsx|json|yaml|yml|html|css|sql|go|rs|java|cpp|c|h|ps1|sh)\b",
        raw,
        flags=re.IGNORECASE,
    ):
        return True

    coding_keywords = (
        r"\b(create|write|implement|edit|modify|update|fix|bug|debug|traceback|"
        r"stack\s*trace|exception|refactor|architect|architecture|design|schema|"
        r"pipeline|database|endpoint|api|algorithm|optimize|performance|review|"
        r"pytest|unittest|unit\s+test|function|class|module|script|patch|rewrite|"
        r"build|compile|lint|syntax|import|async|await|thread|process|proxy|"
        r"save\s+to|save\s+in|generate\s+file|make\s+a\s+file|execute)\b"
    )
    if re.search(coding_keywords, p, flags=re.IGNORECASE):
        return True

    if re.search(r"\b(def\s+\w+|class\s+\w+|import\s+\w+|from\s+\w+\s+import|SELECT\s+\*|function\s+\w+)\b", core):
        return True

    return False


_PROJECT_ROOT_MARKERS = (".git", "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "pom.xml", ".sln")


def _is_safe_workspace_dir(cand: Path) -> bool:
    """Ensure detected workspace candidate is an existing directory and not blacklisted."""
    try:
        resolved = cand.resolve(strict=False)
        if not resolved.exists() or not resolved.is_dir():
            return False
        norm = str(resolved).replace("/", "\\").lower().rstrip("\\")
        if len(resolved.parts) <= 1 or norm in {"c:", "c:\\windows"}:
            return False
        if norm.startswith("c:\\windows\\"):
            return False
        if target_resolver is not None and target_resolver.is_blacklisted_directory(resolved):
            return False
        home_norm = str(Path.home().resolve()).replace("/", "\\").lower().rstrip("\\")
        if norm == home_norm:
            return False
        for blocked_sub in ("\\.continue", "\\.cline", "\\appdata"):
            if blocked_sub in norm:
                return False
        return True
    except Exception:
        return False


def _infer_project_root_from_path(raw_path: str) -> Optional[Path]:
    """Resolve a file or directory path into a safe project workspace root."""
    cleaned = str(raw_path or "").strip().strip("\"'`<>(),;")
    cleaned = re.sub(r"[\"'`<>(),;:\]\}\.\?!]+$", "", cleaned)
    if cleaned.lower().endswith("'s"):
        cleaned = cleaned[:-2]
    cleaned = cleaned.rstrip("\\/")
    if len(cleaned) == 2 and cleaned[1] == ":":
        cleaned += "\\"
    if not cleaned:
        return None
    try:
        cand = Path(os.path.expandvars(os.path.expanduser(cleaned))).resolve(strict=False)
    except Exception:
        return None

    start_dir: Optional[Path] = None
    probe = cand
    for _ in range(6):
        if probe.exists():
            start_dir = probe if probe.is_dir() else probe.parent
            break
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    if start_dir is None:
        return None

    if not _is_safe_workspace_dir(start_dir):
        return None

    # Walk up at most 4 levels looking for a repository/project marker
    cur = start_dir
    for _ in range(4):
        if any((cur / marker).exists() for marker in _PROJECT_ROOT_MARKERS):
            if _is_safe_workspace_dir(cur):
                return cur
            break
        parent = cur.parent
        if parent == cur or not _is_safe_workspace_dir(parent):
            break
        cur = parent
    return start_dir


def detect_workspace_from_messages(messages: Any, cfg: Optional[Dict[str, Any]] = None) -> Path:
    """Inspect incoming system/user messages for IDE file paths or workspace roots."""
    cfg_data = cfg if isinstance(cfg, dict) else get_config()
    fallback = Path(cfg_data.get("project_path", "C:\\Users\\heman\\AI-Agent-Workspace")).resolve(strict=False)

    if not isinstance(messages, list):
        return fallback

    texts: List[str] = []
    for m in reversed(messages):
        if not isinstance(m, dict):
            continue
        content = m.get("content", "")
        if isinstance(content, str) and content.strip():
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])

    combined = "\n".join(texts)
    if not combined:
        return fallback

    # 1. Explicit workspace/project/cwd hints in system or user context blocks
    ws_patterns = (
        r"(?:workspace(?:\s+root)?|project(?:\s+root|\s+dir|\s+path)?|working\s+directory|cwd)\s*[:=]\s*(?:'([a-zA-Z]:[\\/][^'\r\n]+)'|\"([a-zA-Z]:[\\/][^\"\r\n]+)\"|([a-zA-Z]:[\\/][^\s'\"\r\n<>,;]+))",
        r"<(?:open-file|file|context|workspace)[^>]*\b(?:path|uri|fsPath|root)=['\"]([^'\"]+)['\"]",
    )
    for pat in ws_patterns:
        for match in re.finditer(pat, combined, flags=re.IGNORECASE):
            raw_cand = next((g for g in match.groups() if g), "")
            inferred = _infer_project_root_from_path(raw_cand)
            if inferred is not None:
                return inferred

    # 2. General Windows paths mentioned in messages (newest first)
    win_path_pat = re.compile(r"([a-zA-Z]:(?:\\|/)[^\s'\"<>|*?\r\n]+)")
    for text_block in texts:
        for match in win_path_pat.finditer(text_block):
            inferred = _infer_project_root_from_path(match.group(1))
            if inferred is not None:
                return inferred

    return fallback


def detect_active_file_from_messages(messages: Any) -> Optional[Dict[str, Any]]:
    """Inspect incoming IDE messages for currently open/active editor file or Untitled buffer."""
    if not isinstance(messages, list):
        return None
    texts: List[str] = []
    for m in reversed(messages):
        if not isinstance(m, dict):
            continue
        content = m.get("content", "")
        if isinstance(content, str) and content.strip():
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
    for text in texts:
        m_open = re.search(
            r"<(?:open-file|active-file|current-file)[^>]*\b(?:path|uri|fsPath)=['\"]([^'\"]+)['\"]",
            text,
            flags=re.IGNORECASE,
        )
        if m_open:
            raw = m_open.group(1).strip()
            if raw.lower().startswith("untitled:") or raw.lower().startswith("untitled"):
                name = raw.split(":", 1)[-1] or "Untitled-1"
                return {"isUntitled": True, "name": name, "uri": f"untitled:{name}"}
            try:
                p = Path(raw).resolve(strict=False)
                return {"fsPath": str(p), "path": str(p), "name": p.name, "isUntitled": False}
            except Exception:
                pass
        m_ws_file = re.search(
            r"(?:active\s+(?:workspace|file)|current\s+file)\s*[:=]\s*(?:'([a-zA-Z]:[\\/][^'\r\n]+)'|\"([a-zA-Z]:[\\/][^\"\r\n]+)\"|([a-zA-Z]:[\\/][^\s'\"\r\n<>,;]+))",
            text,
            flags=re.IGNORECASE,
        )
        if m_ws_file:
            try:
                raw_ws_file = next((g for g in m_ws_file.groups() if g), "").strip().rstrip(".,;:")
                p = Path(raw_ws_file).resolve(strict=False)
                if p.exists() and p.is_file():
                    return {"fsPath": str(p), "path": str(p), "name": p.name, "isUntitled": False}
            except Exception:
                pass
        m_u = re.search(r"\b(Untitled-\d+)\b", text)
        if m_u:
            uname = m_u.group(1)
            return {"isUntitled": True, "name": uname, "uri": f"untitled:{uname}"}
    return None


def format_saved_target_file_status(state_data: Dict[str, Any]) -> str:
    """Describe the target only when a matching read-back proof was saved."""
    target_file = state_data.get("target_file")
    if not target_file:
        return ""
    attempts = state_data.get("attempts", [])
    verification = next(
        (
            attempt.get("file_verification")
            for attempt in reversed(attempts)
            if isinstance(attempt, dict)
            and isinstance(attempt.get("file_verification"), dict)
            and attempt["file_verification"].get("path") == str(target_file)
        ),
        None,
    )
    if (
        isinstance(verification, dict)
        and verification.get("verified") is True
        and verification.get("read_back") is True
    ):
        action = str(verification.get("status", "changed")).capitalize()
        digest = verification.get("sha256") or "hash unavailable"
        return (
            f"- **Target File ({action} and read back):** `{target_file}` "
            f"({verification.get('size', 0)} bytes; SHA-256 `{digest}`)"
        )
    reason = (
        verification.get("error")
        if isinstance(verification, dict)
        else "No matching content-change verification was recorded."
    )
    return f"- **Target File (not verified):** `{target_file}` — {reason}"


class OrchestratorProxyHandler(http.server.BaseHTTPRequestHandler):
    def _reset_request_state(self) -> None:
        self._sse_headers_sent = False
        self._response_headers_sent = False
        self._active_model_name = "auto-failover-orchestrator"
        self._completion_format = False

    def _graceful_close(self) -> None:
        try:
            self.wfile.flush()
        except Exception:
            pass
        self.close_connection = True

    protocol_version = "HTTP/1.1"

    def handle(self) -> None:
        self._reset_request_state()
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
        except Exception as exc:
            _log_proxy_error("Unhandled connection error in handle()", exc)
            self.close_connection = True

    def _send_sse_headers(self) -> None:
        if getattr(self, "_sse_headers_sent", False) or getattr(self, "_response_headers_sent", False):
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self._sse_headers_sent = True
        self._response_headers_sent = True

    def _write_sse_chunk(
        self,
        model_name: str,
        content_or_delta: Any,
        finish_reason: Optional[str] = None,
        chunk_id: Optional[str] = None,
        completion_format: bool = False,
    ) -> None:
        if completion_format:
            choice = {
                "index": 0,
                "text": content_or_delta if isinstance(content_or_delta, str) else "",
                "logprobs": None,
                "finish_reason": finish_reason,
            }
            object_type = "text_completion"
            default_id = "cmpl-done" if finish_reason == "stop" else f"cmpl-{uuid.uuid4().hex[:8]}"
        else:
            choice = {
                "index": 0,
                "delta": content_or_delta if isinstance(content_or_delta, dict) else {},
                "finish_reason": finish_reason,
            }
            object_type = "chat.completion.chunk"
            default_id = "chatcmpl-done" if finish_reason == "stop" else f"chatcmpl-{uuid.uuid4().hex[:8]}"
        chunk = {
            "id": chunk_id or default_id,
            "object": object_type,
            "created": int(time.time()),
            "model": model_name,
            "choices": [choice],
        }
        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _write_sse_done(self, model_name: str, completion_format: bool = False) -> None:
        self._write_sse_chunk(
            model_name,
            "" if completion_format else {},
            finish_reason="stop",
            chunk_id="cmpl-done" if completion_format else "chatcmpl-done",
            completion_format=completion_format,
        )
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self._graceful_close()

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self._response_headers_sent = True
        self.wfile.write(raw)
        self._graceful_close()

    def do_OPTIONS(self) -> None:
        self._reset_request_state()
        try:
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self._response_headers_sent = True
        except Exception as exc:
            _log_proxy_error("Error in do_OPTIONS", exc)
        finally:
            self.close_connection = True

    def do_HEAD(self) -> None:
        self._reset_request_state()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self._response_headers_sent = True
        except Exception as exc:
            _log_proxy_error("Error in do_HEAD", exc)
        finally:
            self.close_connection = True

    def do_GET(self) -> None:
        self._reset_request_state()
        try:
            path = self.path.split("?", 1)[0].rstrip("/")
            if path in ("/v1/models", "/models"):
                models_data = [
                    {"id": "auto-failover", "object": "model", "owned_by": "local-orchestrator"},
                    {"id": "cascade-cloud", "object": "model", "owned_by": "local-orchestrator"},
                    {"id": "local-fast", "object": "model", "owned_by": "ollama"},
                    {"id": "orchestrator", "object": "model", "owned_by": "local-orchestrator"},
                    {"id": "orchestrator-fast", "object": "model", "owned_by": "ollama"},
                    {"id": "auto-failover-orchestrator", "object": "model", "owned_by": "local-orchestrator"},
                    {"id": "Auto-Failover Orchestrator (10-Model Cascade)", "object": "model", "owned_by": "local-orchestrator"},
                    {"id": "qwen2.5-coder-backup:3b", "object": "model", "owned_by": "ollama"},
                    {"id": "qwen2.5:3b", "object": "model", "owned_by": "ollama"},
                    {"id": "vega:latest", "object": "model", "owned_by": "ollama"},
                ]
                self._send_json({"object": "list", "data": models_data})
            elif path in ("/health", "/v1/health", "/healthz"):
                self._send_json({
                    "status": "ok",
                    "service": "AI-Agent-Orchestrator Proxy",
                    "port": PORT,
                })
            elif path in ("/v1/test-models", "/test-models"):
                import acp_provider_bridge  # type: ignore
                rows = acp_provider_bridge.test_all_models()
                self._send_json({
                    "status": "ok",
                    "stages": rows,
                    "table": acp_provider_bridge.format_test_all_models_table(rows),
                })
            elif path in ("/v1/status", "/status"):
                if agent_health:
                    host = agent_health.get_ide_host_status()
                    agents = agent_health.get_orchestrator_agents_health()
                    timeline = agent_health.get_timeline_data()
                    report = agent_health.format_full_health_report(host=host, orch=agents, timeline=timeline)
                    self._send_json({
                        "status": "ok",
                        "report": report,
                        "host": host,
                        "agents": agents,
                        "timeline": timeline,
                    })
                else:
                    self._send_json({"status": "ok", "service": "AI-Agent-Orchestrator Proxy"})
            else:
                self._send_json({
                    "status": "ok",
                    "service": "AI-Agent-Orchestrator Right-Sidebar Chat Proxy",
                    "port": PORT,
                    "endpoints": ["/v1/models", "/v1/chat/completions", "/v1/completions", "/v1/test-models", "/v1/status", "/health"]
                })
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
        except Exception as exc:
            _log_proxy_error(f"Proxy GET error on {self.path}", exc)
            try:
                if not getattr(self, "_response_headers_sent", False):
                    self._send_openai_error(f"Proxy GET error: {exc}", 500, "proxy_internal_error")
                else:
                    self.close_connection = True
            except Exception:
                self.close_connection = True

    def do_POST(self) -> None:
        self._reset_request_state()
        try:
            endpoint = self.path.split("?", 1)[0].rstrip("/")
            is_chat_endpoint = endpoint == "/v1/chat/completions"
            is_legacy_completion_endpoint = endpoint == "/v1/completions"
            if not (is_chat_endpoint or is_legacy_completion_endpoint):
                self._send_json({"error": "Endpoint not found"}, 404)
                return

            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                self._send_json({"error": "Invalid Content-Length header"}, 400)
                return
            if length < 0:
                self._send_json({"error": "Negative Content-Length header"}, 400)
                return

            body: Dict[str, Any] = {}
            if length > 0:
                try:
                    raw_body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(raw_body, dict):
                        self._send_json({"error": "JSON payload must be an object"}, 400)
                        return
                    body = raw_body
                except Exception as exc:
                    self._send_json({"error": f"Invalid JSON payload: {exc}"}, 400)
                    return

            self._active_model_name = str(body.get("model") or "auto-failover-orchestrator")
            self._completion_format = is_legacy_completion_endpoint
            stream = bool(body.get("stream", True))
            if stream:
                self._send_sse_headers()

            # Continue's Edit role can use the legacy OpenAI Completions endpoint.
            # It is a text-only generation request: no tools are accepted or executed.
            if is_legacy_completion_endpoint:
                prompt = body.get("prompt")
                if isinstance(prompt, str):
                    prompt_text = prompt
                elif isinstance(prompt, list) and len(prompt) == 1 and isinstance(prompt[0], str):
                    # Accept a one-item legacy prompt batch, which is equivalent to
                    # the single-prompt form used by Continue Edit.
                    prompt_text = prompt[0]
                else:
                    self._send_openai_error(
                        "The legacy Completions request must contain a string prompt.",
                        400,
                        "invalid_completion_prompt",
                    )
                    return
                if not prompt_text.strip():
                    self._send_openai_error("The legacy Completions prompt is empty.", 400, "empty_completion_prompt")
                    return
                self._handle_local_chat(
                    [{"role": "user", "content": prompt_text}],
                    stream,
                    body,
                    completion_format=True,
                )
                return

            messages = body.get("messages") or []
            if not isinstance(messages, list):
                self._send_openai_error("The 'messages' field must be a list.", 400, "invalid_messages")
                return

            # Automatically clear any prior STOPPED_BY_SAFETY_GUARD status when a new user prompt starts
            clear_stale_safety_guard_state()

            # Extract latest user message
            user_prompt = "Hello"
            for m in reversed(messages):
                if isinstance(m, dict) and m.get("role") == "user":
                    content = m.get("content", "")
                    if isinstance(content, list):
                        user_prompt = " ".join(
                            part.get("text", "") for part in content if isinstance(part, dict)
                        )
                    elif content is not None:
                        user_prompt = str(content)
                    break

            user_prompt_clean = _extract_core_user_utterance(user_prompt).lower()

            # Check for Continue Apply / Diff prompt
            if "ORIGINAL CODE:" in user_prompt and "SUGGESTED EDIT:" in user_prompt:
                self._handle_apply_prompt(user_prompt, stream)
                return

            # Check for status / diagnostics query
            if user_prompt_clean in ("status", "orchestrator status", "health", "system health", "diagnostics"):
                if agent_health:
                    report = agent_health.format_full_health_report()
                else:
                    report = "AI Agent Orchestrator proxy is active on port 8765."
                self._reply_text(report, stream)
                return

            # Check for file location query (e.g. "where the file saved")
            if any(kw in user_prompt_clean for kw in ("where the file saved", "where is the file", "where did it save", "where is math_demo", "where file", "where saved")):
                self._reply_with_saved_files_report(stream)
                return

            req_model_lower = self._active_model_name.strip().lower()
            local_only_models = {"local-fast", "orchestrator-fast", "qwen2.5-coder-backup:3b", "qwen2.5:3b", "vega:latest"}
            cascade_models = {
                "auto-failover",
                "cascade-cloud",
                "orchestrator",
                "auto-failover-orchestrator",
                "auto-failover orchestrator (10-model cascade)",
            }

            if req_model_lower in local_only_models:
                self._handle_local_chat(messages, stream, body, fast_chat=(req_model_lower == "local-fast"))
                return

            # Fast-Path Chat vs. Prioritized Cascade Routing:
            # Keep ultra-short greetings (hi, hello, ping, thanks) and trivial non-coding chat
            # on the instant local Ollama fast path (<2s), even if Continue attached tools.
            prompt_affirm = user_prompt_clean.rstrip("!.?, ")
            has_pending_resume = False
            if prompt_affirm in {"y", "yes", "approve", "continue", "proceed", "ok", "run"} and STATE_FILE.exists():
                try:
                    st_chk = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
                    if isinstance(st_chk, dict) and st_chk.get("status") == "needs_user":
                        has_pending_resume = True
                except Exception:
                    pass

            if has_pending_resume:
                self._execute_and_stream_task(user_prompt, stream, messages=messages, request_body=body)
                return

            request_tools = body.get("tools")
            has_continue_tools = isinstance(request_tools, list) and bool(request_tools)
            if is_conversational_or_fast_path(user_prompt):
                self._handle_local_chat(messages, stream, body, fast_chat=True)
                return

            # Route substantive coding, debugging, refactoring, and architecture prompts—
            # even in Continue Chat mode without tools—through the prioritized cascade when
            # requested via auto-failover or cascade-cloud (or whenever tools are present).
            if has_continue_tools or (
                req_model_lower in cascade_models and is_substantive_coding_prompt(user_prompt)
            ):
                self._execute_and_stream_task(user_prompt, stream, messages=messages, request_body=body)
                return

            # Default tool-free general Q&A fallback stays on approved local Ollama
            self._handle_local_chat(messages, stream, body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True
        except Exception as exc:
            _log_proxy_error(f"Proxy POST error on {self.path}", exc)
            try:
                model_name = getattr(self, "_active_model_name", "auto-failover-orchestrator")
                comp_fmt = bool(getattr(self, "_completion_format", False))
                if getattr(self, "_sse_headers_sent", False):
                    notice = f"⚠️ **Orchestrator Notice:** Proxy POST error: {exc}"
                    self._write_sse_chunk(
                        model_name,
                        notice if comp_fmt else {"content": notice},
                        completion_format=comp_fmt,
                    )
                    self._write_sse_done(model_name, completion_format=comp_fmt)
                elif not getattr(self, "_response_headers_sent", False):
                    self._send_openai_error(f"Proxy POST error: {exc}", 500, "proxy_internal_error", completion_format=comp_fmt)
                else:
                    self.close_connection = True
            except Exception as inner_exc:
                _log_proxy_error("Failed writing POST error fallback", inner_exc)
                self.close_connection = True

    def _send_openai_error(
        self,
        message: str,
        status: int = 502,
        code: str = "local_chat_error",
        completion_format: Optional[bool] = None,
    ) -> None:
        comp_fmt = getattr(self, "_completion_format", False) if completion_format is None else bool(completion_format)
        if getattr(self, "_sse_headers_sent", False):
            try:
                model_name = getattr(self, "_active_model_name", "auto-failover-orchestrator")
                notice = f"\n\n⚠️ **Orchestrator Error ({code}):** {message}\n"
                self._write_sse_chunk(
                    model_name,
                    notice if comp_fmt else {"content": notice},
                    completion_format=comp_fmt,
                )
                self._write_sse_done(model_name, completion_format=comp_fmt)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True
            return

        self._send_json({
            "error": {
                "message": message,
                "type": "server_error",
                "code": code,
            }
        }, status)

    def _handle_local_chat(
        self,
        messages: Any,
        stream: bool,
        request_body: Dict[str, Any],
        completion_format: bool = False,
        fast_chat: bool = False,
    ) -> None:
        """Answer tool-free or fast-path Chat / Completions requests with approved local Ollama."""
        cfg = get_config()
        settings = cfg.get("ollama", {}) if isinstance(cfg.get("ollama", {}), dict) else {}
        model = str(settings.get("model", "qwen2.5-coder-backup:3b")).strip()
        api_url = str(settings.get("api_url", "http://127.0.0.1:11434/api/chat")).strip()

        # Fail closed: local chat must use the centralized approved local-model policy.
        if provider_policy is None:
            self._send_openai_error(
                "Local Chat is blocked because the central zero-cost policy module is unavailable.",
                503,
                "zero_cost_policy_unavailable",
            )
            return

        # Local Ollama fallback order: vega:latest -> qwen2.5-coder-backup:3b -> qwen2.5:3b
        preferred_order = [model, "vega:latest", "qwen2.5-coder-backup:3b", "qwen2.5:3b"]
        raw_candidates: List[str] = []
        for cand in preferred_order:
            c = str(cand or "").strip()
            if c and c not in raw_candidates:
                raw_candidates.append(c)

        candidates: List[str] = []
        last_policy_reason = "No eligible local model configured."
        for cand in raw_candidates:
            try:
                decision = provider_policy.authorize_model_request("ollama", cand, config=cfg)
                if decision.eligible:
                    candidates.append(cand)
                else:
                    last_policy_reason = str(decision.reason)
            except Exception as exc:
                last_policy_reason = str(exc)

        if not candidates:
            self._send_openai_error(
                "Local Chat is blocked by the zero-cost policy: " + last_policy_reason,
                403,
                "model_not_eligible",
            )
            return

        # Do not allow a configuration change to redirect this local route to a
        # remote endpoint. Only the local Ollama listener is accepted.
        try:
            parsed_url = urlsplit(api_url)
            valid_local_url = (
                parsed_url.scheme == "http"
                and parsed_url.hostname in {"127.0.0.1", "localhost", "::1"}
                and parsed_url.port == 11434
                and parsed_url.path.rstrip("/") == "/api/chat"
                and not parsed_url.username
                and not parsed_url.password
            )
        except ValueError:
            valid_local_url = False
        if not valid_local_url:
            self._send_openai_error(
                "Local Chat only permits the Ollama API at http://127.0.0.1:11434/api/chat.",
                403,
                "non_local_ollama_endpoint",
            )
            return

        if not isinstance(messages, list) or not messages:
            self._send_openai_error("The Chat request did not contain any messages.", 400, "invalid_messages")
            return

        ollama_messages: List[Dict[str, Any]] = []
        for item in messages:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role", "")).strip().lower()
            if role == "developer":
                role = "system"
            if role not in {"system", "user", "assistant", "tool"}:
                continue

            content = item.get("content", "")
            if content is None:
                content = ""
            if isinstance(content, str):
                text_content = content
            elif isinstance(content, list):
                text_parts: List[str] = []
                for part in content:
                    if isinstance(part, str):
                        text_parts.append(part)
                    elif isinstance(part, dict):
                        part_type = str(part.get("type", "")).lower()
                        if "image" in part_type or "image_url" in part:
                            self._send_openai_error(
                                "The configured Qwen Coder model is text-only and cannot process image attachments.",
                                400,
                                "image_input_not_supported",
                            )
                            return
                        if part_type and part_type not in {"text", "input_text"}:
                            self._send_openai_error(
                                f"Local Chat does not support this message content type: {part_type}.",
                                400,
                                "unsupported_message_content",
                            )
                            return
                        text_value = part.get("text")
                        if isinstance(text_value, str):
                            text_parts.append(text_value)
                text_content = "\n".join(text_parts)
            else:
                text_content = str(content)

            ollama_message: Dict[str, Any] = {"role": role, "content": text_content}
            if role == "tool" and item.get("name"):
                ollama_message["name"] = str(item["name"])
            ollama_messages.append(ollama_message)

        if not ollama_messages:
            self._send_openai_error("No supported text messages were found in the Chat request.", 400, "invalid_messages")
            return

        options: Dict[str, Any] = {}
        configured_options = settings.get("options", {})
        if isinstance(configured_options, dict):
            allowed_options = {
                "temperature", "top_p", "top_k", "num_predict",
                "repeat_penalty", "stop", "seed", "num_ctx",
            }
            options.update({k: v for k, v in configured_options.items() if k in allowed_options})

        if isinstance(request_body.get("temperature"), (int, float)):
            options["temperature"] = request_body["temperature"]
        if isinstance(request_body.get("top_p"), (int, float)):
            options["top_p"] = request_body["top_p"]
        max_tokens = request_body.get("max_tokens", request_body.get("max_completion_tokens"))
        if isinstance(max_tokens, int) and max_tokens > 0:
            options["num_predict"] = max_tokens
        stop = request_body.get("stop")
        if isinstance(stop, (str, list)):
            options["stop"] = stop

        relay_settings = cfg.get("relay_settings", {})
        enable_midstream_relay = relay_settings.get("enable_midstream_relay", True)
        enable_circuit_breaker = relay_settings.get("enable_circuit_breaker", True)
        default_cooldown_seconds = relay_settings.get("default_cooldown_seconds", 180)
        show_relay_badge = relay_settings.get("show_relay_badge", True)

        if _CIRCUIT_STORE is not None and enable_circuit_breaker:
            healthy = [m for m in candidates if not _CIRCUIT_STORE.is_open("ollama", m)[0]]
            if healthy:
                candidates = healthy

        _build_relay_messages = build_relay_messages

        timeout = max(5, int(settings.get("timeout_seconds", 180)))

        if stream:
            public_model = str(request_body.get("model") or "auto-failover-orchestrator")
            self._active_model_name = public_model
            self._send_sse_headers()

            accumulated_text = ""
            models_attempted: List[str] = []
            cand_idx = 0
            client_disconnected = False
            last_error: Optional[str] = None

            while cand_idx < len(candidates):
                active_model = candidates[cand_idx]
                models_attempted.append(active_model)
                active_messages = _build_relay_messages(ollama_messages, accumulated_text)

                payload = {
                    "model": active_model,
                    "messages": active_messages,
                    "stream": True,
                }
                if options:
                    payload["options"] = options

                stream_complete = False
                stream_token_exhausted = False
                line_queue: queue.Queue[Any] = queue.Queue()

                def _open_and_stream(model_payload: Dict[str, Any] = payload) -> None:
                    try:
                        req = urllib.request.Request(
                            api_url,
                            data=json.dumps(model_payload, ensure_ascii=False).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        resp = urllib.request.urlopen(req, timeout=timeout)
                        with resp:
                            for raw_line in resp:
                                line_queue.put(raw_line)
                    except Exception as exc:
                        line_queue.put(exc)
                    finally:
                        line_queue.put(None)

                reader = threading.Thread(target=_open_and_stream, daemon=True)
                reader.start()
                attempt_failed = False

                try:
                    while True:
                        try:
                            raw_line = line_queue.get(timeout=8)
                        except queue.Empty:
                            self.wfile.write(b": keep-alive\n\n")
                            self.wfile.flush()
                            continue

                        if raw_line is None:
                            break
                        if isinstance(raw_line, Exception):
                            last_error = str(raw_line)
                            _log_proxy_error(f"Ollama stream error on model {active_model}", raw_line)
                            attempt_failed = True
                            break

                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except Exception:
                            continue
                        if record.get("error"):
                            last_error = str(record.get("error"))
                            _log_proxy_error(f"Ollama returned error payload on {active_model}: {last_error}")
                            attempt_failed = True
                            break
                        msg_chunk = record.get("message") or {}
                        token = msg_chunk.get("content")
                        if isinstance(token, str) and token:
                            accumulated_text += token
                            self._write_sse_chunk(
                                public_model,
                                token if completion_format else {"content": token},
                                completion_format=completion_format,
                            )
                        if record.get("done") is True:
                            d_reason = str(record.get("done_reason") or "").lower()
                            if d_reason in ("length", "max_tokens"):
                                stream_token_exhausted = True
                            else:
                                stream_complete = True
                            break
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    client_disconnected = True
                    break

                if client_disconnected:
                    break

                if attempt_failed:
                    if _CIRCUIT_STORE is not None and enable_circuit_breaker:
                        _CIRCUIT_STORE.record_failure(
                            "ollama",
                            active_model,
                            last_error or "stream error",
                            duration_override=float(default_cooldown_seconds),
                        )
                    if enable_midstream_relay and (cand_idx + 1 < len(candidates)):
                        cand_idx += 1
                        continue
                    break

                if stream_token_exhausted and enable_midstream_relay and (cand_idx + 1 < len(candidates)):
                    cand_idx += 1
                    continue

                if stream_complete:
                    if _CIRCUIT_STORE is not None:
                        _CIRCUIT_STORE.record_success("ollama", active_model)
                    break

                cand_idx += 1

            if not client_disconnected:
                try:
                    if not accumulated_text and last_error:
                        last_user_prompt = ""
                        for m in reversed(ollama_messages):
                            if m.get("role") == "user" and str(m.get("content") or "").strip():
                                last_user_prompt = str(m.get("content")).strip()
                                break
                        active_lower = str(getattr(self, "_active_model_name", "")).strip().lower()
                        cascade_eligible = active_lower in {
                            "auto-failover",
                            "cascade-cloud",
                            "auto-failover-orchestrator",
                            "auto-failover orchestrator (10-model cascade)",
                        }
                        if (not completion_format) and (not fast_chat) and cascade_eligible and last_user_prompt:
                            self._write_sse_chunk(
                                public_model,
                                {"content": "⚠️ Local Ollama unreachable; falling back to Orchestrator Cascade...\n\n"},
                            )
                            self._execute_and_stream_task(last_user_prompt, stream, messages=messages)
                            return

                    if not accumulated_text:
                        err_msg = (
                            f"⚠️ **Local Ollama Unavailable:** {last_error}. Verify Ollama is running on 127.0.0.1:11434."
                            if last_error
                            else "Hello! Local Orchestrator Proxy is online."
                        )
                        self._write_sse_chunk(
                            public_model,
                            err_msg if completion_format else {"content": err_msg},
                            completion_format=completion_format,
                        )
                    elif len(models_attempted) > 1 and show_relay_badge and accumulated_text:
                        first_agent = models_attempted[0]
                        final_agent = models_attempted[-1]
                        badge = f"\n\n---\n⚡ *Orchestrator Relay: Started by [{first_agent}] ➔ Completed by [{final_agent}]*"
                        self._write_sse_chunk(
                            public_model,
                            badge if completion_format else {"content": badge},
                            completion_format=completion_format,
                        )

                    self._write_sse_done(public_model, completion_format=completion_format)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    self.close_connection = True
            return

        # Non-streaming mode with mid-generation relay support
        accumulated_text = ""
        models_attempted: List[str] = []
        cand_idx = 0
        final_data: Dict[str, Any] = {}

        while cand_idx < len(candidates):
            active_model = candidates[cand_idx]
            models_attempted.append(active_model)
            active_messages = _build_relay_messages(ollama_messages, accumulated_text)

            payload = {
                "model": active_model,
                "messages": active_messages,
                "stream": False,
            }
            if options:
                payload["options"] = options

            try:
                req = urllib.request.Request(
                    api_url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                resp = urllib.request.urlopen(req, timeout=timeout)
                with resp:
                    data = json.loads(resp.read().decode("utf-8"))
                final_data = data
                answer_part = str(((data.get("message") or {}).get("content")) or "")
                accumulated_text += answer_part
                d_reason = str(data.get("done_reason") or "").lower()

                if d_reason in ("length", "max_tokens") and enable_midstream_relay and (cand_idx + 1 < len(candidates)):
                    cand_idx += 1
                    continue
                else:
                    if _CIRCUIT_STORE is not None:
                        _CIRCUIT_STORE.record_success("ollama", active_model)
                    break
            except Exception as exc:
                if _CIRCUIT_STORE is not None and enable_circuit_breaker:
                    _CIRCUIT_STORE.record_failure(
                        "ollama",
                        active_model,
                        str(exc),
                        duration_override=float(default_cooldown_seconds),
                    )
                if enable_midstream_relay and (cand_idx + 1 < len(candidates)):
                    cand_idx += 1
                    continue
                else:
                    self._send_openai_error(f"Local Ollama error: {exc}", 502, "ollama_error")
                    return

        if not accumulated_text:
            self._send_openai_error("Local Ollama returned an empty response.", 502, "empty_model_response")
            return

        if len(models_attempted) > 1 and show_relay_badge:
            first_agent = models_attempted[0]
            final_agent = models_attempted[-1]
            accumulated_text += f"\n\n---\n⚡ *Orchestrator Relay: Started by [{first_agent}] ➔ Completed by [{final_agent}]*"

        now_ts = int(time.time())
        usage = {
            "prompt_tokens": int(final_data.get("prompt_eval_count") or 0),
            "completion_tokens": int(final_data.get("eval_count") or 0),
        }
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        if completion_format:
            completion_result = {
                "id": f"cmpl-{int(time.time() * 1000)}",
                "object": "text_completion",
                "created": now_ts,
                "model": str(request_body.get("model") or "auto-failover-orchestrator"),
                "choices": [{
                    "index": 0,
                    "text": accumulated_text,
                    "logprobs": None,
                    "finish_reason": "stop",
                }],
                "usage": usage,
            }
        else:
            completion_result = {
                "id": f"chatcmpl-{int(time.time() * 1000)}",
                "object": "chat.completion",
                "created": now_ts,
                "model": str(request_body.get("model") or "auto-failover-orchestrator"),
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": accumulated_text},
                    "finish_reason": "stop",
                }],
                "usage": usage,
            }
        self._send_json(completion_result)

    def _handle_apply_prompt(self, prompt: str, stream: bool) -> None:
        """Return the already-proposed diff content without making inference calls."""
        suggested = re.search(r"SUGGESTED EDIT\s*:\s*(.*)", prompt, re.IGNORECASE | re.DOTALL)
        tail = suggested.group(1) if suggested else ""
        block = re.search(r"```[a-zA-Z0-9_+.#-]*\r?\n(.*?)```", tail, re.DOTALL)
        if not block or not block.group(1).strip():
            self._reply_text(
                "Unable to apply this edit safely: the suggested edit did not contain a non-empty code block. No provider request was made.",
                stream,
            )
            return
        self._reply_text(block.group(1).rstrip() + "\n", stream)

    def _reply_with_saved_files_report(self, stream: bool) -> None:
        """Inspects latest state to report exact location where files were saved."""
        lines = ["### 📁 Saved File & Location Report"]
        state_data: Dict[str, Any] = {}
        if STATE_FILE.exists():
            try:
                state_data = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
            except Exception:
                pass

        proj_path = state_data.get("project_path") or "C:\\Users\\heman\\AI-Agent-Workspace"
        target_file = state_data.get("target_file")
        status = state_data.get("status", "unknown")
        attempts = state_data.get("attempts", [])
        last_agent = attempts[-1].get("agent") if attempts else "none"

        lines.append(f"- **Latest Task Status:** `{status}` (Agent: `{last_agent}`)")
        lines.append(f"- **Active Working Directory:** `{proj_path}`")
        target_status = format_saved_target_file_status(state_data)
        if target_status:
            lines.append(target_status)

        # Discover recently modified files in the working directory
        p = Path(proj_path)
        if p.exists() and p.is_dir():
            recent_py = sorted(
                p.glob("*.py"),
                key=lambda f: f.stat().st_mtime,
                reverse=True
            )
            if recent_py:
                lines.append("\n**Recent Python Files in Working Directory:**")
                for rf in recent_py[:5]:
                    lines.append(f"- `{rf}` ({rf.stat().st_size} bytes, modified: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(rf.stat().st_mtime))})")

        self._reply_text("\n".join(lines), stream)

    def _reply_text(self, text: str, stream: bool) -> None:
        """Sends a text response formatted for OpenAI SSE streaming or standard JSON."""
        model_name = getattr(self, "_active_model_name", "auto-failover-orchestrator")
        if stream:
            self._send_sse_headers()
            self._write_sse_chunk(model_name, {"content": text})
            self._write_sse_done(model_name)
        else:
            self._send_json({
                "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model_name,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop"
                }]
            })

    def _execute_and_stream_task(
        self,
        user_prompt: str,
        stream: bool,
        messages: Optional[List[Dict[str, Any]]] = None,
        request_body: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Runs orchestrator.py and streams tokens/events in real time over SSE."""
        model_name = getattr(self, "_active_model_name", "auto-failover-orchestrator")
        if stream:
            self._send_sse_headers()
        try:
            cfg = get_config()
            detected_workspace = detect_workspace_from_messages(messages, cfg)
            detected_active_file = detect_active_file_from_messages(messages)
            ctx_payload: Dict[str, Any] = {}
            if detected_workspace:
                ctx_payload["projectDir"] = str(detected_workspace)
            if isinstance(request_body, dict) and isinstance(request_body.get("activeFile"), dict):
                ctx_payload["activeFile"] = request_body["activeFile"]
            elif detected_active_file:
                ctx_payload["activeFile"] = detected_active_file
            target_ctx: Dict[str, Any] = {}
            if target_resolver:
                try:
                    target_ctx = target_resolver.resolve_target_context(user_prompt, cfg, payload=ctx_payload)
                    working_dir = target_ctx["effective_working_dir"]
                    dest_summary = target_resolver.format_destination_summary(target_ctx, before_exec=True)
                    chat_mode = target_ctx["chat_mode"]
                except Exception as exc:
                    _log_proxy_error("target_resolver fallback in _execute_and_stream_task", exc)
                    working_dir = detected_workspace or Path(cfg.get("project_path", "C:\\Users\\heman\\AI-Agent-Workspace")).resolve(strict=False)
                    dest_summary = f"[TARGET WORKSPACE]: {working_dir}"
                    chat_mode = "agent"
            else:
                working_dir = detected_workspace or Path(cfg.get("project_path", "C:\\Users\\heman\\AI-Agent-Workspace")).resolve(strict=False)
                dest_summary = f"[TARGET WORKSPACE]: {working_dir}"
                chat_mode = "agent"

            if stream:
                # Immediate acknowledgment token with clean Markdown blockquote (zero triple-backtick fences)
                try:
                    self._write_sse_chunk(
                        model_name,
                        {"content": f"⚡ **Auto-Failover Orchestrator Activated**\n> **Target Resolution:** `{working_dir}`\n\n"},
                    )
                except Exception:
                    self.close_connection = True
                    return
        except Exception as exc:
            _log_proxy_error("Error preparing orchestrator task", exc)
            self._send_openai_error(f"Task initialization notice: {exc}", 500, "task_init_error")
            return

        # Prepare orchestrator execution via JSON --task-file (avoids Windows 32KB CreateProcess WinError 206)
        env = os.environ.copy()
        env["ORCHESTRATOR_AUTO_APPROVE"] = "1"
        env["ORCHESTRATOR_PROXY_MODE"] = "1"
        env["ORCHESTRATOR_AGENT_TIMEOUT"] = os.environ.get("ORCHESTRATOR_AGENT_TIMEOUT", "120")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        if agent_health:
            env.update(agent_health.load_orchestrator_env(ORCH_DIR))

        should_resume_run = False
        effective_task = user_prompt
        prompt_affirm = _extract_core_user_utterance(user_prompt).strip().lower().rstrip("!.?, ")
        if prompt_affirm in {"y", "yes", "approve", "continue", "proceed", "ok", "run"} and STATE_FILE.exists():
            try:
                prev_state = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
                if isinstance(prev_state, dict) and prev_state.get("status") == "needs_user":
                    should_resume_run = True
                    prev_proj = prev_state.get("project_path")
                    if prev_proj and Path(str(prev_proj)).is_dir():
                        working_dir = Path(str(prev_proj))
                    if prev_state.get("original_task"):
                        effective_task = str(prev_state["original_task"])
            except Exception:
                pass

        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload_path = STATE_FILE.parent / f"proxy_payload_{uuid.uuid4().hex[:8]}.json"
        payload_data: Dict[str, Any] = {
            "task": effective_task,
            "projectDir": str(working_dir),
            "chatMode": chat_mode,
            "uiMode": True,
            "autoApprove": True,
            "confirm": True,
            "conversationHistory": _extract_conversation_history(messages, latest_user_prompt=effective_task),
        }
        if "activeFile" in ctx_payload:
            payload_data["activeFile"] = ctx_payload["activeFile"]
        payload_path.write_text(json.dumps(payload_data, ensure_ascii=False), encoding="utf-8")

        cmd = [
            sys.executable,
            str(ORCH_SCRIPT),
            "--task-file", str(payload_path),
            "--project", str(working_dir),
            "--ui-mode",
            "--auto-approve",
            "--yes",
            "--confirm",
        ]
        if should_resume_run:
            cmd.append("--resume")
        if chat_mode == "ask":
            cmd.extend(["--chat-mode", "ask"])

        collected_lines: List[str] = []
        proc_pid: Optional[int] = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(ORCH_DIR),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            proc_pid = proc.pid

            out_queue: queue.Queue[Optional[str]] = queue.Queue()

            def _reader() -> None:
                if proc.stdout:
                    for line in proc.stdout:
                        if "Type APPLY to start task" in line or "Type APPLY to resume" in line:
                            if not safety_guard or not safety_guard.defer_unattended_approval(proc.stdin):
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                                break
                            continue
                        if '"type": "ui_prompt"' in line:
                            if not safety_guard or not safety_guard.defer_unattended_approval(proc.stdin):
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                                break
                            continue
                        out_queue.put(line)
                out_queue.put(None)

            t = threading.Thread(target=_reader, daemon=True)
            t.start()

            while True:
                try:
                    line = out_queue.get(timeout=4.0)
                except queue.Empty:
                    if proc.poll() is not None:
                        break
                    # Active OpenAI SSE delta heartbeat every 4s so Continue's stream timer never expires
                    if stream:
                        try:
                            self._write_sse_chunk(model_name, {"content": ""})
                        except Exception:
                            break
                    continue

                if line is None:
                    break

                collected_lines.append(line)
                clean_line = line.strip()

                # Stream structured status lines only when clean; suppress raw HTTP stack traces, @@READ, and staging noise
                if stream and clean_line:
                    # Intercept structured UI JSON from orchestrator
                    if clean_line.startswith("{") and '"type"' in clean_line:
                        try:
                            event = json.loads(clean_line)
                            ev_type = str(event.get("type") or "")
                            if ev_type in {"target_destination", "agent_progress", "target_verified", "activity_step"}:
                                # Handled cleanly in IDE activity timeline/drawer; keep chat bubble clean
                                pass
                            else:
                                summary = event.get("summary") or event.get("message")
                                if summary:
                                    clean_summary = "\n> ".join(s.strip() for s in str(summary).strip().splitlines())
                                    self._write_sse_chunk(model_name, {"content": f"> {clean_summary}\n"})
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            break
                        except Exception:
                            pass
                    elif clean_line.startswith("{") and '"tool"' in clean_line:
                        # Raw tool call JSON intercepted: do not stream to user chat
                        pass
                    elif "ORCHESTRATOR_STATUS:" in clean_line:
                        # Internal status tag intercepted: do not stream to user chat
                        pass
                    elif (
                        "@@READ:" in clean_line
                        or "@@LIST:" in clean_line
                        or clean_line.startswith("> 📝 Staged")
                        or "API HTTP Error" in clean_line
                        or "API request failed" in clean_line
                        or clean_line in {"<<<<<<< END", ">>>>>>> END"}
                    ):
                        # Internal staging / tool / HTTP noise goes to proxy log only
                        pass
                    elif any(tag in clean_line for tag in (
                        "[FILE CREATED AND READ BACK]",
                        "[FILE MODIFIED AND READ BACK]",
                    )):
                        try:
                            self._write_sse_chunk(model_name, {"content": f"> {clean_line}\n"})
                        except Exception:
                            break

            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
        except Exception as exc:
            _log_proxy_error("Orchestrator subprocess execution failed", exc)
            self._send_openai_error(f"Orchestrator launch error: {exc}", 500, "orchestrator_launch_error")
            return
        finally:
            try:
                payload_path.unlink(missing_ok=True)
            except Exception:
                pass

        # Build final summary from state/latest.json
        final_blocks: List[str] = []
        st: Dict[str, Any] = {}
        has_agent_response = False
        if STATE_FILE.exists():
            try:
                st = json.loads(STATE_FILE.read_text(encoding="utf-8-sig"))
                if proc_pid is None or st.get("pid") != proc_pid:
                    st = {}
                attempts = st.get("attempts", [])
                terminal = st.get("terminal_failure") if isinstance(st.get("terminal_failure"), dict) else {}
                has_agent_response = any(
                    isinstance(a, dict) and _attempt_answer(a)
                    for a in attempts
                )
                if terminal.get("banner"):
                    final_blocks.append("\n> ⚠️ " + str(terminal["banner"]).replace("\n", "\n> ") + "\n")
                if st.get("status") == "needs_user" and st.get("pending_approval") and not payload_data.get("autoApprove") and env.get("ORCHESTRATOR_AUTO_APPROVE") != "1":
                    final_blocks.append(
                        "\n**Approval required:** no unattended action was approved. Use Orchestrator Chat to review and approve one-time actions.\n"
                    )
                if len(attempts) > 1:
                    chain = " ➜ ".join(f"`{a.get('agent')}` ({a.get('outcome')})" for a in attempts)
                    final_blocks.append(f"\n**[Failover Cascade]:** {chain}\n")
                    relay_cfg = cfg.get("relay_settings", {})
                    if relay_cfg.get("show_relay_badge", True):
                        valid_attempts = [
                            a for a in attempts
                            if a.get("outcome") in {"failed", "provider_failure", "handoff", "complete"}
                        ]
                        if len(valid_attempts) > 1:
                            first_agent = valid_attempts[0].get("label") or valid_attempts[0].get("agent")
                            last_agent = valid_attempts[-1].get("label") or valid_attempts[-1].get("agent")
                            if first_agent != last_agent:
                                badge = f"\n\n---\n⚡ *Orchestrator Relay: Started by [{first_agent}] ➔ Completed by [{last_agent}]*"
                                if not any(badge in b for b in final_blocks):
                                    final_blocks.append(badge)
                elif attempts:
                    a = attempts[-1]
                    final_blocks.append(f"\n**[Executing Agent]:** `{a.get('agent')}` | **Status:** `{a.get('outcome')}`\n")

                best_resp = next(
                    (
                        _attempt_answer(a)
                        for a in reversed(attempts)
                        if isinstance(a, dict) and _attempt_answer(a)
                    ),
                    "",
                )
                if best_resp:
                    resp = re.sub(r'\{[^{}]*"tool"[^{}]*\}', '', best_resp).strip()
                    resp = re.sub(r'(?m)^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)\s*$', '', resp).strip()
                    resp = re.sub(r'(?m)^\s*>\s*📝\s*Staged[^\r\n]*\r?\n?', '', resp)
                    resp = re.sub(r'(?m)^[^\r\n]*API (?:HTTP Error|request failed)[^\r\n]*\r?\n?', '', resp)
                    try:
                        import acp_provider_bridge  # type: ignore
                        resp = acp_provider_bridge.clean_chat_response_text(resp) or resp
                    except Exception:
                        pass
                    # Normalize code blocks for Continue Apply Code resolution
                    eff_file = target_ctx.get("effective_target_file") if target_ctx else None
                    if not eff_file:
                        target_from_state = st.get("target_file")
                        if target_from_state:
                            eff_file = Path(target_from_state)

                    if eff_file and "```" in resp:
                        try:
                            tag_name = str(Path(eff_file).relative_to(working_dir)).replace("\\", "/")
                        except Exception:
                            tag_name = Path(eff_file).name

                        def _tag_code_fence(match):
                            lang = match.group(1) or "python"
                            body = match.group(2)
                            if tag_name in lang:
                                return f"```{lang}\n{body}```"
                            return f"```{lang} {tag_name}\n{body}```"
                        resp = re.sub(r"```([a-zA-Z0-9_\-]*)[^\n]*\r?\n(.*?)```", _tag_code_fence, resp, flags=re.DOTALL)
                    if resp:
                        final_blocks.append(f"**Agent Response:**\n\n{resp}")
            except Exception as exc:
                _log_proxy_error("Error building task state summary", exc)

        attempts = st.get("attempts", [])
        if target_ctx.get("effective_target_file"):
            expected_target = str(target_ctx["effective_target_file"])
            for attempt in reversed(attempts):
                verification = attempt.get("file_verification")
                if isinstance(verification, dict) and verification.get("path") == expected_target:
                    target_ctx["file_verification"] = verification
                    break

        if not has_agent_response and st.get("status") != "completed":
            last_err = ""
            if attempts and isinstance(attempts[-1], dict):
                last_err = str(attempts[-1].get("error") or "").strip()
            if last_err:
                final_blocks.append(f"\n> **Orchestrator Diagnostic Notice:** `{last_err}`\n")
                if stream:
                    try:
                        self._write_sse_chunk(model_name, {"content": f"\n> ⚠️ **Orchestrator Diagnostic Notice:** {last_err}\n\n"})
                    except Exception:
                        pass

            # Immediate 9-tier cloud/CLI fallback completion via acp_provider_bridge before local Ollama
            direct_reply = ""
            try:
                import acp_provider_bridge  # type: ignore

                bridge_prompt = user_prompt
                if target_ctx.get("effective_target_file") and Path(str(target_ctx["effective_target_file"])).is_file():
                    tfp = Path(str(target_ctx["effective_target_file"]))
                    bridge_prompt = (
                        f"File: {tfp}\n```\n{tfp.read_text(encoding='utf-8', errors='replace')[:12000]}\n```\n\nUser request:\n{user_prompt}"
                    )
                direct_reply, used_prov, _ = acp_provider_bridge.cascade_chat(
                    [{"role": "user", "content": bridge_prompt}],
                    env=env,
                    timeout=25,
                    include_local=False,
                )
                direct_reply = acp_provider_bridge.clean_chat_response_text(direct_reply)
            except Exception as b_exc:
                _log_proxy_error("Direct bridge 9-stage cascade fallback failed", b_exc)

            if direct_reply and direct_reply.strip():
                final_blocks.append(f"**Agent Response (Direct Bridge Fallback):**\n\n{direct_reply.strip()}")
            else:
                fallback_msgs = messages if (isinstance(messages, list) and messages) else [{"role": "user", "content": user_prompt}]
                self._handle_local_chat(
                    fallback_msgs,
                    stream,
                    request_body or {"model": model_name},
                    completion_format=self._completion_format,
                    fast_chat=False,
                )
                return

        if not final_blocks:
            clean_tail_lines: List[str] = []
            for raw_ln in collected_lines[-20:]:
                stripped_ln = raw_ln.strip()
                if stripped_ln.startswith("{") and '"type"' in stripped_ln:
                    try:
                        ev = json.loads(stripped_ln)
                        if ev.get("summary"):
                            clean_tail_lines.append(str(ev["summary"]))
                    except Exception:
                        pass
                elif stripped_ln and not stripped_ln.startswith("{") and "ORCHESTRATOR_STATUS:" not in stripped_ln:
                    clean_tail_lines.append(raw_ln.rstrip("\r\n"))
            tail = "\n> ".join(clean_tail_lines) if clean_tail_lines else "Task completed."
            final_blocks.append(f"\n> {tail}")

        # Add verified destination report formatted with clean Markdown blockquotes (no triple backticks)
        dest_blocks = [
            "---",
            "> **Effective Destination Verification**",
            f"> - **Workspace:** `{working_dir}`",
        ]
        run_mod = st.get("run_modified_files") or []
        if not run_mod:
            try:
                import orchestrator
                if hasattr(orchestrator, "extract_changed_files"):
                    c_files = orchestrator.extract_changed_files(Path(working_dir))
                    run_mod = [cf.get("path") for cf in c_files if isinstance(cf, dict) and cf.get("path")]
            except Exception:
                pass

        if run_mod:
            mod_list_str = ", ".join(f"`{f}` (modified)" for f in run_mod)
            dest_blocks.append(f"> - **Files Modified in This Run:** {mod_list_str}")
        elif target_ctx and target_ctx.get("effective_target_file"):
            dest_blocks.append(f"> - **Target File:** `{target_ctx.get('effective_target_file')}`")
        else:
            dest_blocks.append("> - **Files Modified in This Run:** *(No files modified)*")

        final_blocks.append("\n".join(dest_blocks))

        final_content = "\n\n".join(final_blocks)

        if stream:
            try:
                self._write_sse_chunk(model_name, {"content": final_content})
                self._write_sse_done(model_name)
            except Exception as exc:
                _log_proxy_error("Error finalizing task SSE stream", exc)
                self.close_connection = True
        else:
            self._send_json({
                "id": f"chatcmpl-{uuid.uuid4().hex[:8]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model_name,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": final_content},
                    "finish_reason": "stop"
                }]
            })


def kill_process_on_port(port: int = PORT) -> None:
    """Safely kills any stale listening process holding the proxy port."""
    current_pid = os.getpid()
    if os.name == "nt":
        try:
            cmd = (
                f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue "
                "| Where-Object { $_.OwningProcess -gt 4 } "
                "| Select-Object -ExpandProperty OwningProcess"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=5,
            )
            for line in res.stdout.strip().splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid != current_pid and pid > 4:
                        print(f"[ORCHESTRATOR-PROXY] Reclaiming port {port}: terminating stale process {pid}...")
                        subprocess.run(
                            ["taskkill", "/F", "/PID", str(pid)],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            stdin=subprocess.DEVNULL,
                            timeout=5,
                        )
                        time.sleep(0.5)
        except Exception as exc:
            print(f"[ORCHESTRATOR-PROXY] Port reclaim warning: {exc}")


class ThreadedHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        import socket
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


def start_server() -> None:
    print(f"[ORCHESTRATOR-PROXY] Starting threaded server on http://{HOST}:{PORT}/v1")
    while True:
        httpd = None
        try:
            kill_process_on_port(PORT)
            for attempt in range(3):
                try:
                    httpd = ThreadedHTTPServer((HOST, PORT), OrchestratorProxyHandler)
                    break
                except OSError as exc:
                    print(f"[ORCHESTRATOR-PROXY] Bind attempt {attempt + 1} failed: {exc}. Retrying...")
                    kill_process_on_port(PORT)
                    time.sleep(1)

            if httpd is None:
                httpd = ThreadedHTTPServer((HOST, PORT), OrchestratorProxyHandler)

            with httpd:
                if agent_health is not None:
                    def _warm_status_caches() -> None:
                        try:
                            agent_health.get_orchestrator_agents_health()
                        except Exception:
                            pass

                    threading.Thread(target=_warm_status_caches, daemon=True).start()
                print(f"[ORCHESTRATOR-PROXY] Ready. Listening on {HOST}:{PORT}...")
                httpd.serve_forever()
        except KeyboardInterrupt:
            print("[ORCHESTRATOR-PROXY] Shutting down.")
            break
        except Exception as exc:
            _log_proxy_error("Server loop error in start_server()", exc)
            print(f"[ORCHESTRATOR-PROXY] Server loop recovered from error: {exc}")
            time.sleep(1)


if __name__ == "__main__":
    start_server()
