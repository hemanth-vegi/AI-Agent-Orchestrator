#!/usr/bin/env python3
"""Unified Target and Destination Resolver for AI Agent Orchestrator.

Implements proper IDE coding agent file and project handling:
1. Active editor file edits target the actual editor file (with unsaved buffer & selection).
2. Untitled editor documents are populated via chat without creating files on disk.
3. Chat/explanation requests return text in chat without creating unnecessary files.
4. Explicit paths (e.g. C:\\Users\\heman\\OneDrive\\Desktop\\example.py or Desktop) override default workspaces.
5. Workspace switching automatically updates current project context.
6. Clearly distinguishes: Active Editor, Current Workspace, Configured Default, and Explicit Destination.
7. Strict blacklist: Never infer .continue, user home (C:\\Users\\heman), AppData roots, or system dirs as project destinations.
8. Verifies and displays effective destination before and after execution.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import workspace_guard

ORCH_SOURCE_DIR = Path(__file__).resolve().parent

_PROJECT_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "requirements.txt",
    "setup.py",
    "Cargo.toml",
    "go.mod",
    "tsconfig.json",
    "Makefile",
)


class ExplicitWorkspaceError(ValueError):
    """Raised when an explicitly selected workspace is not safe to use."""


def is_protected_directory(path: str | Path | None) -> bool:
    if path is None:
        return False
    try:
        return workspace_guard.is_protected_repository(path)
    except (OSError, RuntimeError, ValueError):
        return True


def _is_windows_system_or_root(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=False)
        if resolved == Path(resolved.anchor):
            return True
        system_roots = (
            Path(os.environ.get("WINDIR", r"C:\Windows")),
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        )
        return any(workspace_guard.is_within_workspace(resolved, root) for root in system_roots)
    except (OSError, RuntimeError, ValueError):
        return True


def validate_workspace_directory(raw_path: Any, *, label: str = "Explicit project directory") -> Path:
    """Resolve and validate a workspace; invalid explicit roots never fall back."""
    clean_path = str(raw_path).strip() if raw_path is not None else ""
    if not clean_path:
        raise ExplicitWorkspaceError(f"{label} was specified but was empty or unset.")
    try:
        candidate = Path(expand_env(clean_path)).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExplicitWorkspaceError(f"{label} is invalid: {exc}") from exc

    if is_protected_directory(clean_path) or is_protected_directory(candidate):
        raise ExplicitWorkspaceError(f"The protected repository; access forbidden: {candidate}")
    if _is_windows_system_or_root(candidate):
        raise ExplicitWorkspaceError(f"Refusing to execute in Windows system or root drive: {candidate}")
    if is_blacklisted_directory(candidate):
        raise ExplicitWorkspaceError(f"{label} is a forbidden system or configuration directory: {candidate}")
    if not candidate.exists() or not candidate.is_dir():
        raise ExplicitWorkspaceError(f"{label} does not exist or is not a directory: {candidate}")
    return candidate


def _infer_workspace_root_for_file(
    file_path: Path, current_workspace: Optional[Path] = None
) -> Path:
    """Resolve the enclosing project root for an explicit target file when present."""
    parent_dir = file_path.parent
    if current_workspace:
        try:
            file_path.resolve(strict=False).relative_to(current_workspace.resolve(strict=False))
            if not is_blacklisted_directory(current_workspace):
                return current_workspace
        except Exception:
            pass

    cur = parent_dir
    for _ in range(5):
        if is_blacklisted_directory(cur):
            break
        try:
            if any((cur / marker).exists() for marker in _PROJECT_MARKERS):
                return cur
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return parent_dir


def expand_env(value: str) -> str:
    """Expands environment variables and user home shortcuts."""
    return os.path.expandvars(os.path.expanduser(str(value)))


def get_desktop_dir() -> Path:
    """Returns the user's effective Desktop directory (OneDrive Desktop if present, else standard Desktop)."""
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                reg_val, _ = winreg.QueryValueEx(key, "Desktop")
                if reg_val:
                    expanded = Path(os.path.expandvars(str(reg_val))).expanduser()
                    if expanded.exists():
                        return expanded.resolve()
        except Exception:
            pass
    for env_key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        od_root = os.environ.get(env_key, "").strip()
        if od_root:
            od_desktop = Path(od_root).expanduser() / "Desktop"
            if od_desktop.exists():
                return od_desktop.resolve()
    home = Path.home()
    onedrive_desktop = home / "OneDrive" / "Desktop"
    std_desktop = home / "Desktop"
    if onedrive_desktop.exists():
        return onedrive_desktop.resolve()
    return std_desktop.resolve()


