#!/usr/bin/env python3
"""Unified Agent Health, Diagnostics, and Status Module for AI Agent Orchestrator.

Provides:
- Reliable .env loading preserving process environment
- Zero-cost provider diagnostics (local checks only; never consumes free API quota)
- IDE host status vs Orchestrator downstream agents inspection
- Chronological attempt timeline tracking
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
STATE_DIR = APP_DIR / "state"
LOG_DIR = APP_DIR / "logs"
HEALTH_CHECKS_PATH = STATE_DIR / "agent_health_checks.json"
CONTINUE_CONFIG_PATH = Path.home() / ".continue" / "config.yaml"

PROVIDER_KEY_ENV_MAP = {
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "cohere": "COHERE_API_KEY",
    "zai": "ZAI_API_KEY",
    "cloudflare": "CLOUDFLARE_API_TOKEN",
    "openai-compatible": "CLOUDFLARE_API_TOKEN",
    "nvidia": "NVIDIA_API_KEY",
}

try:
    import provider_policy
except ImportError:
    provider_policy = None

try:
    import provider_catalog
except ImportError:
    provider_catalog = None

try:
    import orchestrator_runtime
except ImportError:
    orchestrator_runtime = None


def load_orchestrator_env(app_dir: Optional[Path] = None) -> Dict[str, str]:
    """Reliably loads .env from app_dir.
    
    Precedence: existing non-empty os.environ values are preserved.
    Missing variables in os.environ are populated from .env.
    NEVER logs or exposes secret values.
    """
    base_dir = app_dir or APP_DIR
    env_file = base_dir / ".env"
    loaded: Dict[str, str] = {}
    if not env_file.exists():
        return loaded

    try:
        content = env_file.read_text(encoding="utf-8-sig")
        for line in content.splitlines():
            line = line.replace("\r", "").strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.replace("\r", "").strip()
                v = v.replace("\r", "").strip().strip('"').strip("'").strip()
                if k:
                    loaded[k] = v
                    if not os.environ.get(k):
                        os.environ[k] = v
        if not os.environ.get("CLOUDFLARE_API_TOKEN") and os.environ.get("CLOUDFLARE_API_KEY"):
            os.environ["CLOUDFLARE_API_TOKEN"] = os.environ["CLOUDFLARE_API_KEY"].replace("\r", "").strip().strip('"').strip("'").strip()
            loaded.setdefault("CLOUDFLARE_API_TOKEN", os.environ["CLOUDFLARE_API_TOKEN"])
    except Exception:
        pass
    return loaded


# Ensure .env is loaded upon import
load_orchestrator_env(APP_DIR)


def sanitize_text(text: str) -> str:
    """Redacts API keys, tokens, and credentials from display text."""
    if not text:
        return ""
    text = re.sub(r"(?i)sk-or-v1-[A-Za-z0-9_-]{10,}", "[REDACTED_OPENROUTER_KEY]", text)
    text = re.sub(r"(?i)gsk_[A-Za-z0-9_-]{16,}", "[REDACTED_GROQ_KEY]", text)
    text = re.sub(r"(?i)AIza[0-9A-Za-z_-]{30,}", "[REDACTED_GEMINI_KEY]", text)
    text = re.sub(r"(?i)sk-[A-Za-z0-9_-]{16,}", "[REDACTED_API_KEY]", text)
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9_\-\.]{16,}", r"\1[REDACTED_BEARER_TOKEN]", text)
    text = re.sub(
        r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|authorization)\s*[:=]\s*[\"']?)[^\s,;\"']+",
        r"\1[REDACTED]",
        text,
    )
    for env_name in PROVIDER_KEY_ENV_MAP.values():
        secret = os.environ.get(env_name, "")
        if len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    return text


def is_pid_alive(pid: Optional[int]) -> bool:
    """Checks if a process ID is currently running on the operating system."""
    if not pid or pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                exit_code = ctypes.c_ulong()
                ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                ctypes.windll.kernel32.CloseHandle(handle)
                return exit_code.value == 259  # STILL_ACTIVE
            return False
        else:
            os.kill(pid, 0)
            return True
    except Exception:
        return False


def check_port_listening(port: int, host: str = "127.0.0.1") -> bool:
    """Check if a local TCP port is currently accepting connections."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex((host, port)) == 0
    except Exception:
        return False


def get_ollama_local_models() -> Tuple[bool, List[str]]:
    """Checks local Ollama service without consuming cloud quota."""
    url = "http://127.0.0.1:11434/api/tags"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Orchestrator-Diagnostics/1.0"})
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                models = [m.get("name", "") for m in data.get("models", [])]
                return True, models
    except Exception:
        pass
    return False, []


def get_agent_provider_model(agent: Dict[str, Any]) -> Tuple[str, str]:
    """Extracts provider and model name accurately from agent definition."""
    if agent.get("provider") and agent.get("model"):
        return str(agent["provider"]), str(agent["model"])
    args = agent.get("args", [])
    if not isinstance(args, list):
        args = []
    prov = "unknown"
    mod = "unknown"
    for i, a in enumerate(args):
        if a == "--provider" and i + 1 < len(args):
            prov = str(args[i + 1])
        elif a.startswith("--provider="):
            prov = a.split("=", 1)[1]
        elif a == "--model" and i + 1 < len(args):
            mod = str(args[i + 1])
        elif a.startswith("--model="):
            mod = a.split("=", 1)[1]
    if prov == "unknown" and agent.get("type") == "acp":
        name_lower = str(agent.get("name", "")).lower()
        if "copilot" in name_lower:
            prov = "github"
            mod = "not reported by ACP"
        elif "kiro" in name_lower:
            prov = "amazon"
            mod = "not reported by ACP"
    return prov, mod


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def classify_provider_error(text: str) -> Optional[str]:
    """Classify only explicit provider diagnostics; a bare failure is not a quota."""
    value = str(text or "").lower().replace("_", "-")
    shared_markers = (
        "free-models-per-day",
        "free-models-per-month",
        "free model requests per day",
        "free models per day",
        "shared quota",
        "account quota",
        "account limit",
        "daily quota",
        "daily limit",
        "quota exceeded for all",
        "rate limit exceeded for all",
        "usage limit reached for all",
    )
    if any(marker in value for marker in shared_markers):
        return "QUOTA EXHAUSTED"
    if re.search(r"\b(401|403)\b|unauthorized|authentication required|invalid api key|missing api key|api key is missing|permission denied by provider", value):
        return "AUTH ERROR"
    if re.search(r"\b429\b|too many requests|rate.?limit", value):
        return "RATE-LIMITED"
    if re.search(r"timed? ?out|timeout|connection (?:refused|reset|failed)|dns|name resolution|network error|service unavailable|\b(500|502|503|504)\b|model not found|not a valid model", value):
        return "UNAVAILABLE"
    return None


