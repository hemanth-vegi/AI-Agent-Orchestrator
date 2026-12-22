#!/usr/bin/env python3
"""Model Context Protocol (MCP) stdio server for AI Agent Orchestrator.

Integrates the free-tier-first AI Agent Orchestrator with native IDE coding agents
(such as Cline, Continue, or any MCP-compatible IDE host).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure UTF-8 stdio on Windows
if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

APP_DIR = Path(__file__).resolve().parent
ORCHESTRATOR_PATH = APP_DIR / "orchestrator.py"
CONFIG_PATH = APP_DIR / "config.json"
STATE_DIR = APP_DIR / "state"
LOG_DIR = APP_DIR / "logs"

try:
    import safety_guard
except ImportError:
    safety_guard = None

try:
    import agent_health
except ImportError:
    agent_health = None

try:
    import target_resolver
except ImportError:
    target_resolver = None

# Global lock & active execution tracker to prevent concurrent duplication
_execution_lock = threading.Lock()
_active_run_id: Optional[str] = None
_active_process: Optional[subprocess.Popen[str]] = None
_output_buffers: Dict[str, List[str]] = {}


def log_debug(msg: str) -> None:
    print(f"[ORCHESTRATOR-MCP] {msg}", file=sys.stderr, flush=True)


def get_backend_hash() -> str:
    try:
        return hashlib.sha256(ORCHESTRATOR_PATH.read_bytes()).hexdigest()[:16]
    except Exception:
        return "unknown"


def sanitize_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"(?i)sk-or-v1-[A-Za-z0-9_-]{10,}", "[REDACTED_OPENROUTER_KEY]", text)
    text = re.sub(r"(?i)sk-[A-Za-z0-9_-]{16,}", "[REDACTED_API_KEY]", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1[REDACTED]", text)
    return text


def _load_config_dict() -> Dict[str, Any]:
    for candidate in (CONFIG_PATH, CONFIG_PATH.with_name("config.json.bak")):
        try:
            if candidate.exists():
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}


def resolve_project_path(project_dir: Optional[str] = None) -> Path:
    if project_dir and str(project_dir).strip():
        raw = project_dir.strip()
    else:
        cfg = _load_config_dict()
        raw = cfg.get("project_path", "C:\\Users\\heman\\AI-Agent-Workspace")
    if target_resolver and target_resolver.is_protected_directory(raw):
        raise ValueError("The protected repository is not a valid Orchestrator workspace.")
    target = Path(raw).expanduser().resolve(strict=False)

    danger = str(target).replace("/", "\\").rstrip("\\").lower()
    if danger in {r"c:\windows", r"c:\windows\system32", "c:"} or danger.startswith(r"c:\windows\\"):
        raise ValueError(f"Refusing to execute in Windows system or root drive: {target}")

    if target_resolver and target_resolver.is_blacklisted_directory(target):
        raise ValueError("The requested Orchestrator workspace is a protected or sensitive directory.")
    if target_resolver and target_resolver.is_protected_directory(target):
        raise ValueError("The protected repository is not a valid Orchestrator workspace.")

    if not target.exists():
        raise ValueError(f"Workspace does not exist; no folder was created before task approval: {target}")
    if not target.is_dir():
        raise ValueError(f"Workspace path is not a directory: {target}")

    return target


def extract_changed_files(target_dir: Path) -> List[Dict[str, str]]:
    files = []
    if (target_dir / ".git").exists():
        try:
            p = subprocess.run(
                ["git", "-C", str(target_dir), "status", "--short"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
            if p.returncode == 0 and p.stdout:
                for line in p.stdout.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    parts = line.split(maxsplit=1)
                    if len(parts) == 2:
                        code, relpath = parts
                        status = "modified" if "M" in code else ("added" if "?" in code or "A" in code else "deleted" if "D" in code else "changed")
                        full_path = str(target_dir / relpath)
                        files.append({"path": full_path, "relativePath": relpath, "status": status})
        except Exception:
            pass
    else:
        # Non-git directory fallback (e.g. Desktop): check latest state verification
        state_file = STATE_DIR / "latest.json"
        if state_file.exists():
            try:
                st = json.loads(state_file.read_text(encoding="utf-8-sig"))
                for att in st.get("attempts", []):
                    fv = att.get("file_verification")
                    if isinstance(fv, dict) and fv.get("path"):
                        p_str = fv["path"]
                        try:
                            rel = str(Path(p_str).relative_to(target_dir))
                        except Exception:
                            rel = Path(p_str).name
                        files.append({"path": p_str, "relativePath": rel, "status": "verified"})
            except Exception:
                pass
    return files


def run_orchestrator_task(
    task: str,
    project_dir: Optional[str] = None,
    chat_mode: str = "agent",
    execution_mode: str = "interactive",
    optimize_tier: str = "standard",
    preferred_agent: Optional[str] = None,
    attached_files: Optional[List[Dict[str, Any]]] = None,
    permissions: str = "manual",
    active_file: Optional[Dict[str, Any]] = None,
    explicit_destination: Optional[str] = None,
    confirm: bool = False,
    async_mode: bool = False,
    auto_approve: bool = False,
) -> Dict[str, Any]:
    global _active_run_id, _active_process

    if not task or not task.strip():
        return {"error": "Task prompt cannot be empty."}

    target_ctx: Dict[str, Any] = {}
    if target_resolver:
        cfg = _load_config_dict()
        target_ctx = target_resolver.resolve_target_context(
            task=task.strip(),
            cfg=cfg,
            payload={
                **({"projectDir": project_dir} if project_dir else {}),
                "activeFile": active_file,
                "explicitDestination": explicit_destination,
                "chatMode": chat_mode,
            },
            cli_project_dir=project_dir,
            cli_chat_mode=chat_mode,
        )
        target_project = target_ctx["effective_working_dir"]
        chat_mode = target_ctx["chat_mode"]
    else:
        target_project = resolve_project_path(project_dir)
    run_id = f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.urandom(3).hex()}"

    with _execution_lock:
        if _active_process is not None and _active_process.poll() is None:
            return {
                "error": f"An orchestrator task is already running (Run ID: {_active_run_id}). Please wait for it to finish or cancel it."
            }
        _active_run_id = run_id

    payload_file: Optional[Path] = None
    proc: Optional[subprocess.Popen[str]] = None
    try:
        # Create temporary payload file
        payload_data = {
            "runId": run_id,
            "task": task.strip(),
            "chatMode": chat_mode,
            "executionMode": execution_mode,
            "optimizeTier": optimize_tier,
            "preferredAgent": preferred_agent or "",
            "projectDir": str(target_project),
            "attachedFiles": attached_files or [],
            "activeFile": active_file,
            "explicitDestination": explicit_destination or (str(target_ctx.get("effective_target_file")) if target_ctx.get("effective_target_file") else None),
            "uiMode": True,
            "confirm": bool(confirm or auto_approve),
            "auto_approve": bool(auto_approve),
            "permissions": permissions,
        }

        temp_fd, temp_path = tempfile.mkstemp(prefix=f"orchestrator-payload-{run_id}-", suffix=".json")
        os.close(temp_fd)
        payload_file = Path(temp_path)
        payload_file.write_text(json.dumps(payload_data, indent=2, ensure_ascii=False), encoding="utf-8")

        cmd = [
            sys.executable,
            "-u",
            str(ORCHESTRATOR_PATH),
            "--task-file",
            str(payload_file),
            "--ui-mode",
        ]
        if confirm or auto_approve:
            cmd.append("--confirm")
        if auto_approve:
            cmd.extend(["--yes", "--auto-approve"])
        if preferred_agent:
            if preferred_agent.strip().lower() == "cline-ollama-coder" and (confirm or auto_approve):
                cmd.extend(["--agent", "cline-ollama-coder"])
            else:
                cmd.extend(["--preferred-agent", preferred_agent.strip()])

        log_debug(f"Launching orchestrator task {run_id} in {target_project}")
        output_lines: List[str] = []
        _output_buffers[run_id] = output_lines

        env = os.environ.copy()
        env["ORCHESTRATOR_PAYLOAD_FILE"] = str(payload_file)
        if auto_approve:
            env["ORCHESTRATOR_AUTO_APPROVE"] = "1"
        else:
            env.pop("ORCHESTRATOR_AUTO_APPROVE", None)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"

        proc = subprocess.Popen(
            cmd,
            cwd=str(APP_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            env=env,
        )
        _active_process = proc

        def _monitor_output():
            nonlocal output_lines
            try:
                if proc.stdout:
                    for raw_line in proc.stdout:
                        line = raw_line.rstrip("\r\n")
                        if "Type APPLY to start task" in line or "Type APPLY to resume" in line:
                            output_lines.append(
                                "[Approval required] This MCP connection cannot collect task-start approval. No agent was launched."
                            )
                            if not safety_guard or not safety_guard.defer_unattended_approval(proc.stdin):
                                proc.kill()
                                break
                            continue

                        if '"type": "ui_prompt"' in line:
                            output_lines.append(
                                "[Approval required] This MCP connection cannot collect one-time tool approval. No tool action was executed."
                            )
                            if not safety_guard or not safety_guard.defer_unattended_approval(proc.stdin):
                                proc.kill()
                                break
                            continue

                        output_lines.append(sanitize_text(line))
            except Exception as e:
                output_lines.append(f"[Monitor error: {e}]")

        if async_mode:
            def _async_worker():
                global _active_process, _active_run_id
                try:
                    _monitor_output()
                    proc.wait(timeout=900)
                except Exception:
                    pass
                finally:
                    with _execution_lock:
                        _active_process = None
                        _active_run_id = None
                    try:
                        if payload_file.exists():
                            payload_file.unlink()
                    except Exception:
                        pass

            monitor_thread = threading.Thread(target=_async_worker, daemon=True)
            monitor_thread.start()

            return {
                "runId": run_id,
                "status": "running",
                "targetProject": str(target_project),
                "async": True,
                "proxyUrl": "http://127.0.0.1:8765/v1",
                "message": "Task launched asynchronously via Antigravity architecture to prevent MCP timeout (-32001). Monitor progress with orchestrator_get_status or orchestrator_get_output.",
                "summary": f"### 🚀 AI Agent Orchestrator Task Started (Async Antigravity Route)\n- **Run ID:** `{run_id}`\n- **Target Workspace:** `{target_project}`\n- **Status:** `running`\n- **Streaming Proxy:** `http://127.0.0.1:8765/v1`\n\n*Task is executing asynchronously in the background. Inferences continue without severing connection windows. Use `orchestrator_get_status` and `orchestrator_get_output` to check progress.*"
            }

        _monitor_output()
        returncode = proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        if proc:
            proc.kill()
        returncode = -1
        output_lines.append("\n[ERROR] Task execution timed out after 600 seconds.")
    except Exception as exc:
        returncode = -1
        output_lines.append(f"\n[ERROR] Execution failed: {exc}")
    finally:
        if not async_mode or proc is None:
            with _execution_lock:
                _active_process = None
                _active_run_id = None
            if payload_file is not None:
                try:
                    if payload_file.exists():
                        payload_file.unlink()
                except Exception:
                    pass

    # Read latest state file if available
    latest_state: Dict[str, Any] = {}
    state_file = STATE_DIR / "latest.json"
    if state_file.exists():
        try:
            latest_state = json.loads(state_file.read_text(encoding="utf-8-sig"))
        except Exception:
            pass
    launched_pid = getattr(locals().get("proc"), "pid", None)
    if not launched_pid or latest_state.get("pid") != launched_pid:
        # Do not attach an older run's result to this request.
        latest_state = {}

    changed_files = extract_changed_files(target_project)
    attempts = latest_state.get("attempts", [])
    overall_status = latest_state.get("status", "completed" if returncode == 0 else "failed")
    if target_ctx.get("effective_target_file"):
        expected_target = str(target_ctx["effective_target_file"])
        for attempt in reversed(attempts):
            verification = attempt.get("file_verification")
            if isinstance(verification, dict) and verification.get("path") == expected_target:
                target_ctx["file_verification"] = verification
                break

    # Format human-readable response for IDE agent
    response_parts = [
        f"### AI Agent Orchestrator Run Summary",
        f"- **Run ID:** `{run_id}`",
        f"- **Target Workspace:** `{target_project}`",
        f"- **Status:** `{overall_status}` (Exit code: {returncode})",
        f"- **Backend:** `orchestrator.py` (SHA256: `{get_backend_hash()}`)",
    ]
    if target_resolver and target_ctx:
        response_parts.append(f"\n**Destination Resolution & Verification:**\n```\n{target_resolver.format_destination_summary(target_ctx, before_exec=False)}\n```")

    if attempts:
        response_parts.append("\n**Agent Cascade & Attempts:**")
        for i, a in enumerate(attempts, 1):
            agent_name = a.get("agent", "unknown")
            outcome = a.get("outcome", "unknown")
            error = a.get("error", "")
            err_note = f" -- *Error: {error}*" if error else ""
            response_parts.append(f"{i}. **{agent_name}** -> `{outcome}`{err_note}")

    if overall_status == "needs_user":
        response_parts.append(
            "\n**Approval required:** no unattended action was approved. Use Orchestrator Chat to review and approve one-time actions."
        )

    if changed_files:
        response_parts.append("\n**Current Working Tree Changes (may predate this task):**")
        for f in changed_files:
            response_parts.append(f"- `[{f['status']}]` `{f['path']}`")
    else:
        response_parts.append("\n*No current working tree changes were found.*")

    # Extract final agent response or summary
    last_response = ""
    for a in reversed(attempts):
        if a.get("response"):
            last_response = a.get("response", "")
            break

    if last_response:
        response_parts.append(f"\n**Agent Output:**\n\n{last_response}")
    elif output_lines:
        tail = "\n".join(output_lines[-40:])
        response_parts.append(f"\n**Execution Log (Last 40 lines):**\n```\n{tail}\n```")

    return {
        "runId": run_id,
        "status": overall_status,
        "returncode": returncode,
        "targetProject": str(target_project),
        "attempts": attempts,
        "changedFiles": changed_files,
        "summary": "\n".join(response_parts),
    }


def get_orchestrator_status(run_id: Optional[str] = None) -> Dict[str, Any]:
    if agent_health:
        host = agent_health.get_ide_host_status()
        agents = agent_health.get_orchestrator_agents_health()
        timeline = agent_health.get_timeline_data(run_id)
        return {
            "status": agents.get("status", "IDLE"),
            "host": host,
            "agents": agents,
            "timeline": timeline,
            "summaryMarkdown": agent_health.format_full_health_report(),
        }

    state_file = STATE_DIR / "latest.json"
    if run_id:
        for candidate_log in (LOG_DIR / f"run-{run_id}.json", LOG_DIR / f"{run_id}.json"):
            if candidate_log.exists():
                state_file = candidate_log
                break

    if not state_file.exists():
        return {"status": "no_runs_found", "message": "No orchestrator runs recorded yet."}

    try:
        data = json.loads(state_file.read_text(encoding="utf-8-sig"))
        return {
            "status": data.get("status", "unknown"),
            "runId": data.get("run_id", "latest"),
            "targetProject": data.get("project_path", ""),
            "activeTask": data.get("active_task", ""),
            "attempts": data.get("attempts", []),
            "currentAgent": data.get("active_agent", None),
            "currentAgentLabel": data.get("active_agent_label", None),
            "currentAttemptNumber": data.get("active_attempt_number", None),
            "currentAgentStartedAt": data.get("active_agent_started_at", None),
        }
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def get_orchestrator_output(run_id: Optional[str] = None, max_lines: int = 100) -> Dict[str, Any]:
    lines = []
    if run_id and run_id in _output_buffers:
        lines = _output_buffers[run_id]
    elif _output_buffers:
        # Get the latest buffer
        lines = list(_output_buffers.values())[-1]

    if not lines:
        return {"output": "(No active in-memory log buffer available for this run.)"}

    selected = lines[-max_lines:] if max_lines > 0 else lines
    return {"output": "\n".join(selected), "totalLines": len(lines)}


def cancel_orchestrator_run() -> Dict[str, Any]:
    global _active_process, _active_run_id
    with _execution_lock:
        active_id = _active_run_id
        if _active_process is not None and _active_process.poll() is None:
            try:
                if os.name == "nt":
                    # terminate() alone would leave the agent processes the orchestrator started.
                    subprocess.run(
                        ["taskkill", "/PID", str(_active_process.pid), "/T", "/F"],
                        capture_output=True, stdin=subprocess.DEVNULL, check=False, timeout=5,
                    )
                else:
                    _active_process.terminate()
                _active_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                _active_process.kill()
            _active_process = None
            _active_run_id = None
            return {"cancelled": True, "runId": active_id, "message": f"Run {active_id} was successfully terminated."}
        _active_process = None
        _active_run_id = None
        return {"cancelled": False, "message": "No active orchestrator task is currently running."}


def get_backend_info() -> Dict[str, Any]:
    cfg = _load_config_dict()
    agent_count = len(cfg.get("agents", [])) if isinstance(cfg.get("agents"), list) else 0

    return {
        "backendPath": str(ORCHESTRATOR_PATH),
        "sha256": get_backend_hash(),
        "pythonExecutable": sys.executable,
        "appDir": str(APP_DIR),
        "configPath": str(CONFIG_PATH),
        "configuredAgentsCount": agent_count,
        "zeroCostPolicy": "Enforced (₹0 budget, no paid fallback)",
        "supportedHosts": ["Cline", "Continue", "Copilot Agent (via MCP)", "Custom Extension"],
    }


# =====================================================================
# MCP PROTOCOL IMPLEMENTATION (JSON-RPC 2.0 over stdio)
# =====================================================================

TOOLS_SPEC = [
    {
        "name": "orchestrator_run_task",
        "description": "Run a task through the single AI Agent Orchestrator route. This MCP connection cannot collect interactive approval, so tasks pause at start or tool approval without executing unapproved actions. Use Orchestrator Chat for interactive edits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "The exact natural language coding task or instructions for the orchestrator agents.",
                },
                "project_dir": {
                    "type": "string",
                    "description": "Target workspace directory where files will be created or edited. Defaults to C:\\Users\\heman\\AI-Agent-Workspace.",
                },
                "chat_mode": {
                    "type": "string",
                    "enum": ["agent", "ask"],
                    "default": "agent",
                    "description": "Mode of execution: 'agent' (full autonomous coding and edits) or 'ask' (read-only analysis).",
                },
                "execution_mode": {
                    "type": "string",
                    "enum": ["interactive", "plan"],
                    "default": "interactive",
                    "description": "Execution strategy. Automatic approvals are disabled.",
                },
                "optimize_tier": {
                    "type": "string",
                    "enum": ["standard", "high", "max"],
                    "default": "standard",
                    "description": "Model optimization tier.",
                },
                "preferred_agent": {
                    "type": "string",
                    "description": "Optional agent name/alias to prioritize in the fallback lineup.",
                },
                "attached_files": {
                    "type": "array",
                    "description": "Optional list of context files attached by the IDE agent [{path, content, selection}].",
                    "items": {"type": "object"},
                },
                "active_file": {
                    "type": "object",
                    "description": "Active file open in the IDE editor {fsPath, isUntitled, content, selection}.",
                },
                "explicit_destination": {
                    "type": "string",
                    "description": "Optional explicit target file or folder path.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Explicitly confirm start of task execution. Defaults to false (waiting for user approval).",
                    "default": False,
                },
                "auto_approve": {
                    "type": "boolean",
                    "description": "Auto-approve file actions and tool executions for unattended execution.",
                    "default": False,
                },
                "async_mode": {
                    "type": "boolean",
                    "description": "Run task asynchronously in background to avoid MCP request timeouts (-32001). Check status via orchestrator_get_status.",
                    "default": False,
                },
            },
            "required": ["task"],
        },
    },
    {
        "name": "orchestrator_get_status",
        "description": "Retrieve the current or latest run status, active agent, attempt cascade history, and outcome from the orchestrator.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "Optional specific run ID to check. If omitted, checks latest run.",
                }
            },
        },
    },
    {
        "name": "orchestrator_get_output",
        "description": "Retrieve sanitized execution log output and diagnostics from an orchestrator run.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "Optional specific run ID. If omitted, returns latest.",
                },
                "max_lines": {
                    "type": "integer",
                    "default": 100,
                    "description": "Maximum output lines to return.",
                },
            },
        },
    },
    {
        "name": "orchestrator_get_changed_files",
        "description": "List files created, modified, or deleted in the target workspace during orchestrator task execution.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_dir": {
                    "type": "string",
                    "description": "Target workspace directory. Defaults to C:\\Users\\heman\\AI-Agent-Workspace.",
                }
            },
        },
    },
    {
        "name": "orchestrator_cancel",
        "description": "Cancel or terminate the currently active orchestrator run.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "orchestrator_get_health",
        "description": "Inspect system health and saved attempt evidence without cloud requests. Optionally probe enabled local Ollama models only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "probe_local_models": {
                    "type": "boolean",
                    "description": "Send a short text-only request to each enabled local Ollama model. Does not call cloud providers.",
                    "default": False,
                }
            },
        },
    },
    {
        "name": "orchestrator_get_backend_info",
        "description": "Get diagnostic information about the orchestrator backend, Python executable, script SHA-256 hash, and zero-cost policy.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def handle_tool_call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if name == "orchestrator_run_task":
        res = run_orchestrator_task(
            task=args.get("task", ""),
            project_dir=args.get("project_dir"),
            chat_mode=args.get("chat_mode", "agent"),
            execution_mode=args.get("execution_mode", "interactive"),
            optimize_tier=args.get("optimize_tier", "standard"),
            preferred_agent=args.get("preferred_agent"),
            attached_files=args.get("attached_files"),
            active_file=args.get("active_file") or args.get("activeFile"),
            explicit_destination=args.get("explicit_destination") or args.get("explicitDestination"),
            confirm=bool(args.get("confirm", False)),
            async_mode=bool(args.get("async_mode", False)),
            auto_approve=bool(args.get("auto_approve", False)),
        )
        if "error" in res:
            return {"content": [{"type": "text", "text": f"Error: {res['error']}"}], "isError": True}
        return {"content": [{"type": "text", "text": res.get("summary", json.dumps(res, indent=2))}], "isError": False}

    elif name == "orchestrator_get_status":
        res = get_orchestrator_status(run_id=args.get("run_id"))
        text = json.dumps(res, indent=2, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    elif name == "orchestrator_get_health":
        if agent_health:
            report = agent_health.format_full_health_report(
                probe_local_models=args.get("probe_local_models") is True
            )
        else:
            report = "Agent health module unavailable."
        return {"content": [{"type": "text", "text": report}], "isError": False}

    elif name == "orchestrator_get_output":
        res = get_orchestrator_output(run_id=args.get("run_id"), max_lines=int(args.get("max_lines", 100)))
        return {"content": [{"type": "text", "text": res.get("output", "")}], "isError": False}

    elif name == "orchestrator_get_changed_files":
        target = resolve_project_path(args.get("project_dir"))
        files = extract_changed_files(target)
        if not files:
            return {"content": [{"type": "text", "text": f"No changed files found in {target}"}], "isError": False}
        lines = [f"- `[{f['status']}]` `{f['path']}`" for f in files]
        return {"content": [{"type": "text", "text": f"**Changed Files in `{target}`:**\n" + "\n".join(lines)}], "isError": False}

    elif name == "orchestrator_cancel":
        res = cancel_orchestrator_run()
        return {"content": [{"type": "text", "text": json.dumps(res, indent=2)}], "isError": False}

    elif name == "orchestrator_get_backend_info":
        info = get_backend_info()
        return {"content": [{"type": "text", "text": json.dumps(info, indent=2)}], "isError": False}

    else:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}


def send_response(response: Dict[str, Any]) -> None:
    raw = json.dumps(response, ensure_ascii=False)
    sys.stdout.write(raw + "\n")
    sys.stdout.flush()


def run_mcp_server() -> None:
    log_debug("AI Agent Orchestrator MCP stdio server started.")
    while True:
        req_id = None
        try:
            line = sys.stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue

            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                log_debug(f"Invalid JSON received: {exc}")
                continue

            req_id = request.get("id")
            method = request.get("method")
            params = request.get("params", {})

            if method == "initialize":
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {
                            "tools": {}
                        },
                        "serverInfo": {
                            "name": "ai-agent-orchestrator",
                            "version": "1.0.0",
                        },
                    },
                })
            elif method == "notifications/initialized":
                # Notification, no response needed
                log_debug("Client initialized handshake complete.")
            elif method == "ping":
                send_response({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": TOOLS_SPEC
                    },
                })
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments", {})
                result = handle_tool_call(tool_name, tool_args)
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": result,
                })
            else:
                if req_id is not None:
                    send_response({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32601,
                            "message": f"Method not found: {method}",
                        },
                    })
        except Exception as exc:
            log_debug(f"Unhandled error in MCP loop: {exc}")
            if req_id is not None:
                send_response({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": sanitize_text(str(exc))},
                })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Orchestrator MCP stdio server")
    parser.add_argument("--test-call", help="Test a tool call locally (offline)", choices=["info", "status", "cancel"])
    cli_args = parser.parse_args()

    if cli_args.test_call == "info":
        print(json.dumps(get_backend_info(), indent=2))
        sys.exit(0)
    elif cli_args.test_call == "status":
        print(json.dumps(get_orchestrator_status(), indent=2))
        sys.exit(0)
    elif cli_args.test_call == "cancel":
        print(json.dumps(cancel_orchestrator_run(), indent=2))
        sys.exit(0)

    run_mcp_server()