def get_downloads_dir() -> Path:
    """Returns the user's effective Downloads directory.

    Prefers the Windows Shell Folders registry value for Downloads
    ({374DE290-123F-4565-9164-39C4925E467B}, then the literal "Downloads"
    alias) and falls back to Path.home()/Downloads on any failure.
    """
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                for value_name in ("{374DE290-123F-4565-9164-39C4925E467B}", "Downloads"):
                    try:
                        reg_val, _ = winreg.QueryValueEx(key, value_name)
                    except OSError:
                        continue
                    if reg_val:
                        expanded = Path(os.path.expandvars(str(reg_val))).expanduser()
                        if expanded.exists() and expanded.is_dir():
                            return expanded.resolve()
        except Exception:
            pass
    return (Path.home() / "Downloads").resolve()


def is_blacklisted_directory(p: Optional[Path]) -> bool:
    """Checks if a directory is a system, config, or user root that should never be a project destination."""
    if p is None:
        return True
    if is_protected_directory(p):
        return True
    try:
        norm_res = os.path.normcase(os.path.normpath(str(p.resolve())))
        home_path = os.path.normcase(os.path.normpath(str(Path.home().resolve())))

        # Direct user home (e.g. C:\Users\heman) is NEVER a project root
        if norm_res == home_path:
            return True

        # .continue configuration directory and subdirectories
        cont_dir = os.path.normcase(os.path.normpath(str(Path.home() / ".continue")))
        if norm_res == cont_dir or norm_res.startswith(cont_dir + os.sep) or norm_res.startswith(cont_dir + "/"):
            return True

        # .cline configuration directory and subdirectories
        cline_dir = os.path.normcase(os.path.normpath(str(Path.home() / ".cline")))
        if norm_res == cline_dir or norm_res.startswith(cline_dir + os.sep) or norm_res.startswith(cline_dir + "/"):
            return True

        # AppData stores application credentials/configuration, not user projects.
        appdata = os.path.normcase(os.path.normpath(str(Path.home() / "AppData")))
        if norm_res == appdata or norm_res.startswith(appdata + os.sep) or norm_res.startswith(appdata + "/"):
            temp_dir = os.path.normcase(os.path.normpath(os.environ.get("TEMP", "")))
            if temp_dir and (norm_res == temp_dir or norm_res.startswith(temp_dir + os.sep)):
                return False
            return True

        vscode_data = os.path.normcase(os.path.normpath(str(Path.home() / "AppData" / "Roaming" / "Code")))
        if norm_res == vscode_data or norm_res.startswith(vscode_data + os.sep) or norm_res.startswith(vscode_data + "/"):
            return True

        # Root drive (C:\, D:\)
        resolved_p = p.resolve()
        if len(resolved_p.parts) <= 1 or norm_res in {"c:", "c:\\", "c:/", "d:", "d:\\", "d:/"}:
            return True
    except Exception:
        # A path that cannot be resolved is not safe to use as a destination.
        return True
    return False


def is_reference_only_path(task: str, match_start: int, match_end: int) -> bool:
    """Checks if a path mention in task is an inspection/reading reference rather than an output target."""
    lookback_start = max(0, match_start - 500)
    window = task[lookback_start:match_start].lower()
    ref_indicators = [
        "inspect:", "inspect\n", "inspect ", "check:", "check\n", "examine:", "examine\n",
        "look at:", "look at\n", "read:", "read\n", "view:", "view\n",
        "problem 1:", "problem 2:", "problem:", "error in:", "error in\n",
        "reference:", "input:", "source:", "files to inspect"
    ]
    for ind in ref_indicators:
        idx = window.rfind(ind)
        if idx != -1:
            sub = window[idx:]
            if not any(ci in sub for ci in ["create", "save to", "save in", "destination", "output to"]):
                return True
    return False


def has_destination_context(task: str, match_start: int, match_end: int) -> bool:
    """Checks if a path has immediate keywords indicating creation or destination intent."""
    w_start = max(0, match_start - 100)
    w_end = min(len(task), match_end + 100)
    window = task[w_start:w_end].lower()
    dest_words = [
        "create", "save to", "save in", "save as", "save location", "destination",
        "write to", "output to", "target", "directly in", "directly at", "into file"
    ]
    return any(dw in window for dw in dest_words)