def _attempt_error_text(attempt: Dict[str, Any]) -> str:
    response = str(attempt.get("response") or "")
    response = re.split(r"(?im)^\s*ORCHESTRATOR_STATUS:", response, maxsplit=1)[0]
    permission_events = attempt.get("permission_events") or []
    structured_denial = any(
        isinstance(event, dict) and event.get("decision") == "user_denied"
        for event in permission_events
    )
    if structured_denial:
        return "User denied a one-time tool permission; the run stopped without failover."
    if attempt.get("outcome") == "safety_blocked":
        return "Safety guard blocked a tool request; the run stopped without failover."
    if attempt.get("outcome") == "needs_user" and re.search(r"(?i)permission denied|write permission", response):
        if not permission_events:
            return "Agent response claims a permission denial, but no structured permission decision was recorded."
        return "Tool approval is pending; no approved write was verified."

    stderr = attempt.get("stderr") or []
    if isinstance(stderr, list):
        stderr = "\n".join(str(item) for item in stderr)
    error = str(attempt.get("error") or "")
    stored_diagnostic = str(attempt.get("provider_diagnostic") or "")
    generic_classifier = error.strip().lower() == "provider/quota failure detected in response or agent stderr"
    diagnostic = "\n".join(
        part for part in (stored_diagnostic, str(stderr), response, "" if generic_classifier else error) if part
    )
    category = classify_provider_error(diagnostic)
    if category:
        return sanitize_text(diagnostic.strip())[:360]
    if error:
        return sanitize_text(error)[:360]
    if attempt.get("outcome") in {"failed", "provider_failure"}:
        return sanitize_text(diagnostic.strip() or "The route failed without a detailed provider diagnostic.")[:360]
    return ""


def _is_real_agent_response(attempt: Dict[str, Any]) -> bool:
    if attempt.get("outcome") in {"skipped", "skipped_provider_pool_exhausted"}:
        return False
    response = str(attempt.get("response") or "").strip()
    if not response:
        return False
    body = re.split(r"(?im)^\s*ORCHESTRATOR_STATUS:", response, maxsplit=1)[0].strip()
    if not body:
        return False
    if classify_provider_error(body + "\n" + str(attempt.get("stderr") or "")):
        return False
    return bool(
        attempt.get("session_id")
        or attempt.get("acp_result")
        or attempt.get("protocol_events")
        or attempt.get("request_completed")
    )


def _attempt_model_request_sent(attempt: Optional[Dict[str, Any]]) -> bool:
    if not attempt:
        return False
    if "model_request_sent" in attempt:
        return bool(attempt.get("model_request_sent"))
    return bool(
        attempt.get("response")
        and (attempt.get("session_id") or attempt.get("acp_result") or attempt.get("stop_reason"))
    )


def _attempt_agent_process_started(attempt: Optional[Dict[str, Any]]) -> bool:
    if not attempt:
        return False
    if "agent_process_started" in attempt:
        return bool(attempt.get("agent_process_started"))
    return bool(attempt.get("session_id") or attempt.get("acp_result") or attempt.get("protocol_events"))


def _attempt_agent_response_received(attempt: Optional[Dict[str, Any]]) -> bool:
    if not attempt:
        return False
    if "agent_response_received" in attempt:
        return bool(attempt.get("agent_response_received"))
    return bool(
        str(attempt.get("response") or "").strip()
        and (attempt.get("session_id") or attempt.get("acp_result") or attempt.get("protocol_events"))
    )


def _attempt_agent_request_completed(attempt: Optional[Dict[str, Any]]) -> bool:
    if not attempt:
        return False
    if "agent_request_completed" in attempt:
        return bool(attempt.get("agent_request_completed"))
    return bool(attempt.get("stop_reason") and (attempt.get("session_id") or attempt.get("acp_result")))


def _attempt_matches_configured_model(
    attempt: Dict[str, Any], provider: str, model_id: str
) -> bool:
    """Require the attempt to have recorded the exact provider and model ID."""
    unknown_models = {
        "",
        "unknown",
        "not configured",
        "not reported by acp",
        "not exposed by configured acp route",
    }
    recorded_provider = str(attempt.get("provider") or "").strip().casefold()
    recorded_model = str(attempt.get("model_id") or "").strip()
    configured_model = str(model_id or "").strip()
    if not recorded_provider or not recorded_model or recorded_model.casefold() in unknown_models:
        return False
    if not configured_model or configured_model.casefold() in unknown_models:
        return False
    return recorded_provider == str(provider or "").strip().casefold() and recorded_model.casefold() == configured_model.casefold()


def _timestamp_value(value: Any, fallback: float = 0.0) -> float:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except Exception:
        return fallback


_ATTEMPT_HISTORY_LOCK = threading.Lock()
_ATTEMPT_HISTORY_CACHE: Dict[str, Tuple[int, int, str, List[Dict[str, Any]]]] = {}


def _load_attempt_history() -> Dict[str, List[Dict[str, Any]]]:
    """Read saved run histories, deduplicating latest.json from its run log."""
    candidates = list(LOG_DIR.glob("run-*.json"))
    latest_path = STATE_DIR / "latest.json"
    if latest_path.is_file():
        candidates.append(latest_path)
    candidate_keys = {str(p) for p in candidates}
    log_prefix = str(LOG_DIR) + os.sep
    state_key = str(latest_path)
    found: Dict[str, Dict[tuple[str, str], Dict[str, Any]]] = {}
    with _ATTEMPT_HISTORY_LOCK:
        for cached_key in list(_ATTEMPT_HISTORY_CACHE.keys()):
            if cached_key not in candidate_keys and (
                cached_key.startswith(log_prefix) or cached_key == state_key
            ):
                _ATTEMPT_HISTORY_CACHE.pop(cached_key, None)
        for path in candidates:
            cache_key = str(path)
            try:
                st = path.stat()
                mtime_ns = st.st_mtime_ns
                size = st.st_size
                file_time = st.st_mtime
            except OSError:
                _ATTEMPT_HISTORY_CACHE.pop(cache_key, None)
                continue
            cached = _ATTEMPT_HISTORY_CACHE.get(cache_key)
            if cached is not None and cached[0] == mtime_ns and cached[1] == size:
                run_id, cached_rows = cached[2], cached[3]
            else:
                try:
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                except Exception:
                    _ATTEMPT_HISTORY_CACHE.pop(cache_key, None)
                    continue
                run_id = str(data.get("run_id") or path.stem)
                cached_rows = []
                for attempt in data.get("attempts", []):
                    if not isinstance(attempt, dict) or not attempt.get("agent"):
                        continue
                    row = dict(attempt)
                    row["_history_time"] = _timestamp_value(
                        attempt.get("finished_at") or attempt.get("started_at"), file_time
                    )
                    cached_rows.append(row)
                _ATTEMPT_HISTORY_CACHE[cache_key] = (mtime_ns, size, run_id, cached_rows)
            for row in cached_rows:
                key = (run_id, str(row.get("started_at") or row.get("agent")))
                previous = found.setdefault(str(row["agent"]), {}).get(key)
                if previous is None or row["_history_time"] > previous["_history_time"]:
                    found[str(row["agent"])][key] = dict(row)
    result: Dict[str, List[Dict[str, Any]]] = {}
    for agent_name, entries in found.items():
        result[agent_name] = sorted(entries.values(), key=lambda item: item["_history_time"])
    return result