def detect_explicit_path(task: str) -> Optional[Path]:
    """Detects an explicit absolute file path in the user task prompt."""
    if not task:
        return None

    # Priority 1: Explicit destination or edit keywords followed by path
    dest_patterns = [
        r'(?:save\s+(?:to|in|as|location\s*\(?mandatory\)?)\s*[:=]?\s*|destination\s*[:=]\s*|create\s+(?:a\s+)?(?:new\s+)?(?:file\s+)?(?:at|in)?\s*|write\s+(?:to\s+)?|output\s+(?:to\s+)?|edit\s+(?:file\s+)?|modify\s+(?:file\s+)?|update\s+(?:file\s+)?|fix\s+(?:file\s+)?|patch\s+(?:file\s+)?)(["\']?[A-Za-z]:[\\/][^"\'*?<>|\r\n\t\s,;]+?\.[a-zA-Z0-9_]{1,6}["\']?)',
        r'(?:save\s+(?:to|in|as)\s*[:=]?\s*|destination\s*[:=]\s*|create\s+(?:a\s+)?(?:new\s+)?(?:file\s+)?(?:at|in)?\s*|write\s+(?:to\s+)?|output\s+(?:to\s+)?|edit\s+(?:file\s+)?|modify\s+(?:file\s+)?|update\s+(?:file\s+)?|fix\s+(?:file\s+)?|patch\s+(?:file\s+)?)(["\']?(?:~[\\/]|Desktop[\\/]|OneDrive[\\/]Desktop[\\/])[^"\'*?<>|\r\n\t\s,;]+?\.[a-zA-Z0-9_]{1,6}["\']?)',
    ]
    for pat in dest_patterns:
        m = re.search(pat, task, re.IGNORECASE)
        if m and not is_reference_only_path(task, m.start(), m.end()):
            raw = m.group(1).strip("\"'").rstrip(".,;:)]}")
            try:
                if raw.lower().startswith(("~", "desktop", "onedrive")):
                    filename = Path(raw.replace("/", "\\")).name
                    p = (get_desktop_dir() / filename).resolve()
                else:
                    p = Path(raw).resolve()
                if not p.is_dir() and not is_blacklisted_directory(p) and not is_blacklisted_directory(p.parent):
                    return p
            except Exception:
                pass

    # Priority 2: Quoted Windows paths (not reference-only)
    for m in re.finditer(r'["\']([A-Za-z]:[\\/][^"\'*?<>|\r\n]+?\.[a-zA-Z0-9_]{1,6})["\']', task):
        if is_reference_only_path(task, m.start(), m.end()):
            continue
        try:
            p = Path(m.group(1).strip()).resolve()
            if not p.is_dir() and not is_blacklisted_directory(p) and not is_blacklisted_directory(p.parent):
                return p
        except Exception:
            pass

    # Priority 3: Desktop shortcuts with destination context
    m_desktop = re.search(
        r'(?:~[\\/]|Desktop[\\/]|OneDrive[\\/]Desktop[\\/])([^"\'*?<>|\r\n\t ]+?\.[a-zA-Z0-9_]{1,6})',
        task,
        re.IGNORECASE,
    )
    if m_desktop and not is_reference_only_path(task, m_desktop.start(), m_desktop.end()):
        try:
            target_dir = get_desktop_dir()
            filename = Path(m_desktop.group(0).replace("/", "\\")).name
            cand = (target_dir / filename).resolve()
            if not is_blacklisted_directory(cand) and not is_blacklisted_directory(cand.parent):
                return cand
        except Exception:
            pass

    # Priority 4: Short prompt with single unquoted absolute path (e.g. "Run test on C:\path\test.py")
    if len(task.splitlines()) <= 3:
        for m in re.finditer(r'\b([A-Za-z]:[\\/][^"\'*?<>|\r\n\t\s,;]+?\.[a-zA-Z0-9_]{1,6})\b', task):
            if is_reference_only_path(task, m.start(), m.end()):
                continue
            cand = m.group(1).strip().rstrip(".,;:)]}")
            try:
                p = Path(cand).resolve()
                if p.is_dir() or is_blacklisted_directory(p) or is_blacklisted_directory(p.parent):
                    continue
                if p.name.lower() in {"config.json", "config.yaml", "settings.json", "package.json", "permissions.yaml"}:
                    continue
                return p
            except Exception:
                pass

    return None