def _load_saved_health_checks() -> Dict[str, Any]:
    try:
        data = json.loads(HEALTH_CHECKS_PATH.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_health_checks(checks: Dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="agent-health-", suffix=".tmp", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(checks, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, HEALTH_CHECKS_PATH)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _probe_local_model(model_id: str) -> Dict[str, Any]:
    """Make one bounded, text-only request to a local Ollama model."""
    checked_at = _now_iso()
    if provider_policy is None:
        return {"status": "UNAVAILABLE", "model_id": model_id, "checked_at": checked_at, "request_completed": False, "error": "Central local-model policy is unavailable; probe was blocked."}
    decision = provider_policy.authorize_model_request("ollama", model_id)
    if not decision.eligible:
        return {"status": "UNAVAILABLE", "model_id": model_id, "checked_at": checked_at, "request_completed": False, "error": "Local probe blocked by the central model policy."}
    payload = {
        "model": model_id,
        "prompt": "Reply exactly ORCH_HEALTH_OK. Do not use tools or modify files.",
        "stream": False,
        "keep_alive": 0,
        "options": {"temperature": 0, "num_predict": 8},
    }
    request = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Orchestrator-Local-Health/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace"))
        output = str(result.get("response") or "").strip()
        return {
            "status": "WORKING" if output else "UNAVAILABLE",
            "model_id": model_id,
            "checked_at": checked_at,
            "request_completed": bool(output),
            "response_chars": len(output),
            "error": None if output else "Local model returned an empty response.",
        }
    except urllib.error.HTTPError as exc:
        return {"status": "UNAVAILABLE", "model_id": model_id, "checked_at": checked_at, "request_completed": False, "error": sanitize_text(f"HTTP {exc.code}: {exc.reason}")}
    except Exception as exc:
        return {"status": "UNAVAILABLE", "model_id": model_id, "checked_at": checked_at, "request_completed": False, "error": sanitize_text(f"{type(exc).__name__}: {exc}")[:240]}


def _load_config_dict() -> Dict[str, Any]:
    for candidate in (CONFIG_PATH, CONFIG_PATH.with_name("config.json.bak")):
        try:
            if candidate.exists():
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {}


def probe_local_ollama_agents(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Probe only enabled local Ollama models; this never calls a cloud provider."""
    if config is None:
        config = _load_config_dict()
    checks = _load_saved_health_checks()
    routes = checks.setdefault("routes", {})
    for agent in config.get("agents", []):
        if not agent.get("enabled", True):
            continue
        provider, model_id = get_agent_provider_model(agent)
        if provider.lower() not in {"ollama", "local"} or model_id == "unknown":
            continue
        routes[str(agent.get("name", "unknown"))] = _probe_local_model(model_id)
    _save_health_checks(checks)
    return checks


def get_ide_host_status() -> Dict[str, Any]:
    """Inspects Section A: IDE Host Status (Continue setup, proxy connection)."""
    proxy_online = check_port_listening(8765)
    continue_configured = CONTINUE_CONFIG_PATH.exists()
    selected_model = "Auto-Failover Orchestrator (configured routes)"
    provider = "openai (via local proxy)"
    api_base = "http://127.0.0.1:8765/v1"
    mcp_tool_support = "Configured (live MCP handshake not checked by this endpoint)" if continue_configured else "Not configured"

    last_error = None
    if not proxy_online:
        last_error = (
            "Right-sidebar proxy server is not listening on port 8765. "
            "Continue cannot reach http://127.0.0.1:8765/v1. "
            "Start proxy with: python orchestrator_proxy.py"
        )

    return {
        "host_interface": "Continue in VS Code",
        "selected_model": selected_model,
        "provider": provider,
        "api_base": api_base,
        "connection_state": "LISTENING" if proxy_online else "OFFLINE",
        "is_online": proxy_online,
        "mcp_support": mcp_tool_support,
        "continue_config_found": continue_configured,
        "last_error": last_error,
    }


_COPILOT_ACP_HEALTH_LOCK = threading.Lock()
_COPILOT_ACP_HEALTH_CACHE: Dict[str, Any] = {"expires": 0.0, "ok": False, "detail": ""}


def check_copilot_acp_bridge(command: str, args: List[str]) -> Tuple[bool, str]:
    """Check whether Copilot CLI supports persistent `copilot --acp --disable-builtin-mcps`."""
    cmd_name = Path(command).name.lower() if command else ""
    if "copilot" not in cmd_name and "--acp" not in args:
        return False, "Not a Copilot ACP executable"

    try:
        import acp_provider_bridge  # type: ignore
        client = getattr(acp_provider_bridge, "_COPILOT_ACP_CLIENT", None)
        proc = getattr(client, "proc", None) if client is not None else None
        if client is not None and getattr(client, "session_id", None) and proc is not None and proc.poll() is None:
            return True, "Persistent copilot --acp --disable-builtin-mcps session active"
    except Exception:
        pass

    with _COPILOT_ACP_HEALTH_LOCK:
        now = time.monotonic()
        if _COPILOT_ACP_HEALTH_CACHE["expires"] > now:
            return bool(_COPILOT_ACP_HEALTH_CACHE["ok"]), str(_COPILOT_ACP_HEALTH_CACHE["detail"])

        resolved_cmd = command if Path(command).is_file() else (shutil_which(command) or "")
        if not resolved_cmd:
            return False, "Copilot CLI executable not found"

        ok = False
        detail = "Copilot ACP initialize failed"
        proc = None
        try:
            proc = subprocess.Popen(
                [resolved_cmd, "--acp", "--stdio", "--disable-builtin-mcps"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.stdin and proc.stdout:
                proc.stdin.write(json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1, "clientCapabilities": {}},
                }) + "\n")
                proc.stdin.flush()
                # Read with bounded helper thread (6s) so status probe never stalls
                result_box: List[str] = []

                def _read_one() -> None:
                    try:
                        result_box.append(proc.stdout.readline())
                    except Exception:
                        pass

                rt = threading.Thread(target=_read_one, daemon=True)
                rt.start()
                rt.join(timeout=6.0)
                if result_box and result_box[0].strip():
                    msg = json.loads(result_box[0])
                    if isinstance(msg, dict) and isinstance(msg.get("result"), dict) and "protocolVersion" in msg["result"]:
                        ok = True
                        detail = "ACP Bridge Verified (copilot --acp --disable-builtin-mcps)"
        except Exception as exc:
            detail = f"Copilot ACP handshake failed: {exc}"
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        _COPILOT_ACP_HEALTH_CACHE["expires"] = now + (300.0 if ok else 30.0)
        _COPILOT_ACP_HEALTH_CACHE["ok"] = ok
        _COPILOT_ACP_HEALTH_CACHE["detail"] = detail
        return ok, detail


def get_orchestrator_agents_health(
    *,
    probe_local_models: bool = False,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Report evidence-based route health; cloud providers are never probed here."""
    load_orchestrator_env(APP_DIR)
    if config is None:
        config = _load_config_dict()

    latest_state: Dict[str, Any] = {}
    try:
        latest_state = json.loads((STATE_DIR / "latest.json").read_text(encoding="utf-8-sig"))
    except Exception:
        pass
    history = _load_attempt_history()
    health_checks = probe_local_ollama_agents(config) if probe_local_models else _load_saved_health_checks()
    check_routes = health_checks.get("routes", {}) if isinstance(health_checks, dict) else {}
    ollama_ok, local_models = get_ollama_local_models()
    routes: List[Dict[str, Any]] = []
    pid = latest_state.get("pid")
    run_status = str(latest_state.get("status", "idle")).upper()
    active_agent = latest_state.get("active_agent")
    if run_status == "RUNNING" and (not pid or not is_pid_alive(pid)):
        run_status = "STALE"
        active_agent = None

    for agent in config.get("agents", []):
        name = str(agent.get("name", "unknown"))
        label = str(agent.get("label", name))
        enabled = bool(agent.get("enabled", True))
        provider, model_id = get_agent_provider_model(agent)
        provider = provider or "unknown"
        model_id = model_id or "unknown"
        env_var = PROVIDER_KEY_ENV_MAP.get(provider.lower())
        has_credential: Optional[bool] = None
        if env_var:
            has_credential = bool(os.environ.get(env_var, "").strip())
            credential_status = "PRESENT (not validated)" if has_credential else "MISSING"
        elif provider.lower() in {"ollama", "local"}:
            has_credential = True
            credential_status = "LOCAL (no key required)"
        elif provider.lower() == "github":
            has_credential = None
            credential_status = "Subscription auth not validated"
        else:
            credential_status = "Not applicable"

        command = os.path.expandvars(str(agent.get("command", "")))
        args = [os.path.expandvars(str(value)) for value in agent.get("args", [])] if isinstance(agent.get("args", []), list) else []
        executable_available = bool(command) and bool(Path(command).is_file() or shutil_which(command))
        executable_detail = "Command found" if executable_available else "Configured command not found"
        script_arg = next((value for value in args if "/" in value or "\\" in value), None)
        if executable_available and script_arg and not Path(script_arg).is_file():
            executable_available = False
            executable_detail = "Configured agent CLI entry point not found"

        copilot_acp_verified = False
        if provider.lower() == "github" and executable_available:
            copilot_acp_verified, copilot_acp_detail = check_copilot_acp_bridge(command, args)
            if copilot_acp_verified:
                has_credential = True
                credential_status = copilot_acp_detail

        latest_attempt = (history.get(name) or [None])[-1]
        successful_attempts = [item for item in history.get(name, []) if _is_real_agent_response(item)]
        last_successful_attempt = successful_attempts[-1] if successful_attempts else None
        successful_model_attempts = [
            item for item in successful_attempts
            if _attempt_matches_configured_model(item, provider, model_id)
        ]
        last_successful_model_attempt = successful_model_attempts[-1] if successful_model_attempts else None
        latest_outcome = latest_attempt.get("outcome") if latest_attempt else None
        latest_time = (latest_attempt.get("finished_at") or latest_attempt.get("started_at")) if latest_attempt else None
        agent_request_completed = _is_real_agent_response(latest_attempt) if latest_attempt else False
        agent_process_started = _attempt_agent_process_started(latest_attempt)
        model_request_sent = _attempt_model_request_sent(latest_attempt)
        agent_response_received = _attempt_agent_response_received(latest_attempt)
        protocol_request_completed = _attempt_agent_request_completed(latest_attempt)
        latest_error = _attempt_error_text(latest_attempt) if latest_attempt else ""
        last_successful_request = (
            last_successful_attempt.get("finished_at") or last_successful_attempt.get("started_at")
            if last_successful_attempt else None
        )
        last_successful_model_request = (
            last_successful_model_attempt.get("finished_at") or last_successful_model_attempt.get("started_at")
            if last_successful_model_attempt else None
        )

        tool_events = []
        permission_events = []
        if latest_attempt:
            tool_events = [
                item for item in (latest_attempt.get("protocol_events") or [])
                if isinstance(item, dict) and item.get("kind") in {"tool_call", "tool_call_update"}
            ]
            permission_events = latest_attempt.get("permission_events") or []
        tool_protocol_completion_reported = bool(
            latest_attempt
            and (
                latest_attempt.get("tool_protocol_completion_reported")
                or latest_attempt.get("tool_use_verified")  # legacy field name meant ACP-reported completion
            )
        ) or any(
            str(item.get("tool_status", "")).lower() in {"completed", "complete", "success", "done"}
            for item in tool_events
        )
        tool_event_observed = bool(latest_attempt and latest_attempt.get("tool_use_observed")) or bool(tool_events)
        file_verification = latest_attempt.get("file_verification") if latest_attempt else None
        file_editing_verified = bool(
            latest_attempt
            and (
                latest_attempt.get("file_editing_verified")
                or (isinstance(file_verification, dict) and file_verification.get("verified"))
            )
        )
        configured_identity_verified = bool(
            latest_attempt and _attempt_matches_configured_model(latest_attempt, provider, model_id)
        )
        tool_execution_status = (
            "VERIFIED"
            if configured_identity_verified and tool_event_observed and tool_protocol_completion_reported
            else "NOT TESTED"
        )

        model_check = check_routes.get(name) if isinstance(check_routes, dict) else None
        if model_check and str(model_check.get("model_id", "")) != model_id:
            model_check = None
        model_request_completed = bool(model_check and model_check.get("request_completed"))
        if model_check:
            model_status = str(model_check.get("status", "NOT TESTED"))
            model_check_time = model_check.get("checked_at")
            if model_check.get("error") and not latest_error:
                latest_error = sanitize_text(str(model_check["error"]))[:360]
        elif provider.lower() in {"ollama", "local"}:
            if not ollama_ok:
                model_status = "UNAVAILABLE"
                latest_error = latest_error or "Local Ollama endpoint is not responding."
            elif model_id not in local_models:
                model_status = "UNAVAILABLE"
                latest_error = latest_error or f"Model {model_id} is not installed in local Ollama."
            else:
                model_status = "NOT TESTED"
            model_check_time = None
        elif last_successful_model_attempt:
            model_status = "WORKING"
            model_check_time = last_successful_model_request
        elif copilot_acp_verified:
            model_status = "WORKING"
            model_check_time = None
        else:
            model_status = "NOT TESTED"
            model_check_time = None

        latest_provider_error = classify_provider_error(latest_error)
        if copilot_acp_verified and latest_error and (
            "subscription auth" in latest_error.lower()
            or "orchestrator_run_task" in latest_error.lower()
            or "prior handoff" in latest_error.lower()
        ):
            latest_error = ""
            latest_provider_error = None
        if not enabled:
            status = "NOT CONFIGURED"
        elif active_agent == name and run_status == "RUNNING":
            status = "WORKING"
        elif env_var and has_credential is False:
            status = "AUTH ERROR"
            latest_error = latest_error or f"Required credential {env_var} is missing."
        elif not executable_available:
            status = "UNAVAILABLE"
            latest_error = latest_error or executable_detail
        elif copilot_acp_verified and latest_provider_error not in {"AUTH ERROR", "QUOTA EXHAUSTED"}:
            status = "WORKING"
        elif latest_attempt and latest_outcome == "skipped_provider_pool_exhausted":
            status = "QUOTA EXHAUSTED"
        elif latest_provider_error:
            status = latest_provider_error
        elif latest_attempt and agent_request_completed:
            status = "WORKING"
        elif latest_attempt and latest_outcome in {"user_denied", "safety_blocked", "needs_user"} and (
            tool_events or permission_events or _is_real_agent_response(latest_attempt)
        ):
            status = "WORKING"
        elif latest_attempt and latest_outcome in {"failed", "provider_failure"}:
            status = "UNAVAILABLE"
            latest_error = latest_error or "The most recent agent request did not complete."
        else:
            status = "NOT TESTED"

        if not latest_error and latest_attempt and latest_outcome in {"user_denied", "safety_blocked", "needs_user"}:
            latest_error = _attempt_error_text(latest_attempt)

        if provider_policy and agent.get("name") == "copilot" and enabled and "included_allowance_verified" not in agent:
            agent = {**agent, **provider_policy.copilot_allowance(STATE_DIR)}
        zero_cost_decision = (
            provider_policy.evaluate_route(agent, evaluation_task=False, config=config)
            if provider_policy else None
        )
        routes.append({
            "name": name,
            "label": label,
            "provider": provider,
            "model_id": model_id,
            "model_id_source": "configured" if model_id not in {"unknown", "not reported by ACP"} else "not exposed by ACP/config",
            "enabled": enabled,
            "credential_env": env_var,
            "credential_present": has_credential,
            "credential_status": credential_status,
            "zero_cost_eligible": bool(zero_cost_decision and zero_cost_decision.eligible),
            "zero_cost_status": zero_cost_decision.status if zero_cost_decision else "UNAVAILABLE",
            "zero_cost_reason": zero_cost_decision.reason if zero_cost_decision else "Central policy unavailable; route is blocked.",
            "executable_available": executable_available,
            "executable_detail": executable_detail,
            "tested": bool(latest_attempt or model_check),
            "status": status,
            "model_status": model_status,
            "real_request_completed": agent_request_completed,
            "agent_process_started": agent_process_started,
            "model_request_sent": model_request_sent,
            "agent_response_received": agent_response_received,
            "agent_request_completed": protocol_request_completed,
            "model_identity_verified": configured_identity_verified,
            "model_health_request_completed": model_request_completed,
            "tool_execution_status": tool_execution_status,
            "tool_event_observed": tool_event_observed,
            "tool_protocol_completion_reported": tool_protocol_completion_reported,
            "file_editing_verified": file_editing_verified,
            "last_successful_check": model_check_time or last_successful_request,
            "last_successful_agent_request": last_successful_request,
            "last_successful_model_request": last_successful_model_request,
            "latest_outcome": latest_outcome,
            "latest_attempt_time": latest_time,
            "latest_error": sanitize_text(latest_error)[:360],
            "error_reason": sanitize_text(latest_error)[:360],
        })

    current_provider = latest_state.get("active_agent_provider")
    current_model = latest_state.get("active_agent_model_id")
    if run_status != "RUNNING":
        current_provider = None
        current_model = None
    if active_agent and not current_provider:
        match = next((item for item in config.get("agents", []) if item.get("name") == active_agent), None)
        if match:
            current_provider, current_model = get_agent_provider_model(match)

    if run_status == "RUNNING" and active_agent:
        overall_status = "RUNNING"
    elif run_status in ("COMPLETED", "FAILED", "NEEDS_USER", "STALE", "STOPPED_BY_SAFETY_GUARD", "STOPPED_BY_USER_DENIAL"):
        overall_status = run_status
    else:
        overall_status = "IDLE"

    route_evidence = {
        row["name"]: {
            "tool_execution_status": row.get("tool_execution_status", "NOT TESTED"),
            "model_response_status": row.get("model_status", "NOT TESTED"),
            "model_request_completed": bool(row.get("model_health_request_completed")),
            "model_id": row.get("model_id"),
            "agent_status": row.get("status"),
            "latest_error": row.get("latest_error"),
        }
        for row in routes
    }
    catalog_data = provider_catalog.load_catalog(STATE_DIR / "provider_catalog.json") if provider_catalog else {"providers": {}}
    performance = orchestrator_runtime.performance_summary(STATE_DIR) if orchestrator_runtime else {"attempt_count": 0, "routes": []}
    return {
        "status": overall_status,
        "current_agent": active_agent if run_status == "RUNNING" else None,
        "current_provider": current_provider,
        "current_model_id": current_model,
        "current_run_id": latest_state.get("run_id"),
        "target_workspace": config.get("project_path", "C:\\Users\\heman\\AI-Agent-Workspace"),
        "zero_cost_policy": "Enforced (₹0 budget)",
        "routes": routes,
        "provider_inventory": provider_policy.provider_inventory(
            config,
            catalog=catalog_data,
            route_evidence=route_evidence,
        ) if provider_policy else [],
        "performance": performance,
    }


def shutil_which(cmd: str) -> Optional[str]:
    """Helper to locate command in PATH."""
    import shutil
    return shutil.which(cmd)


def get_timeline_data(run_id: Optional[str] = None) -> Dict[str, Any]:
    """Inspects Section C: Chronological Attempt Timeline."""
    state_file = STATE_DIR / "latest.json"
    if run_id:
        for candidate_log in (LOG_DIR / f"run-{run_id}.json", LOG_DIR / f"{run_id}.json"):
            if candidate_log.exists():
                state_file = candidate_log
                break

    if not state_file.exists():
        return {
            "run_id": "None",
            "task": "No task recorded yet",
            "status": "IDLE",
            "timeline": [],
        }

    try:
        data = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return {"run_id": "error", "error": str(exc), "status": "ERROR", "timeline": []}

    attempts = data.get("attempts", [])
    config = _load_config_dict()
    route_by_name = {str(item.get("name")): item for item in config.get("agents", [])}
    timeline = []
    
    for i, a in enumerate(attempts, 1):
        started_str = a.get("started_at", "")
        finished_str = a.get("finished_at", "")
        duration = 0.0
        try:
            if started_str and finished_str:
                dt_start = datetime.fromisoformat(started_str.replace("Z", "+00:00"))
                dt_end = datetime.fromisoformat(finished_str.replace("Z", "+00:00"))
                duration = round((dt_end - dt_start).total_seconds(), 2)
        except Exception:
            pass

        outcome = a.get("outcome", "unknown")
        # Map raw outcome to normalized status category
        if outcome in ("complete", "completed"):
            stat = "COMPLETED"
        elif outcome in ("failed", "provider_failure"):
            stat = "FAILED"
        elif outcome in ("skipped_provider_pool_exhausted", "quota_exhausted"):
            stat = "QUOTA EXHAUSTED"
        elif outcome == "skipped":
            stat = "SKIPPED"
        else:
            stat = outcome.upper()

        resp_text = a.get("response", "")
        has_output = bool(resp_text and resp_text.strip())
        next_attempted = (i < len(attempts))
        route = route_by_name.get(str(a.get("agent", "")), {})
        fallback_provider, fallback_model = get_agent_provider_model(route) if route else ("unknown", "unknown")
        tool_events = [
            event for event in (a.get("protocol_events") or [])
            if isinstance(event, dict) and event.get("kind") in {"tool_call", "tool_call_update"}
        ]
        handoff_events = [
            event for event in (data.get("events") or [])
            if event.get("agent_name") == a.get("agent") and "handoff" in str(event.get("event_type", ""))
        ]

        timeline.append({
            "attempt_number": i,
            "agent": a.get("agent", "unknown"),
            "label": a.get("label", a.get("agent", "unknown")),
            "provider": a.get("provider") or fallback_provider,
            "model_id": a.get("model_id") or fallback_model,
            "started_at": started_str,
            "finished_at": finished_str,
            "duration_seconds": duration,
            "status": stat,
            "error": _attempt_error_text(a),
            "real_request_completed": _is_real_agent_response(a),
            "agent_process_started": _attempt_agent_process_started(a),
            "model_request_sent": _attempt_model_request_sent(a),
            "agent_response_received": _attempt_agent_response_received(a),
            "agent_request_completed": _attempt_agent_request_completed(a),
            "tool_event_observed": bool(a.get("tool_use_observed")) or bool(tool_events),
            "tool_protocol_completion_reported": bool(
                a.get("tool_protocol_completion_reported")
                or a.get("tool_use_verified")  # legacy field name meant ACP-reported completion
            ) or any(
                str(event.get("tool_status", "")).lower() in {"completed", "complete", "success", "done"}
                for event in tool_events
            ),
            "file_editing_verified": bool(
                a.get("file_editing_verified")
                or (isinstance(a.get("file_verification"), dict) and a["file_verification"].get("verified"))
            ),
            "permission_events": a.get("permission_events") or [],
            "handoff_history": handoff_events,
            "next_route_attempted": next_attempted,
            "output_produced": has_output,
        })

    is_running = data.get("status") == "running" and bool(data.get("active_agent"))
    pid = data.get("pid")
    if is_running and (not pid or not is_pid_alive(pid)):
        is_running = False
        current_status = "STALE"
    else:
        current_status = "RUNNING" if is_running else data.get("status", "IDLE").upper()

    return {
        "run_id": data.get("run_id", "latest"),
        "task": data.get("task") or data.get("original_task") or "",
        "status": current_status,
        "active_agent": data.get("active_agent"),
        "active_provider": data.get("active_agent_provider"),
        "active_model_id": data.get("active_agent_model_id"),
        "events": data.get("events", [])[-80:],
        "timeline": timeline,
    }


def format_full_health_report(
    *,
    probe_local_models: bool = False,
    host: Optional[Dict[str, Any]] = None,
    orch: Optional[Dict[str, Any]] = None,
    timeline: Optional[Dict[str, Any]] = None,
) -> str:
    """Generates a complete, beautiful markdown health and status report."""
    host = host if host is not None else get_ide_host_status()
    orch = orch if orch is not None else get_orchestrator_agents_health(probe_local_models=probe_local_models)
    timeline = timeline if timeline is not None else get_timeline_data()

    md = []
    md.append("# ⚡ AI Agent Orchestrator — Complete System Health & Diagnostics\n")
    
    # Section A: IDE Host
    md.append("## A. IDE Host Status (Continue Interface)")
    md.append(f"- **Interface:** `{host['host_interface']}`")
    md.append(f"- **Selected Chat Model:** `{host['selected_model']}`")
    md.append(f"- **Proxy Base URL:** `{host['api_base']}`")
    conn_badge = "🟢 LISTENING" if host['is_online'] else "🔴 OFFLINE"
    md.append(f"- **Local Proxy Listener:** **{conn_badge}**")
    md.append(f"- **MCP Tool Support:** `{host['mcp_support']}`")
    if host.get("last_error"):
        md.append(f"> ⚠️ **Connection Diagnostic:** {host['last_error']}\n")
    else:
        md.append("> The local proxy is listening. This does not prove a live Continue session or a successful provider request.\n")

    # Section B: Orchestrator Agent Status
    md.append("## B. Orchestrator Coding Agents Status (Zero-Cost Cascade)")
    md.append(f"- **Overall System State:** `{orch['status']}`")
    if orch.get("current_agent"):
        md.append(
            f"- **Current Agent:** `{orch['current_agent']}` — `"
            f"{orch.get('current_provider') or 'provider unknown'} / {orch.get('current_model_id') or 'model not reported'}`"
        )
    md.append(f"- **Target Workspace:** `{orch['target_workspace']}`")
    md.append(f"- **Budget Policy:** `{orch['zero_cost_policy']}`\n")

    md.append("| # | Agent Route | Provider / Model ID | Agent Status | Model Status | Agent Process Started | Model Request Sent | Agent Text Received | Valid Agent Response | Tool Event | ACP Tool Completion | File Change Read Back | Last Success | Credential | Latest Error |")
    md.append("| :--- | :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- | :--- |")
    for idx, r in enumerate(orch["routes"], 1):
        if r["status"] == "WORKING":
            stat_color = "🟢"
        elif r["status"] == "NOT CONFIGURED":
            stat_color = "⚪"
        elif r["status"] == "NOT TESTED":
            stat_color = "⚫"
        else:
            stat_color = "🟠"
        diag = (r.get("latest_error") or "—").replace("|", "\\|").replace("\n", " ")
        last_success = str(r.get("last_successful_check") or "Never")
        md.append(
            f"| {idx} | **{r['name']}** | `{r['provider']}` / `{r['model_id']}` | "
            f"{stat_color} `{r['status']}` | `{r['model_status']}` | "
            f"{'YES' if r['agent_process_started'] else 'NO'} | "
            f"{'YES' if r['model_request_sent'] else 'NO'} | "
            f"{'YES' if r['agent_response_received'] else 'NO'} | "
            f"{'YES' if r['real_request_completed'] else 'NO'} | "
            f"{'YES' if r['tool_event_observed'] else 'NO'} | "
            f"{'YES' if r['tool_protocol_completion_reported'] else 'NO'} | "
            f"{'YES' if r['file_editing_verified'] else 'NO'} | `{last_success}` | "
            f"`{r['credential_status']}` | {diag} |"
        )
    md.append("\n`PRESENT` credentials are not proof of authentication. Model Request Sent and Agent Text Received are transport evidence; Valid Agent Response excludes explicit provider-error output. Older responses without a recorded provider and model ID count as agent evidence only, not model health. Tool Event and ACP Tool Completion are protocol evidence reported by the agent; only File Change Read Back checks target bytes against the pre-run snapshot. Local model-only probes are optional and never test tool use or file editing. Cloud routes are never probed by this health report.")

    md.append("\n## B2. Selected Provider Inventory (No Inference Requests)")
    md.append("Catalog discovery is metadata only. It does not prove account eligibility or remaining quota, and discovered models are never enabled automatically.")
    md.append("\n| Provider | Configured route(s) | Advertised free | Account eligibility | Remaining quota | Zero-cost request | Coding tools | Credential presence |")
    md.append("|---|---|---|---|---|---|---|---|")
    for item in orch.get("provider_inventory", []):
        routes_text = ", ".join(
            f"{route.get('name')} / {route.get('model') or 'model pending'}: route {route.get('status')}; "
            f"advertised {route.get('advertised_free_availability')}; account {route.get('account_free_eligibility')}; "
            f"remaining {route.get('remaining_quota') if route.get('remaining_quota') is not None else 'UNKNOWN'}; "
            f"{route.get('quota_note') + '; ' if route.get('quota_note') else ''}"
            f"zero-cost request {'VERIFIED FREE' if route.get('zero_cost_request_verified') else 'NOT TESTED'}; "
            f"coding tools {route.get('tool_execution')}"
            for route in item.get("routes", [])
        ) or "No route configured"
        if item.get("local"):
            credential = "LOCAL"
        elif item.get("credential_present") is None:
            credential = "ACP auth unverified"
        else:
            credential = "PRESENT" if item.get("credential_present") else "MISSING"
        remaining_quota = item.get("remaining_quota")
        if remaining_quota is None:
            remaining_quota = "UNKNOWN"
        md.append(
            f"| {item.get('label')} | {routes_text} | `{item.get('advertised_free_availability', 'NOT TESTED')}` | `{item.get('account_eligibility')}` | "
            f"`{remaining_quota}` | `{item.get('last_zero_cost_request')}` | `{item.get('tool_execution')}` | `{credential}` |"
        )

    performance = orch.get("performance", {})
    md.append("\n## B3. Measured Performance (No prompt or response text stored)")
    md.append(f"- **Recorded attempts:** `{performance.get('attempt_count', 0)}`")
    md.append("| Provider / Model | Attempts | Success rate | Mean latency | Fallbacks | Exact tokens | Estimated tokens | ACP tool events | Read-back file edits |")
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for route in performance.get("routes", []):
        latency = f"{route['mean_latency_seconds']}s" if route.get("mean_latency_seconds") is not None else "unknown"
        tokens = str(route.get("exact_tokens_reported")) if route.get("exact_tokens_reported") is not None else "not reported"
        estimated_tokens = str(route.get("estimated_tokens")) if route.get("estimated_tokens") is not None else "not available"
        md.append(
            f"| {route.get('route')} | {route.get('attempts')} | {route.get('success_rate')} | {latency} | {route.get('fallback_attempts')} | {tokens} | ~{estimated_tokens} | {route.get('tool_events')} | {route.get('verified_file_edits')} |"
        )

    # Section C: Latest Execution Timeline
    md.append("\n## C. Live Automatic-Fallback Timeline")
    md.append(f"- **Run ID:** `{timeline['run_id']}`")
    md.append(f"- **Task Status:** `{timeline['status']}`")
    if timeline.get("active_agent"):
        md.append(
            f"- **Active Agent:** `⚡ {timeline['active_agent']} — "
            f"{timeline.get('active_provider') or 'provider unknown'} / {timeline.get('active_model_id') or 'model not reported'}`"
        )

    if timeline["timeline"]:
        md.append("\n```text")
        md.append(f"RUN: {timeline['run_id']}")
        for att in timeline["timeline"]:
            err_line = f" — {att['error']}" if att['error'] else ""
            dur_line = f" ({att['duration_seconds']}s)" if att['duration_seconds'] > 0 else ""
            identity = f" — {att['provider']} / {att['model_id']}"
            proof = (
                f" [process={'started' if att['agent_process_started'] else 'not started'}, "
                f"request={'sent' if att['model_request_sent'] else 'not sent'}, "
                f"agent-text={'received' if att['agent_response_received'] else 'none'}, "
                f"valid-response={'yes' if att['real_request_completed'] else 'no'}, "
                f"tool-event={'seen' if att['tool_event_observed'] else 'none'}, "
                f"ACP-tool={'reported complete' if att['tool_protocol_completion_reported'] else 'not reported complete'}, "
                f"file-change={'read back' if att['file_editing_verified'] else 'not verified'}]"
            )
            md.append(f"{att['attempt_number']}. {att['agent']}{identity} [{att['status']}]{proof}{dur_line}{err_line}")
        md.append("```")
    else:
        md.append("\n*No recent execution attempts recorded. System is IDLE.*")

    return "\n".join(md)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Show saved Orchestrator health evidence without cloud requests.")
    parser.add_argument(
        "--probe-local-models",
        action="store_true",
        help="Send a short text-only request to enabled local Ollama models; no cloud provider is called.",
    )
    arguments = parser.parse_args()
    print(format_full_health_report(probe_local_models=arguments.probe_local_models))