def detect_explicit_directory(task: str) -> Optional[Path]:
    """Detects an explicit directory specified in the task prompt (e.g. Save location: C:\\...\\Desktop, In C:\\CloudLab\\mybot)."""
    if not task:
        return None

    # Priority patterns: save location, directory, workspace, in/under/at/inside
    dest_patterns = [
        r'(?:save\s+(?:location\s*\(?mandatory\)?|directory|folder|to|in)\s*[:=]?\s*|destination\s*[:=]\s*|target\s+(?:directory|workspace)\s*[:=]\s*|workspace\s*[:=]\s*|create\s+in\s*[:=]?\s*|directly\s+in\s*[:=]?\s*|\b(?:in|under|at|inside|targeting)\s+)(["\']?[A-Za-z]:[\\/][^"\'*?<>|\r\n\t\s,;]+["\']?)',
        r'(?:save\s+(?:to|in|location)\s*[:=]?\s*|destination\s*[:=]\s*|create\s+in\s*[:=]?\s*)(["\']?(?:~[\\/]|Desktop|OneDrive[\\/]Desktop)["\']?)',
    ]
    for pat in dest_patterns:
        m = re.search(pat, task, re.IGNORECASE)
        if m:
            raw = m.group(1).strip("\"'").rstrip(".,;:)]}")
            if "desktop" in raw.lower():
                return get_desktop_dir()
            try:
                p = Path(raw).resolve()
                if not is_blacklisted_directory(p):
                    if p.is_dir() or not p.suffix:
                        return p
            except Exception:
                pass

    # Generic absolute Windows directory path scanner in the prompt
    for m in re.finditer(r'(["\']?([A-Za-z]:[\\/][^"\'*?<>|\r\n\t\s,;]+)["\']?)', task):
        raw = m.group(2).strip("\"'").rstrip(".,;:)]}")
        try:
            p = Path(raw).resolve()
            if not is_blacklisted_directory(p) and p.exists() and p.is_dir():
                return p
        except Exception:
            pass

    # Look for natural-language destination phrases like "on my Desktop",
    # "directly on my Desktop", "in my Downloads", "save to Downloads (folder)".
    if re.search(
        r"\b(?:on|to|in|onto|into|save\s+to)\s+(?:my\s+)?desktop(?:\s+folder|\s+directory)?\b",
        task,
        re.IGNORECASE,
    ):
        return get_desktop_dir()
    if re.search(
        r"\b(?:on|to|in|onto|into|save\s+to)\s+(?:my\s+)?downloads(?:\s+folder|\s+directory)?\b",
        task,
        re.IGNORECASE,
    ):
        return get_downloads_dir()

    return None


def detect_requested_filename(task: str) -> Optional[str]:
    """Extracts a requested filename ONLY when the user explicitly asked to create, write, or save a file."""
    if not task:
        return None

    patterns = [
        r'(?:create|make|write|generate|add)\s+(?:a\s+)?(?:new\s+)?(?:file\s+)?(?:called\s+|named\s+)?["\'`]?([a-zA-Z0-9_\-]+\.[a-zA-Z0-9_]{1,6})["\'`]?',
        r'(?:create|make|write|generate)\s+["\'`]?([a-zA-Z0-9_\-]+\.[a-zA-Z0-9_]{1,6})["\'`]?',
        r'(?:file\s+)?(?:named|called)\s+["\'`]?([a-zA-Z0-9_\-]+\.[a-zA-Z0-9_]{1,6})["\'`]?',
        r'(?:save\s+(?:to|in|as))\s+["\'`]?([a-zA-Z0-9_\-]+\.[a-zA-Z0-9_]{1,6})["\'`]?',
        r'(?:save|write)\s+["\'`]?([a-zA-Z0-9_\-]+\.[a-zA-Z0-9_]{1,6})["\'`]?\s+(?:to|in|on|into)\s+(?:my\s+)?(?:desktop|downloads)\b',
        r'(?:put|place)\s+["\'`]?([a-zA-Z0-9_\-]+\.[a-zA-Z0-9_]{1,6})["\'`]?\s+(?:on|in|to|into)\s+(?:my\s+)?(?:desktop|downloads)\b',
    ]
    for pat in patterns:
        m = re.search(pat, task, re.IGNORECASE)
        if m:
            fname = m.group(1).strip()
            # Exclude known false positives
            if fname.lower() not in {"config.json", "config.yaml", "settings.json", "package.json", "latest.json", "permissions.yaml"}:
                return fname

    return None


def is_explanation_or_query_only(task: str, active_file: Optional[Dict[str, Any]] = None) -> bool:
    """Determine whether a prompt should be handled as read-only chat."""
    if not task:
        return False
    t = task.strip().lower()

    # If an explicit absolute path or directory was given, it's not query-only
    if detect_explicit_path(task) or detect_explicit_directory(task):
        return False

    # Explicit file intent takes precedence over generic query words that may
    # appear in an instruction or orchestration completion marker.
    file_intent_keywords = [
        "create file", "create a file", "new file", "write a file", "save to", "save in",
        "make a file", "add a file", "touch ", "into file",
        "edit file", "modify file", "fix file", "update file", "refactor file",
        "in file", "in math_demo", "add a test", "implement in",
        "pytest", "run test", "run pytest"
    ]
    if any(kw in t for kw in file_intent_keywords):
        return False

    normalized = re.sub(r"\s+", " ", t).strip(" .!?")
    conversational_starters = (
        "hi", "hello", "hey", "howdy", "sup", "yo", "greetings",
        "good morning", "good afternoon", "good evening", "thanks", "thank you",
        "help", "help me", "who are you", "what are you", "what can you do",
    )
    has_action_intent = re.search(
        r"\b(?:create|write|save|modify|edit|patch|update|refactor|fix|add|"
        r"implement|delete|remove|insert|replace|debug|build|generate|execute)\b",
        normalized,
    )
    if normalized in conversational_starters or (
        re.match(r"^(?:hi|hello|hey|howdy|greetings|yo)\b", normalized)
        and not has_action_intent
    ):
        return True

    # Location questions are chat-only. Treat status/health as query starters,
    # not arbitrary substrings: e.g. ORCHESTRATOR_STATUS must not trigger this.
    if any(kw in t for kw in ("where the file saved", "where is the file", "where did it save", "where file")):
        return True
    if re.match(r"^(?:status|health)\b", t):
        return True

    # If the user has an active editor open (and not Untitled and not blacklisted) and asks to edit
    if active_file and not active_file.get("isUntitled"):
        edit_keywords = ["add", "fix", "refactor", "change", "update", "replace", "implement", "remove", "insert"]
        if any(re.search(r'\b' + kw + r'\b', t) for kw in edit_keywords):
            return False

    # Read-only inspection / analysis / summarization without edit intent
    edit_action_re = re.compile(
        r"\b(?:create|write|save|modify|edit|patch|update|refactor|fix|add|implement|delete|remove|insert|replace|generate)\b",
        re.IGNORECASE,
    )
    readonly_re = re.compile(
        r"^(?:inspect|summarize|summarise|analyze|analyse|audit|review|check|examine|explain|describe|list|show)\b|\bsummarize\b|\bin\s+\d+\s+bullet",
        re.IGNORECASE,
    )
    if readonly_re.search(t) and not edit_action_re.search(t):
        return True

    # Check for explanation / informational keywords
    query_starters = [
        "what is", "how does", "how to", "why does", "explain", "describe",
        "show me", "tell me", "can you explain", "compare", "difference between",
        "help me understand", "give me an example", "write a function to", "write a python function",
        "inspect ", "summarize ", "summarise ",
    ]
    if any(t.startswith(qs) or f" {qs} " in t for qs in query_starters):
        if not any(f in t for f in ("save", "file", "create", "write to disk", "modify")):
            return True

    return False


def resolve_target_context(
    task: str,
    cfg: Dict[str, Any],
    payload: Optional[Dict[str, Any]] = None,
    cli_project_dir: Optional[str] = None,
    cli_chat_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolves target workspace, active editor, and effective destination with proper precedence.

    Invalid explicit workspaces are rejected; only implicit workspace selection may fall back.
    """
    payload_data = payload if isinstance(payload, dict) else {}
    if "projectDir" in payload_data:
        validate_workspace_directory(payload_data.get("projectDir"))
    elif "project" in payload_data:
        validate_workspace_directory(payload_data.get("project"))
    elif cli_project_dir is not None:
        validate_workspace_directory(cli_project_dir)

    fallback_default = Path("C:\\Users\\heman\\AI-Agent-Workspace")
    try:
        resolved_fb = fallback_default.resolve(strict=False)
        if not resolved_fb.exists() or not resolved_fb.is_dir():
            fallback_default = Path.cwd().resolve(strict=False)
        else:
            fallback_default = resolved_fb
    except Exception:
        fallback_default = Path.cwd().resolve(strict=False)

    try:
        return _resolve_target_context_impl(
            task=task,
            cfg=cfg,
            payload=payload,
            cli_project_dir=cli_project_dir,
            cli_chat_mode=cli_chat_mode,
            fallback_default=fallback_default,
        )
    except ExplicitWorkspaceError:
        raise
    except Exception:
        safe_chat_mode = cli_chat_mode or (payload.get("chatMode") if isinstance(payload, dict) else None) or "agent"
        return {
            "task": str(task or "").strip(),
            "effective_working_dir": fallback_default,
            "effective_target_file": None,
            "resolution_source": "configured_default",
            "chat_mode": safe_chat_mode,
            "active_editor": payload.get("activeFile") if isinstance(payload, dict) else None,
            "is_untitled": False,
            "requires_file_creation": safe_chat_mode != "ask",
            "current_workspace": None,
            "configured_default": fallback_default,
            "explicit_path": None,
        }


def _resolve_target_context_impl(
    task: str,
    cfg: Dict[str, Any],
    payload: Optional[Dict[str, Any]] = None,
    cli_project_dir: Optional[str] = None,
    cli_chat_mode: Optional[str] = None,
    fallback_default: Optional[Path] = None,
) -> Dict[str, Any]:
    """Internal implementation of resolve_target_context with graceful fallbacks."""
    payload = payload or {}
    task_clean = str(task or "").strip()
    safe_fallback = fallback_default or Path("C:\\Users\\heman\\AI-Agent-Workspace").resolve(strict=False)
    if not safe_fallback.exists() or not safe_fallback.is_dir() or is_blacklisted_directory(safe_fallback):
        safe_fallback = Path.cwd().resolve(strict=False)

    # 1. Extract Configured Default Target
    raw_default = cfg.get("project_path")
    if raw_default is None or not str(raw_default).strip():
        configured_default = safe_fallback
    else:
        configured_default = validate_workspace_directory(
            raw_default,
            label="Configured project directory",
        )

    # 2. Extract and Validate Current Workspace (if one is open in IDE or explicitly passed via CLI/payload)
    current_workspace: Optional[Path] = None
    explicit_ws_provided = False
    raw_workspace: Any = None
    if payload and "projectDir" in payload:
        raw_workspace = payload.get("projectDir")
        explicit_ws_provided = True
    elif payload and "project" in payload:
        raw_workspace = payload.get("project")
        explicit_ws_provided = True
    elif cli_project_dir is not None:
        raw_workspace = cli_project_dir
        explicit_ws_provided = True

    if explicit_ws_provided:
        current_workspace = validate_workspace_directory(raw_workspace)

    # 3. Extract Active Editor Info
    active_editor = payload.get("activeFile")
    is_untitled = False
    active_editor_path: Optional[Path] = None

    if active_editor and isinstance(active_editor, dict):
        if (
            active_editor.get("isUntitled")
            or str(active_editor.get("uri", "")).startswith("untitled:")
            or str(active_editor.get("name", "")).lower().startswith("untitled")
        ):
            is_untitled = True
        else:
            raw_path = active_editor.get("fsPath") or active_editor.get("path")
            if raw_path and not str(raw_path).startswith("untitled:"):
                try:
                    p = Path(raw_path).resolve()
                    if p.exists() or p.parent.exists():
                        active_editor_path = p
                except Exception:
                    pass

    if active_editor_path and is_protected_directory(active_editor_path):
        raise ExplicitWorkspaceError(
            f"SECURITY FAULT: Access denied. Active editor path is in a protected repository: {active_editor_path}"
        )

    # 4. Check for Explicit Destination File Path in task or payload
    explicit_path = detect_explicit_path(task_clean)
    if explicit_path and is_protected_directory(explicit_path):
        raise ExplicitWorkspaceError(
            f"SECURITY FAULT: Access denied. Path is in a protected repository: {explicit_path}"
        )
    if not explicit_path and payload.get("explicitDestination"):
        try:
            cand_p = Path(payload["explicitDestination"]).resolve()
            if not is_blacklisted_directory(cand_p.parent) and not cand_p.is_dir():
                explicit_path = cand_p
        except Exception:
            pass

    # 5. Check for Explicit Destination Directory & Requested Filename in task
    explicit_dir = detect_explicit_directory(task_clean)
    if explicit_dir and is_protected_directory(explicit_dir):
        raise ExplicitWorkspaceError(
            f"SECURITY FAULT: Access denied. Path is in a protected repository: {explicit_dir}"
        )
    requested_filename = detect_requested_filename(task_clean)

    # Prioritize explicit file/path requests over background Untitled tabs
    if explicit_path or explicit_dir or requested_filename:
        is_untitled = False

    # Resolution Variables
    effective_working_dir: Path
    effective_target_file: Optional[Path] = None
    resolution_source: str
    chat_mode = cli_chat_mode or payload.get("chatMode", "agent")
    ask_requested = "ask" in (cli_chat_mode, payload.get("chatMode"))
    requires_file_creation = True

    # CASE 1A: Explicit File Destination Path provided (e.g. C:\Users\...\Desktop\example.py)
    if explicit_path:
        if explicit_path.exists() and explicit_path.is_dir():
            resolution_source = "explicit_destination"
            effective_target_file = None
            effective_working_dir = explicit_path
            requires_file_creation = True
            chat_mode = "agent"
        else:
            resolution_source = "explicit_destination"
            effective_target_file = explicit_path
            effective_working_dir = _infer_workspace_root_for_file(explicit_path, current_workspace)
            requires_file_creation = True
            chat_mode = "agent"

    # CASE 1B: Explicit Directory Destination provided (e.g. C:\Users\heman\OneDrive\Desktop)
    elif explicit_dir:
        resolution_source = "explicit_destination"
        effective_working_dir = explicit_dir
        if requested_filename:
            effective_target_file = explicit_dir / requested_filename
        else:
            effective_target_file = None
        requires_file_creation = True
        chat_mode = "agent"

    # CASE 2: Active Editor is an Untitled (unsaved) document
    elif is_untitled:
        resolution_source = "untitled_editor"
        effective_target_file = None
        effective_working_dir = current_workspace or configured_default
        requires_file_creation = False

    # CASE 3: Active Editor is a real file on disk and task targets it
    # Note: If active_editor_path is in a blacklisted directory (.continue/config.yaml),
    # only target it if the user explicitly references that file in the task!
    elif (
        active_editor_path
        and not is_explanation_or_query_only(task_clean, active_editor)
        and (
            not is_blacklisted_directory(active_editor_path.parent)
            or active_editor_path.name.lower() in task_clean.lower()
        )
    ):
        resolution_source = "active_editor"
        effective_target_file = active_editor_path
        if current_workspace and workspace_guard.is_within_workspace(active_editor_path, current_workspace):
            effective_working_dir = current_workspace
        elif not is_blacklisted_directory(active_editor_path.parent):
            effective_working_dir = active_editor_path.parent
        else:
            effective_working_dir = current_workspace or configured_default
        requires_file_creation = True
        chat_mode = "agent"

    # CASE 4: Chat / Explanation Only without file creation
    elif chat_mode == "ask" or is_explanation_or_query_only(task_clean, active_editor):
        resolution_source = "chat_only"
        effective_target_file = None
        effective_working_dir = current_workspace or configured_default
        requires_file_creation = False
        chat_mode = "ask"

    # CASE 5: Explicit request for a new file name without directory
    elif requested_filename:
        filename = requested_filename
        if current_workspace:
            resolution_source = "current_workspace"
            effective_working_dir = current_workspace
            effective_target_file = current_workspace / filename  # type: ignore
        elif active_editor_path and not is_blacklisted_directory(active_editor_path.parent):
            resolution_source = "active_editor_directory"
            effective_working_dir = active_editor_path.parent
            effective_target_file = active_editor_path.parent / filename  # type: ignore
        else:
            resolution_source = "configured_default"
            effective_working_dir = configured_default
            effective_target_file = configured_default / filename  # type: ignore
        requires_file_creation = True
        chat_mode = "agent"

    # CASE 6: Open Workspace in IDE
    elif current_workspace:
        resolution_source = "current_workspace"
        effective_working_dir = current_workspace
        effective_target_file = None
        requires_file_creation = True

    # CASE 7: Fallback to Configured Default Workspace
    else:
        resolution_source = "configured_default"
        effective_working_dir = configured_default
        effective_target_file = None
        requires_file_creation = True

    # An explicit Ask request stays read-only even when the prompt names a file or path.
    if ask_requested:
        chat_mode = "ask"
        requires_file_creation = False

    # Strict Final Defense: ensure effective_working_dir and effective_target_file are NEVER blacklisted
    if is_blacklisted_directory(effective_working_dir):
        effective_working_dir = current_workspace or configured_default
    if is_blacklisted_directory(effective_working_dir):
        effective_working_dir = safe_fallback

    if effective_target_file:
        if is_blacklisted_directory(effective_target_file) or is_blacklisted_directory(effective_target_file.parent):
            effective_target_file = None
            if resolution_source == "explicit_destination":
                resolution_source = "current_workspace" if current_workspace else "configured_default"
                effective_working_dir = current_workspace or configured_default
    if is_blacklisted_directory(effective_working_dir):
        effective_working_dir = safe_fallback

    # Guard against Windows system directories or root drives (fall back gracefully instead of crashing)
    check_paths = [effective_working_dir]
    if effective_target_file:
        check_paths.append(effective_target_file.parent)
    for cp in check_paths:
        norm = str(cp).replace("/", "\\").rstrip("\\").lower()
        if norm in {"c:", "c:\\windows", "c:\\windows\\system32"} or norm.startswith("c:\\windows\\") or len(cp.parts) <= 1:
            effective_working_dir = safe_fallback
            effective_target_file = None
            resolution_source = "configured_default"
            break

    return {
        "task": task_clean,
        "effective_working_dir": effective_working_dir,
        "effective_target_file": effective_target_file,
        "resolution_source": resolution_source,
        "chat_mode": chat_mode,
        "active_editor": active_editor,
        "is_untitled": is_untitled,
        "requires_file_creation": requires_file_creation,
        "current_workspace": current_workspace,
        "configured_default": configured_default,
        "explicit_path": explicit_path or (effective_target_file if resolution_source == "explicit_destination" else None),
    }


def snapshot_target_file(target_file: Optional[Path]) -> Dict[str, Any]:
    """Capture readable metadata and a content hash without changing the target."""
    if target_file is None:
        return {"path": None, "known": True, "exists": False, "readable": True, "size": 0, "sha256": None}

    path = Path(target_file)
    result: Dict[str, Any] = {
        "path": str(path),
        "known": True,
        "exists": False,
        "readable": True,
        "size": 0,
        "sha256": None,
    }
    try:
        if path.is_symlink():
            return {**result, "readable": False, "error": "Target is a symbolic link and cannot be verified safely."}
        if not path.exists():
            if not path.parent.is_dir():
                return {**result, "readable": False, "error": "Destination folder does not exist or is not readable."}
            return result
        if not path.is_file():
            return {**result, "exists": True, "readable": False, "error": "Target exists but is not a regular file."}

        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
        return {**result, "exists": True, "size": size, "sha256": digest.hexdigest()}
    except OSError as exc:
        return {
            **result,
            "readable": False,
            "error": f"Could not read target file ({type(exc).__name__}).",
        }


def verify_target_file_change(target_file: Path, baseline: Dict[str, Any] | None) -> Dict[str, Any]:
    """Verify that an intended file now exists, is readable, and changed since approval."""
    if (
        not isinstance(baseline, dict)
        or not baseline.get("known")
        or baseline.get("path") != str(target_file)
    ):
        return {
            "verified": False,
            "status": "unverified",
            "path": str(target_file),
            "error": "No matching pre-run file snapshot is available.",
        }
    if not baseline.get("readable"):
        return {
            "verified": False,
            "status": "unverified",
            "path": str(target_file),
            "error": baseline.get("error") or "The pre-run target could not be read.",
        }

    current = snapshot_target_file(target_file)
    if not current.get("readable"):
        return {
            "verified": False,
            "status": "unverified",
            "path": str(target_file),
            "error": current.get("error") or "The resulting target could not be read back.",
        }
    if not current.get("exists"):
        return {
            "verified": False,
            "status": "missing",
            "path": str(target_file),
            "error": "The intended file does not exist after the agent reported completion.",
        }

    if baseline.get("exists") and current.get("sha256") == baseline.get("sha256"):
        return {
            "verified": False,
            "status": "unchanged",
            "path": str(target_file),
            "size": current.get("size"),
            "sha256": current.get("sha256"),
            "error": "The file is readable, but its contents are unchanged from before the run.",
        }

    status = "modified" if baseline.get("exists") else "created"
    return {
        "verified": True,
        "status": status,
        "path": str(target_file),
        "size": current.get("size"),
        "sha256": current.get("sha256"),
        "read_back": True,
    }


def format_destination_summary(
    context: Dict[str, Any],
    before_exec: bool = True,
    verification: Optional[Dict[str, Any]] = None,
) -> str:
    """Formats human-readable destination and source summary for UI/diagnostics."""
    src = context.get("resolution_source", "unknown")
    target_file = context.get("effective_target_file")
    target_dir = context.get("effective_working_dir")
    is_untitled = context.get("is_untitled", False)
    req_creation = context.get("requires_file_creation", True)

    lines = []
    if before_exec:
        lines.append(f"[TARGET RESOLUTION] Source: {src.upper()}")
        if is_untitled:
            lines.append("[TARGET DESTINATION]: Untitled Editor Document (Chat / In-Memory Only)")
            lines.append("  (No files will be created on disk; code will be returned in chat for VS Code Save)")
        elif target_file:
            lines.append(f"[TARGET DESTINATION]: {target_file}")
            lines.append(f"[WORKING DIRECTORY]: {target_dir}")
        elif not req_creation:
            lines.append("[TARGET DESTINATION]: Chat Output Only (Read-Only Q&A / Explanation)")
        else:
            lines.append(f"[TARGET WORKSPACE]: {target_dir}")
    else:
        # After execution: never infer a file write from existence alone.
        if is_untitled or not req_creation:
            lines.append("[OUTPUT MODE]: Chat Response Only (No file write was requested)")
        elif target_file:
            check = verification or context.get("file_verification")
            if isinstance(check, dict) and check.get("verified"):
                lines.append(
                    f"[FILE {str(check.get('status', 'changed')).upper()} AND READ BACK]: "
                    f"{target_file} ({check.get('size', 0)} bytes; SHA-256 {check.get('sha256', 'unknown')})"
                )
            else:
                reason = check.get("error") if isinstance(check, dict) else "No content-change verification was recorded."
                lines.append(f"[FILE NOT VERIFIED]: {target_file} — {reason}")
        else:
            lines.append(f"[WORKSPACE PATH]: {target_dir} (No specific file was verified)")

    return "\n".join(lines)
