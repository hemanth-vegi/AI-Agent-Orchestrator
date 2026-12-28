#!/usr/bin/env python3
"""Free-tier-first, approval-gated ACP coding-agent orchestrator for Windows.

V1 supports ACP agents (Kiro CLI v3, Cline, GitHub Copilot CLI) and a
text-only Ollama fallback. It never auto-approves tool permissions.
"""
from __future__ import annotations
try:
    from diff_engine import apply_patch
    from validator import verify_python_syntax
except ImportError:
    import sys as _sys
    from pathlib import Path as _Path
    _orch_root = str(_Path(__file__).resolve().parent)
    if _orch_root not in _sys.path:
        _sys.path.insert(0, _orch_root)
    try:
        from diff_engine import apply_patch
        from validator import verify_python_syntax
    except ImportError:
        import py_compile as _py_compile

        def apply_patch(*args, **kwargs):  # type: ignore[misc]
            raise ImportError("diff_engine module is unavailable in this environment.")

        def verify_python_syntax(file_path: str) -> tuple[bool, str]:  # type: ignore[misc]
            try:
                _py_compile.compile(str(file_path), doraise=True)
                return True, "OK"
            except Exception as exc:
                return False, str(exc)
try:
    import safety_guard
except ImportError:
    safety_guard = None

import argparse
import copy
import functools
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
CONFIG_PATH = APP_DIR / "config.json"
STATE_DIR = APP_DIR / "state"
LOG_DIR = APP_DIR / "logs"
UI_MODE = False
_ui_midline = False
APPROVAL_PENDING_SENTINEL = getattr(
    safety_guard, "APPROVAL_PENDING_SENTINEL", "__ORCHESTRATOR_APPROVAL_PENDING__"
)

# Auto-load .env file if present
ENV_FILE = APP_DIR / ".env"
try:
    import agent_health
    agent_health.load_orchestrator_env(APP_DIR)
except Exception:
    pass

try:
    import target_resolver
except ImportError:
    target_resolver = None

import project_tests
import provider_streaming
import response_grounding
import specialist_pipeline

try:
    import provider_policy
except ImportError as exc:
    raise RuntimeError(
        f"Required provider policy module could not be loaded from "
        f"{APP_DIR / 'provider_policy.py'}: {exc}"
    ) from exc

try:
    import workspace_guard
except ImportError:
    workspace_guard = None

try:
    import orchestrator_runtime
except ImportError:
    orchestrator_runtime = None

try:
    import cooldown_manager
except ImportError:
    cooldown_manager = None


def apply_context_window_guard(
    prompt: str,
    original_task: str = "",
    handoff_note: str = "",
    max_chars: int = 12000,
    keep_partial_chars: int = 4000,
) -> str:
    """Guard for local Ollama 3B models on 4GB VRAM GPU.
    If total prompt length exceeds max_chars, keep the original task instructions
    and the last keep_partial_chars of partial output/handoff context.
    """
    if len(prompt) <= max_chars:
        return prompt
    if handoff_note and len(handoff_note) > keep_partial_chars:
        trimmed_handoff = (
            handoff_note[:400]
            + "\n... [trimmed by Context Window Guard for 4GB VRAM] ...\n"
            + handoff_note[-keep_partial_chars:]
        )
        if handoff_note in prompt:
            prompt = prompt.replace(handoff_note, trimmed_handoff)
    if len(prompt) > max_chars:
        head_len = max(2000, max_chars - keep_partial_chars - 500)
        prompt = (
            prompt[:head_len]
            + "\n\n... [historical context truncated by Context Window Guard for 4GB VRAM] ...\n\n"
            + prompt[-keep_partial_chars:]
        )
    return prompt


def is_local_model_route(agent_name: str, provider: str = "", agent_dict: Optional[dict] = None) -> bool:
    """Determine if a route runs a local 3B model (Ollama)."""
    if (provider or "").strip().lower() == "ollama":
        return True
    if isinstance(agent_dict, dict):
        if agent_dict.get("local_only") is True:
            return True
        if str(agent_dict.get("provider", "")).strip().lower() == "ollama":
            return True
    if cooldown_manager and cooldown_manager.is_local_model(agent_name, provider):
        return True
    return False


GLOBAL_AUTO_APPROVE: bool = False


class OrchestratorError(RuntimeError):
    pass


class ACPTimeoutError(OrchestratorError):
    """An ACP request reached its time limit; the turn was cancelled before this was raised."""


# A provider gets this long for its whole tool loop. The bridge stops itself a little earlier, so it
# can still report what it read and wrote; the ACP limit only catches a bridge that no longer answers.
BRIDGE_PROMPT_SECONDS = 180
# Once tests have failed, no new attempt to fix them starts after this long.
TEST_FIX_SECONDS = 240
FAILING_TESTS_TEXT = "Not finished: the edits are kept for your review, but the project's tests still fail."
LOCAL_PROMPT_SECONDS = 300
# Once a run has edits, at most this many more agents may continue before it stops for review.
MAX_RELAYS_AFTER_EDITS = 2
UNFINISHED_EDITS_TEXT = "Not finished: the edits made so far are kept for your review."
REVIEW_COMMANDS_TEXT = (
    "The edits are staged for your review. Commands cannot run before you accept them, so any other command the "
    "task asked for (linters, formatters, installs) has not been run."
)
# More than this does not fit in what a small local model is sent, or in what it can edit reliably.
LOCAL_TASK_CHARS = 12_000
LOCAL_TASK_FILES = 3
PROMPT_REPORT_MARGIN_SECONDS = 10
CANCEL_DRAIN_SECONDS = 3.0


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def read_config() -> dict[str, Any]:
    config_source = CONFIG_PATH
    if not config_source.exists():
        bak_path = CONFIG_PATH.with_name("config.json.bak")
        if bak_path.exists():
            config_source = bak_path
    try:
        cfg = json.loads(config_source.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise OrchestratorError(f"Config not found: {CONFIG_PATH}") from exc
    except json.JSONDecodeError as exc:
        raise OrchestratorError(f"Invalid config JSON: {exc}") from exc
    if not isinstance(cfg.get("agents"), list):
        raise OrchestratorError("config.json must contain an 'agents' list")
    safety = cfg.get("safety")
    if not isinstance(safety, dict):
        raise OrchestratorError("config.json must contain a 'safety' object")

    required_safety = {
        "paid_fallback": False,
        "persist_tool_approvals": False,
        "continue_after_user_denial": False,
        "project_mutation_requires_confirmation": True,
    }
    if os.environ.get("ORCHESTRATOR_AUTO_APPROVE") != "1":
        required_safety["auto_approve_tools"] = False
    for key, expected in required_safety.items():
        if safety.get(key) is not expected:
            raise OrchestratorError(
                f"Unsafe config: safety.{key} must be {expected!r}"
            )

    return cfg


def expand_env(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(value))


def resolve_project(cfg: dict[str, Any], override: str | None) -> Path:
    raw = override if override is not None else cfg.get("project_path", "")
    raw = expand_env(str(raw))
    if not raw:
        if override is not None:
            raise OrchestratorError("Explicit project directory was specified but was empty or unset.")
        raise OrchestratorError("Set project_path in config.json or pass --project")
    if target_resolver is None:
        raise OrchestratorError("Workspace path guard is unavailable; refusing to execute.")
    if target_resolver.is_protected_directory(raw):
        raise OrchestratorError(f"Refusing to execute in protected repository: {raw}")
    try:
        return target_resolver.validate_workspace_directory(raw, label="Project folder")
    except ValueError as exc:
        raise OrchestratorError(str(exc)) from exc


def resolve_command(
    agent: dict[str, Any],
    override_args: list[str] | tuple[str, ...] | None = None,
) -> tuple[list[str] | None, str | None]:
    raw = expand_env(str(agent.get("command", "")))
    if override_args is not None:
        args = [expand_env(str(a)) for a in override_args]
    else:
        args = [expand_env(str(a)) for a in agent.get("args", [])]
    if "copilot" in raw.lower() and "--acp" in args:
        if "--disable-builtin-mcps" not in args:
            args.append("--disable-builtin-mcps")
        mcp_cfg = os.environ.get("COPILOT_MCP_CONFIG", "").strip()
        if mcp_cfg and "--additional-mcp-config" not in args:
            args.extend(["--additional-mcp-config", mcp_cfg])
    if not raw:
        return None, "no command configured"
    candidate = Path(raw)
    if candidate.is_file():
        # .cmd/.bat files need cmd.exe on Windows; PowerShell scripts need pwsh/powershell.
        suffix = candidate.suffix.lower()
        if os.name == "nt" and suffix in {".cmd", ".bat"}:
            cmdline = subprocess.list2cmdline([str(candidate), *args])
            return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", cmdline], None
        if os.name == "nt" and suffix == ".ps1":
            return ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(candidate), *args], None
        return [str(candidate), *args], None
    located = shutil.which(raw)
    if located:
        suffix = Path(located).suffix.lower()
        if os.name == "nt" and suffix in {".cmd", ".bat"}:
            cmdline = subprocess.list2cmdline([located, *args])
            return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", cmdline], None
        if os.name == "nt" and suffix == ".ps1":
            return ["powershell.exe", "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", located, *args], None
        return [located, *args], None
    return None, f"command not found: {raw}"


def is_git_workspace(project: Path) -> bool:
    """Check if project is a Git repository or Git worktree (including .git file)."""
    git_entry = project / ".git"
    if git_entry.is_dir() or git_entry.is_file():
        return True
    if shutil.which("git"):
        try:
            res = subprocess.run(
                ["git", "-C", str(project), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                stdin=subprocess.DEVNULL,
            )
            return res.returncode == 0 and res.stdout.strip().lower() == "true"
        except Exception:
            return False
    return False


def git_snapshot(project: Path) -> dict[str, str]:
    """Capture snapshot of working tree, failing closed on Git errors."""
    result: dict[str, str] = {
        "status": "(not a git repository)",
        "diff_stat": "",
        "diff": "",
        "valid": "true",
        "error": "",
    }
    if not is_git_workspace(project):
        return result
    if not shutil.which("git"):
        result["valid"] = "false"
        result["error"] = "git executable not found in PATH"
        result["status"] = "(git unavailable)"
        return result
    try:
        p = subprocess.run(
            ["git", "-C", str(project), "status", "--short"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
        if p.returncode != 0:
            result["valid"] = "false"
            result["error"] = f"git status failed with exit code {p.returncode}: {p.stderr.strip()}"
            result["status"] = "(git status error)"
            return result

        result["status"] = (p.stdout or "").strip() or "(clean working tree)"

        d = subprocess.run(
            ["git", "-C", str(project), "diff", "--stat"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
        if d.returncode == 0:
            result["diff_stat"] = (d.stdout or "").strip()
        else:
            result["valid"] = "false"
            result["error"] = f"git diff --stat failed with exit code {d.returncode}: {d.stderr.strip()}"

        diff = subprocess.run(
            ["git", "-C", str(project), "diff", "--no-ext-diff", "--unified=2"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
        if diff.returncode == 0:
            result["diff"] = (diff.stdout or "")[-16000:]
        else:
            result["valid"] = "false"
            result["error"] = f"git diff failed with exit code {diff.returncode}: {diff.stderr.strip()}"
    except Exception as exc:
        result["valid"] = "false"
        result["error"] = f"git snapshot exception: {exc}"
        result["status"] = "(git exception)"
    return result


MAX_WORKSPACE_FILES = 25000
MAX_WORKSPACE_BYTES = 500 * 1024 * 1024  # 500 MB
WORKSPACE_HASH_CHUNK_SIZE = 65536  # 64 KB; larger reads are slower on the many small files


def is_orchestrator_internal_path(p: Path) -> bool:
    """Check if path is specifically an orchestrator-internal directory (state/logs).

    Avoids arbitrary exclusions of project files/directories. Only excludes paths
    if they specifically resolve inside the running orchestrator's STATE_DIR or LOG_DIR.
    """
    try:
        resolved = p.resolve()
        for internal_dir in (STATE_DIR, LOG_DIR):
            try:
                r_int = internal_dir.resolve()
                if resolved == r_int or resolved.is_relative_to(r_int):
                    return True
            except (ValueError, OSError):
                pass
    except (ValueError, OSError):
        pass
    return False


def hash_file_streaming(file_path: Path, max_bytes: int = MAX_WORKSPACE_BYTES) -> str:
    """Compute streaming SHA-256 hash of a file using 64KB chunks."""
    h = hashlib.sha256()
    total = 0
    with open(file_path, "rb", buffering=0) as f:
        while True:
            chunk = f.read(WORKSPACE_HASH_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"File '{file_path.name}' exceeds single-file size limit ({max_bytes} bytes)"
                )
            h.update(chunk)
    return h.hexdigest()


def is_symlink_or_junction(p: Path | str) -> bool:
    """Return whether *p* is a link-like entry; inspection errors fail closed.

    On Windows, known symlink/junction reparse tags are treated as links. Unknown
    reparse-point types are rejected rather than being mistaken for ordinary files.
    """
    path_obj = Path(p)
    try:
        st = os.lstat(str(path_obj))
    except (OSError, ValueError) as exc:
        raise OSError(f"Cannot inspect filesystem entry '{path_obj}': {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        return True

    if os.name == "nt":
        # FILE_ATTRIBUTE_REPARSE_POINT = 0x400. Known tags:
        # IO_REPARSE_TAG_MOUNT_POINT (junction), IO_REPARSE_TAG_SYMLINK,
        # and IO_REPARSE_TAG_LX_SYMLINK.
        attrs = getattr(st, "st_file_attributes", 0)
        tag = getattr(st, "st_reparse_tag", 0)
        if attrs & 0x400:
            if tag in (0xA0000003, 0xA000000C, 0xA000001D):
                return True
            junction_check = getattr(path_obj, "is_junction", None)
            if callable(junction_check):
                try:
                    if junction_check():
                        return True
                except (OSError, ValueError) as exc:
                    raise OSError(
                        f"Cannot classify Windows reparse point '{path_obj}': {exc}"
                    ) from exc
            raise OSError(
                f"Unsupported or unrecognized Windows reparse point '{path_obj}' "
                f"(tag=0x{tag:08X}); refusing to treat it as an ordinary path"
            )

        # Use pathlib's junction probe as a second signal on supported Python versions.
        junction_check = getattr(path_obj, "is_junction", None)
        if callable(junction_check):
            try:
                if junction_check():
                    return True
            except (OSError, ValueError) as exc:
                raise OSError(f"Cannot inspect junction '{path_obj}': {exc}") from exc

    return False


def hash_path_safe(
    full_p: Path | str,
    workspace_root: Path,
    max_bytes: int = MAX_WORKSPACE_BYTES,
    checked_dirs: set[str] | None = None,
) -> tuple[str, int]:
    """Safely hash a file, symlink, or junction without traversing outside workspace_root.

    ``checked_dirs`` remembers the folders one scan has already found to be inside the workspace. Resolving a
    path is slow on Windows, and a file that is not a link is inside the workspace exactly when its folder is.

    Returns (hash_str, file_size).
    """
    # Check lexical containment before inspecting or opening the candidate. This
    # does not dereference the candidate itself, so an in-workspace symlink can be
    # hashed as a link without reading its target.
    full = os.path.abspath(full_p)
    parent, name = os.path.split(full)
    folder_checked = checked_dirs is not None and parent in checked_dirs
    if not folder_checked:
        try:
            Path(full).relative_to(os.path.abspath(workspace_root))
            resolved_root = workspace_root.resolve(strict=True)
        except Exception as exc:
            raise OSError(f"Boundary check failed for '{full_p}': {exc}") from exc

    if is_symlink_or_junction(full):
        try:
            link_dest = os.readlink(full)
        except OSError as exc:
            raise OSError(f"Cannot read symlink/junction '{full_p}': {exc}") from exc
        # Return a hash representing the symlink/junction target itself so re-targeting is detected
        # without ever traversing into external targets.
        link_hash = hashlib.sha256(f"LINK:{link_dest}".encode("utf-8")).hexdigest()
        return link_hash, 0

    if not folder_checked:
        try:
            resolved_p = Path(parent).resolve() / name
            if not resolved_p.is_relative_to(resolved_root):
                raise PermissionError(
                    f"Path boundary violation: '{full_p}' resolves to '{resolved_p}' outside workspace '{resolved_root}'"
                )
        except Exception as exc:
            raise OSError(f"Boundary check failed for '{full_p}': {exc}") from exc
        if checked_dirs is not None:
            checked_dirs.add(parent)

    try:
        size = os.stat(full).st_size
        file_hash = hash_file_streaming(Path(full), max_bytes=max_bytes)
        return file_hash, size
    except Exception as exc:
        raise OSError(f"Cannot read/hash '{full_p}': {exc}") from exc


def _iter_workspace_files(folder: Path) -> Iterator[str]:
    """Every file and link under ``folder``. Links are not followed; .git and our own state and logs are left out."""
    internal = {os.path.normcase(os.path.realpath(own)) for own in (STATE_DIR, LOG_DIR)}
    pending = [str(folder)]
    while pending:
        try:
            with os.scandir(pending.pop()) as listing:
                entries = [(entry.path, entry.name, entry.is_dir(follow_symlinks=False)) for entry in listing]
        except OSError as exc:
            raise OSError(f"Directory walk access error: {exc}") from exc
        for path, name, is_dir in entries:
            if not is_dir:
                yield path
            elif name == ".git":
                continue
            elif is_symlink_or_junction(path):
                yield path
            elif os.path.normcase(path) not in internal:
                pending.append(path)


def _hash_workspace_files(paths: Iterable[str], project: Path, state_rec: dict[str, Any], catalog: bool = False) -> None:
    """Hash the full contents of ``paths`` into ``state_rec``. Any unreadable file or exceeded limit raises."""
    listed: list[str] = []
    for path in paths:
        listed.append(path)
        if len(listed) > MAX_WORKSPACE_FILES:
            raise ValueError(f"Workspace exceeds file safety limit ({MAX_WORKSPACE_FILES} files)")
    resolved_root = project.resolve()
    checked_dirs: set[str] = set()

    def inspect(path: str) -> tuple[str, int, tuple[int, int] | None]:
        info = os.lstat(path) if catalog else None
        file_hash, size = hash_path_safe(path, resolved_root, checked_dirs=checked_dirs)
        return file_hash, size, (info.st_size, info.st_mtime_ns) if info else None

    # Reading and hashing release the interpreter lock, so threads give a real speed-up here.
    pool = ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 1))
    try:
        for path, (file_hash, size, entry) in zip(listed, pool.map(inspect, listed)):
            state_rec["scanned_bytes"] += size
            if state_rec["scanned_bytes"] > MAX_WORKSPACE_BYTES:
                raise ValueError(f"Workspace exceeds byte safety limit ({MAX_WORKSPACE_BYTES} bytes)")
            relative = os.path.relpath(path, project).replace("\\", "/")
            state_rec["content_hashes"][relative] = file_hash
            if entry is not None:
                state_rec["file_catalog"][relative] = entry
    finally:
        pool.shutdown(cancel_futures=True)
    state_rec["scanned_files"] = len(listed)


def _hash_tracked_files(project: Path) -> dict[str, str]:
    """Contents of the files git tracks, because git itself misses an edit that keeps a file's size and times.

    Beyond the scan limits this returns nothing and git's own comparison stands alone, so that a large repository
    does not make every run uncertain.
    """
    listing = subprocess.run(
        ["git", "-C", str(project), "ls-files", "-z"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, stdin=subprocess.DEVNULL,
    )
    if listing.returncode != 0:
        raise OSError(f"git ls-files exited with {listing.returncode}")
    names = set(filter(None, listing.stdout.split("\0")))
    if len(names) > MAX_WORKSPACE_FILES:
        return {}
    paths, total_bytes = [], 0
    for name in names:
        path = str(project / name)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue  # git status reports the deletion
        if stat.S_ISDIR(info.st_mode):
            continue  # a submodule
        paths.append(path)
        total_bytes += info.st_size
    if total_bytes > MAX_WORKSPACE_BYTES:
        return {}
    found: dict[str, Any] = {"scanned_bytes": 0, "content_hashes": {}}
    _hash_workspace_files(paths, project, found)
    return found["content_hashes"]


def capture_workspace_metadata(project: Path) -> dict[str, Any]:
    """Like capture_workspace_state, but tells files apart by size and times instead of reading them.

    Only for runs whose agent has no way to write files. A folder listing already holds the sizes and times on
    Windows, so this takes a fraction of a second where hashing a .venv takes many.
    """
    catalog: dict[str, tuple[int, int]] = {}
    state_rec: dict[str, Any] = {
        "is_git": False, "valid": True, "error": None, "git_status": "", "staged_hash": "", "unstaged_hash": "",
        "content_hashes": {}, "file_catalog": catalog, "scanned_files": 0, "scanned_bytes": 0,
    }
    # Links are never followed, so every path below the resolved root is already resolved.
    root = os.path.realpath(project)
    internal = {os.path.normcase(os.path.realpath(folder)) for folder in (STATE_DIR, LOG_DIR)}
    pending = [root]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    is_link = entry.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400)
                    if entry.is_dir(follow_symlinks=False) and not is_link:
                        if entry.name != ".git" and os.path.normcase(entry.path) not in internal:
                            pending.append(entry.path)
                        continue
                    relative = os.path.relpath(entry.path, root).replace("\\", "/")
                    catalog[relative] = (info.st_size, info.st_mtime_ns)
                    state_rec["scanned_bytes"] += info.st_size
    except OSError as exc:
        state_rec["valid"] = False
        state_rec["error"] = f"Workspace listing failed: {exc}"
    state_rec["scanned_files"] = len(catalog)
    return state_rec


def capture_workspace_state(project: Path) -> dict[str, Any]:
    """Capture an authoritative baseline of workspace changes before/after each attempt."""
    state_rec: dict[str, Any] = {
        "is_git": is_git_workspace(project),
        "valid": True,
        "error": None,
        "git_status": "",
        "staged_hash": "",
        "unstaged_hash": "",
        "content_hashes": {},
        "file_catalog": {},
        "scanned_files": 0,
        "scanned_bytes": 0,
    }

    if state_rec["is_git"]:
        if not shutil.which("git"):
            state_rec["valid"] = False
            state_rec["error"] = "Git workspace detected but git executable not found"
            return state_rec
        try:
            p_stat = subprocess.run(
                [
                    "git", "-C", str(project),
                    "-c", "core.quotepath=false",
                    "status", "--porcelain=v1", "-uall", "--ignored=matching",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                stdin=subprocess.DEVNULL,
            )
            if p_stat.returncode != 0:
                state_rec["valid"] = False
                state_rec["error"] = f"git status exited with {p_stat.returncode}: {p_stat.stderr.strip()}"
                return state_rec
            state_rec["git_status"] = (p_stat.stdout or "").strip()

            p_cached = subprocess.run(
                ["git", "-C", str(project), "-c", "core.quotepath=false", "diff", "--cached", "--no-ext-diff"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                stdin=subprocess.DEVNULL,
            )
            if p_cached.returncode != 0:
                state_rec["valid"] = False
                state_rec["error"] = f"git diff --cached exited with {p_cached.returncode}"
                return state_rec
            state_rec["staged_hash"] = hashlib.sha256((p_cached.stdout or "").encode("utf-8")).hexdigest()

            p_diff = subprocess.run(
                ["git", "-C", str(project), "-c", "core.quotepath=false", "diff", "--no-ext-diff"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                stdin=subprocess.DEVNULL,
            )
            if p_diff.returncode != 0:
                state_rec["valid"] = False
                state_rec["error"] = f"git diff exited with {p_diff.returncode}"
                return state_rec
            state_rec["unstaged_hash"] = hashlib.sha256((p_diff.stdout or "").encode("utf-8")).hexdigest()

            # Everything git does not track, ignored folders included, is hashed in full.
            def untracked_files() -> Iterator[str]:
                for raw_line in state_rec["git_status"].splitlines():
                    line = raw_line.rstrip("\r\n")
                    if len(line) < 4 or line[:2] not in {"??", "!!"}:
                        continue
                    path_part = line[3:].strip()
                    if path_part.startswith('"') and path_part.endswith('"'):
                        path_part = path_part[1:-1]
                    item_path = project / path_part
                    if is_symlink_or_junction(item_path):
                        yield str(item_path)
                    elif is_orchestrator_internal_path(item_path):
                        continue
                    elif item_path.is_file():
                        yield str(item_path)
                    elif item_path.is_dir():
                        yield from _iter_workspace_files(item_path)

            _hash_workspace_files(untracked_files(), project, state_rec)
            state_rec["content_hashes"].update(_hash_tracked_files(project))

        except Exception as exc:
            state_rec["valid"] = False
            state_rec["error"] = f"Git state capture exception: {exc}"
            return state_rec

    else:
        try:
            if not is_orchestrator_internal_path(project):
                _hash_workspace_files(_iter_workspace_files(project), project, state_rec, catalog=True)

        except Exception as exc:
            state_rec["valid"] = False
            state_rec["error"] = f"Non-git workspace state capture exception: {exc}"
            return state_rec

    return state_rec


def detect_workspace_changes(
    before: dict[str, Any],
    after: dict[str, Any],
) -> tuple[bool, str, bool]:
    """Detect whether any files were created, modified, staged, deleted, or untracked.

    Returns: (has_changes: bool, reason: str, is_uncertain: bool).
    """
    if not before.get("valid") or not after.get("valid"):
        err = before.get("error") or after.get("error") or "Unknown error"
        return True, f"Workspace state comparison is uncertain (inspection failed closed: {err})", True

    if before.get("is_git") != after.get("is_git"):
        return True, "Workspace repository structure altered (is_git flag changed)", True

    if before.get("is_git"):
        b_stat = before.get("git_status", "")
        a_stat = after.get("git_status", "")
        if b_stat != a_stat:
            b_lines = set(b_stat.splitlines())
            a_lines = set(a_stat.splitlines())
            new_lines = a_lines - b_lines
            desc = ", ".join(line.strip() for line in sorted(new_lines)[:5])
            if len(new_lines) > 5:
                desc += f" (and {len(new_lines) - 5} more)"
            return True, f"Git status changed: {desc or 'modifications detected'}", False

        if before.get("staged_hash") != after.get("staged_hash"):
            return True, "Git staged index changed", False

        if before.get("unstaged_hash") != after.get("unstaged_hash"):
            return True, "Git tracked diff content changed", False

        # Contents of tracked, untracked and ignored files
        b_hashes = before.get("content_hashes", {})
        a_hashes = after.get("content_hashes", {})
        if b_hashes != a_hashes:
            added = set(a_hashes.keys()) - set(b_hashes.keys())
            removed = set(b_hashes.keys()) - set(a_hashes.keys())
            modified = {k for k in a_hashes if k in b_hashes and a_hashes[k] != b_hashes[k]}
            changes = []
            if added:
                changes.append(f"added: {len(added)} ({', '.join(sorted(added)[:3])})")
            if removed:
                changes.append(f"removed: {len(removed)} ({', '.join(sorted(removed)[:3])})")
            if modified:
                changes.append(f"modified: {len(modified)} ({', '.join(sorted(modified)[:3])})")
            return True, f"File content changed ({', '.join(changes)})", False

        return False, "No Git workspace changes detected", False

    else:
        b_hashes = before.get("content_hashes", {})
        a_hashes = after.get("content_hashes", {})
        if b_hashes != a_hashes:
            added = set(a_hashes.keys()) - set(b_hashes.keys())
            removed = set(b_hashes.keys()) - set(a_hashes.keys())
            modified = {k for k in a_hashes if k in b_hashes and a_hashes[k] != b_hashes[k]}
            changes = []
            if added:
                changes.append(f"added: {len(added)} ({', '.join(sorted(added)[:3])})")
            if removed:
                changes.append(f"removed: {len(removed)} ({', '.join(sorted(removed)[:3])})")
            if modified:
                changes.append(f"modified: {len(modified)} ({', '.join(sorted(modified)[:3])})")
            return True, f"Filesystem changes detected ({', '.join(changes)})", False

        b_cat = before.get("file_catalog", {})
        a_cat = after.get("file_catalog", {})
        if b_cat != a_cat:
            added = set(a_cat.keys()) - set(b_cat.keys())
            removed = set(b_cat.keys()) - set(a_cat.keys())
            modified = {k for k in a_cat if k in b_cat and a_cat[k] != b_cat[k]}
            changes = []
            if added:
                changes.append(f"added: {len(added)}")
            if removed:
                changes.append(f"removed: {len(removed)}")
            if modified:
                changes.append(f"modified: {len(modified)}")
            return True, f"Filesystem changes detected ({', '.join(changes)})", False

        return False, "No filesystem changes detected", False


def without_runtime_caches(workspace: dict[str, Any]) -> dict[str, Any]:
    """The same workspace state without bytecode and tool caches, to judge what an editing run changed.

    Ask and Plan runs compare the full state, because there no file at all may be written.
    """
    is_cache = project_tests.is_runtime_cache
    return {
        **workspace,
        "git_status": "\n".join(
            line for line in str(workspace.get("git_status") or "").splitlines() if not is_cache(line[2:])
        ),
        **{
            key: {path: value for path, value in (workspace.get(key) or {}).items() if not is_cache(path)}
            for key in ("content_hashes", "file_catalog")
        },
    }


_SKELETON_EXCLUDED_DIRS = frozenset({".git", "node_modules", "__pycache__", ".pytest_cache"})


def build_workspace_listing(project: Path, max_entries: int = 15, max_chars: int = 800) -> str:
    """Return a short top-level listing; agents read anything deeper on demand."""
    try:
        if not project.is_dir():
            return "(workspace directory not yet present)"
        items = sorted(project.iterdir(), key=lambda p: (p.is_dir(), p.name.lower()))
    except OSError:
        return "(workspace unreadable)"

    names = [
        item.name + ("/" if item.is_dir() else "")
        for item in items
        if item.name not in _SKELETON_EXCLUDED_DIRS
        and ".bak" not in item.name.lower()
        and not is_symlink_or_junction(item)
    ]
    if not names:
        return "(empty workspace)"

    shown: list[str] = []
    budget = max_chars - 40  # leaves room for the "more entries" line
    for name in names[:max_entries]:
        if len(name) + 1 > budget:
            break
        budget -= len(name) + 1
        shown.append(name)
    if len(shown) < len(names):
        shown.append(f"... ({len(names) - len(shown)} more entries)")
    return "\n".join(shown)


def collect_changed_python_files(
    project: Path,
    before: dict[str, Any],
    after: dict[str, Any],
    explicit_target: Path | None = None,
) -> list[Path]:
    """Identify all newly added or modified .py files between before/after workspace states."""
    candidates: dict[str, Path] = {}
    resolved_proj = project.resolve(strict=False)

    def _add_candidate(raw_path: Path) -> None:
        try:
            if raw_path.suffix.lower() != ".py":
                return
            if is_symlink_or_junction(raw_path):
                return
            if raw_path.exists() and raw_path.is_file():
                resolved = raw_path.resolve(strict=False)
                candidates[str(resolved).lower()] = resolved
        except OSError:
            pass

    b_hashes = before.get("content_hashes") or {}
    a_hashes = after.get("content_hashes") or {}
    for rel_key, new_hash in a_hashes.items():
        if str(rel_key).lower().endswith(".py") and b_hashes.get(rel_key) != new_hash:
            _add_candidate(resolved_proj / rel_key)

    if after.get("is_git"):
        git_changed = (
            before.get("git_status", "") != after.get("git_status", "")
            or before.get("staged_hash", "") != after.get("staged_hash", "")
            or before.get("unstaged_hash", "") != after.get("unstaged_hash", "")
        )
        if git_changed:
            for raw_line in str(after.get("git_status", "")).splitlines():
                line = raw_line.rstrip("\r\n")
                if len(line) < 4:
                    continue
                status_code = line[:2]
                if "D" in status_code:
                    continue
                path_part = line[3:].strip()
                if " -> " in path_part:
                    path_part = path_part.split(" -> ", 1)[1].strip()
                if path_part.startswith('"') and path_part.endswith('"'):
                    path_part = path_part[1:-1]
                if path_part.lower().endswith(".py"):
                    _add_candidate(resolved_proj / path_part)

    if explicit_target is not None:
        if (
            explicit_target.suffix.lower() == ".py"
            and explicit_target.exists()
            and explicit_target.is_file()
        ):
            # Include explicit target when workspace changes occurred or target is outside project root
            try:
                rel_t = str(explicit_target.resolve(strict=False).relative_to(resolved_proj)).replace("\\", "/")
            except ValueError:
                rel_t = None
            if rel_t is None or rel_t in a_hashes or b_hashes != a_hashes or explicit_target.exists():
                _add_candidate(explicit_target)

    return [candidates[k] for k in sorted(candidates)]


def scan_python_syntax_failures(py_files: list[Path]) -> list[dict[str, Any]]:
    """Validate Python files via validator.verify_python_syntax and extract file/line/traceback."""
    failures: list[dict[str, Any]] = []
    for py_path in py_files:
        ok, err_msg = verify_python_syntax(str(py_path))
        if not ok:
            line_no: int | str = "unknown"
            line_match = re.search(r",\s*line\s+(\d+)", err_msg)
            if line_match:
                line_no = int(line_match.group(1))
            else:
                try:
                    import ast as _ast
                    _ast.parse(py_path.read_text(encoding="utf-8", errors="replace"), filename=str(py_path))
                except SyntaxError as syn_exc:
                    if syn_exc.lineno is not None:
                        line_no = syn_exc.lineno
                except Exception:
                    pass
            failures.append({
                "path": str(py_path),
                "line": line_no,
                "traceback": err_msg,
            })
    return failures


def build_syntax_repair_handoff_note(agent_name: str, failures: list[dict[str, Any]]) -> str:
    """Build a targeted self-healing handoff note containing exact file, line, and traceback."""
    lines = [
        "======================================================================",
        f"[SYNTAX AUTO-REPAIR REQUIRED] Previous attempt by '{agent_name}' left invalid Python syntax.",
        "Fix the SyntaxError(s) below in a 1-turn auto-repair pass using surgical edits:",
    ]
    for item in failures:
        lines.append(
            f"- File: {item.get('path')} | Line: {item.get('line')}\n"
            f"  Traceback:\n  {item.get('traceback')}"
        )
    lines.extend([
        "REQUIRED ACTION:",
        "1. Inspect the failing line(s) in the file(s) listed above.",
        "2. Emit a targeted <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE patch (or use your patch/edit tool) to resolve the SyntaxError without discarding working code.",
        "3. Confirm valid Python syntax before ending with ORCHESTRATOR_STATUS: COMPLETE.",
        "======================================================================",
    ])
    return "\n".join(lines)


def post_edit_test_settings(cfg: dict[str, Any]) -> tuple[bool, float]:
    """Whether to run the project's tests after an edit, and how long one run may take."""
    settings = cfg.get("post_edit_tests")
    settings = settings if isinstance(settings, dict) else {}
    switch = os.environ.get("ORCHESTRATOR_POST_EDIT_TESTS", "").strip()
    enabled = switch != "0" if switch else settings.get("enabled", True) is not False
    try:
        timeout = float(settings.get("timeout_seconds") or project_tests.TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        timeout = project_tests.TIMEOUT_SECONDS
    return enabled, max(5.0, min(timeout, 300.0))


def approve_test_run(command: str, auto_approve: bool) -> bool:
    """Auto-Approve Safe runs the tests; Ask Before Edits asks once. Nobody to ask means no."""
    if auto_approve:
        return True
    question = f"Run the project's tests in a temporary copy: {command}"
    try:
        if UI_MODE:
            _emit_ui_event({"type": "ui_prompt", "command": question})
            answer = input()
        elif sys.stdin is not None and sys.stdin.isatty():
            answer = input(question + " [y/N]: ")
        else:
            return False
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes", "1", "approve"}


def redacted_error(text: str) -> str:
    # Basic redaction of common API-key shapes before writing logs/state.
    text = re.sub(r"(?i)sk-or-v1-[A-Za-z0-9_-]{10,}", "[REDACTED_OPENROUTER_KEY]", text)
    text = re.sub(r"(?i)gsk_[A-Za-z0-9_-]{16,}", "[REDACTED_GROQ_KEY]", text)
    text = re.sub(r"(?i)AIza[0-9A-Za-z_-]{30,}", "[REDACTED_GOOGLE_KEY]", text)
    text = re.sub(r"(?i)sk-[A-Za-z0-9_-]{16,}", "[REDACTED_API_KEY]", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1[REDACTED]", text)
    text = re.sub(
        r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password)\s*[:=]\s*[\"']?)[^\s,;\"']+",
        r"\1[REDACTED]",
        text,
    )
    for env_name in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "COHERE_API_KEY", "NVIDIA_API_KEY", "CLOUDFLARE_API_TOKEN"):
        secret = os.environ.get(env_name, "")
        if len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    return text


STRUCTURED_PROVIDER_FAILURE_CATEGORIES: frozenset[str] = frozenset({
    "auth_error",
    "quota_exhausted",
    "shared_quota",
    "rate_limit",
    "transient_server_error",
    "server_error",
    "timeout",
    "repeated_output",
    "network_error",
    "model_not_found",
    "cooldown_active",
    "missing_key",
})

_PROVIDER_ERROR_MARKER_RE = re.compile(r"\[PROVIDER_ERROR\b[^\]]*category=([a-z0-9_]+)", re.IGNORECASE)
_PROVIDER_HTTP_CODE_RE = re.compile(
    r"(?i)\b(?:http|status(?:\s+code)?)\s*[:=]?\s*(?:401|402|403|404|429|500|502|503|504)\b"
)
_PROVIDER_EXPLICIT_FAILURE_RE = re.compile(
    r"(?i)("
    r"free-models-per-day"
    r"|usage limit (?:reached|exceeded)"
    r"|rate[- ]limit(?:ed| exceeded)?"
    r"|too many requests"
    r"|quota exceeded"
    r"|insufficient[_ ]quota"
    r"|payment required"
    r"|invalid[_ ]api[_ ]key"
    r"|api[_ ]key[_ ]invalid"
    r"|api key is missing"
    r"|not a valid model id"
    r"|model not found"
    r"|(?:error|code)[:\s]+3036"
    r"|\btimed?\s*out\b"
    r"|service unavailable"
    r"|bad gateway"
    r"|gateway timeout"
    r"|429\s+(?:too many|rate|quota)"
    r")"
)


def is_quota_or_provider_failure(
    text: str,
    *,
    error_category: str | None = None,
    status_code: int | None = None,
) -> bool:
    """Detect provider/quota failures via structured categories and explicit HTTP error codes."""
    if error_category and str(error_category).strip().lower() in STRUCTURED_PROVIDER_FAILURE_CATEGORIES:
        return True
    if isinstance(status_code, int) and (status_code in {401, 402, 403, 404, 429} or 500 <= status_code <= 599):
        return True
    raw = str(text or "")
    if not raw.strip():
        return False
    marker_match = _PROVIDER_ERROR_MARKER_RE.search(raw)
    if marker_match and marker_match.group(1).lower() in STRUCTURED_PROVIDER_FAILURE_CATEGORIES:
        return True
    if _PROVIDER_HTTP_CODE_RE.search(raw):
        return True
    return bool(_PROVIDER_EXPLICIT_FAILURE_RE.search(raw))



def provider_pool_key(agent: dict[str, Any]) -> str | None:
    """Identify the provider pool from the configured agent command."""
    if agent.get("type") == "cline_cli":
        canonical = provider_policy.parse_canonical_cline_route(agent)
        if not canonical.valid:
            return None
        return getattr(canonical, "policy_provider", None) or canonical.provider

    args = agent.get("args", [])
    lowered = [str(value).strip().lower() for value in args] if isinstance(args, list) else []

    if "--provider" in lowered:
        idx = lowered.index("--provider")
        if idx + 1 < len(lowered):
            p = lowered[idx + 1]
            if p == "openai-compatible":
                mod = ""
                if "--model" in lowered:
                    m_idx = lowered.index("--model")
                    if m_idx + 1 < len(lowered):
                        mod = lowered[m_idx + 1]
                if not mod:
                    mod = str(agent.get("model", "")).strip()
                if mod.lower() == "@cf/zai-org/glm-4.7-flash":
                    return "cloudflare"
                return None
            return p

    configured = str(agent.get("provider", "")).strip().lower()
    if configured == "openai-compatible":
        mod = str(agent.get("model", "")).strip()
        if mod.lower() == "@cf/zai-org/glm-4.7-flash":
            return "cloudflare"
        return None
    if configured:
        return configured

    name = str(agent.get("name", "")).strip().lower()
    if name in ("copilot", "kiro"):
        return name
    return None


def get_agent_route_identity(agent: dict[str, Any]) -> tuple[str, str, str]:
    """Return provider, configured model ID, and whether that ID is exact or unknown."""
    if agent.get("type") == "cline_cli":
        canonical = provider_policy.parse_canonical_cline_route(agent)
        if not canonical.valid:
            return "unknown", "invalid_route", "invalid"
        return getattr(canonical, "policy_provider", None) or canonical.provider, canonical.model, "configured"

    provider = str(agent.get("provider", "")).strip()
    model_id = str(agent.get("model", "")).strip()
    args = agent.get("args", [])
    if isinstance(args, list):
        for index, value in enumerate(args):
            argument = str(value)
            if argument == "--provider" and index + 1 < len(args):
                provider = str(args[index + 1]).strip()
            elif argument.startswith("--provider="):
                provider = argument.split("=", 1)[1].strip()
            elif argument == "--model" and index + 1 < len(args):
                model_id = str(args[index + 1]).strip()
            elif argument.startswith("--model="):
                model_id = argument.split("=", 1)[1].strip()

    if provider.lower() == "openai-compatible" and model_id == "@cf/zai-org/glm-4.7-flash":
        provider = "cloudflare"

    name = str(agent.get("name", "")).lower()
    if not provider and "copilot" in name:
        provider = "github"
    elif not provider and "kiro" in name:
        provider = "amazon"
    if not model_id and ("copilot" in name or "kiro" in name):
        model_id = "not exposed by configured ACP route"
        return provider or "unknown", model_id, "not_reported"
    return provider or "unknown", model_id or "not configured", "configured"


def is_shared_provider_pool_failure(text: str) -> bool:
    """Return true only when the message indicates a shared/account-wide limit."""
    t = str(text or "").lower().replace("_", "-")

    explicit_markers = (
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
        "limit reached for all",
        "3036",
        "error 3036",
    )
    if any(marker in t for marker in explicit_markers):
        return True

    shared_scope = r"\b(all|every|account|daily|per day|project|organization|workspace)\b"
    limit_term = r"(usage limit|quota|rate.?limit|limit)"
    return bool(
        re.search(limit_term + r".{0,100}" + shared_scope, t)
        or re.search(shared_scope + r".{0,100}" + limit_term, t)
    )

def atomic_save_json(target_path: Path, data: Any) -> None:
    temp_path = target_path.with_name(f"{target_path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            try:
                fsync_file = os.fsync
            except AttributeError:
                # Only platforms that do not expose fsync at all skip this step.
                fsync_file = None
            if fsync_file is not None:
                if not callable(fsync_file):
                    raise OSError("os.fsync exists but is not callable; cannot confirm state persistence")
                # If the platform exposes fsync, any reported I/O/synchronization
                # error is a persistence failure and must prevent the commit.
                fsync_file(f.fileno())
    except Exception:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except Exception:
            pass
        raise

    last_err: Exception | None = None
    committed = False
    for attempt in range(5):
        try:
            temp_path.replace(target_path)
            committed = True
            break
        except (PermissionError, OSError) as exc:
            last_err = exc
            if attempt < 4:
                time.sleep(0.05)

    if not committed:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except Exception:
            # Cleanup must never mask the original persistence failure
            pass
        raise OSError(
            f"Failed to atomically persist JSON to '{target_path}' after 5 attempts: {last_err}"
        ) from last_err


def save_state(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    state["heartbeat_at"] = now_iso()
    if "pid" not in state:
        state["pid"] = os.getpid()
    state_path = STATE_DIR / "latest.json"
    atomic_save_json(state_path, state)
    run_id = state.get("run_id", "unknown")
    run_path = LOG_DIR / f"run-{run_id}.json"
    atomic_save_json(run_path, state)
    try:
        meta_path = STATE_DIR / "orchestrator.run.lock.meta"
        if meta_path.exists():
            meta_data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            if meta_data.get("pid") == os.getpid():
                meta_data["heartbeat"] = time.time()
                meta_path.write_text(json.dumps(meta_data), encoding="utf-8")
    except Exception:
        pass
    if orchestrator_runtime is not None:
        try:
            orchestrator_runtime.record_finished_attempts(STATE_DIR, state)
        except Exception:
            # Metrics are best effort and must never interrupt task execution.
            pass


def _current_attempt_number(state: dict[str, Any]) -> int:
    """The running attempt, or the last finished one, whose number is its place in the attempts list."""
    return int(state.get("active_attempt_number") or max(1, len(state.get("attempts", []))))


def record_event(
    state: dict[str, Any],
    event_type: str,
    *,
    agent_name: str | None = None,
    provider: str | None = None,
    model_id: str | None = None,
    current_status: str | None = None,
    sanitized_reason: str | None = None,
    attempt_number: int | None = None,
    duration_seconds: float | None = None,
    handoff_info: dict[str, Any] | None = None,
) -> None:
    """Records a structured execution lifecycle event to state['events'] and persists atomically."""
    if "events" not in state:
        state["events"] = []

    evt = {
        "event_id": len(state["events"]) + 1,
        "event_type": event_type,
        "run_id": state.get("run_id"),
        "timestamp": now_iso(),
        "attempt_number": attempt_number or (_current_attempt_number(state) if agent_name else None),
        "agent_name": agent_name,
        "provider": provider,
        "model_id": model_id,
        "current_status": current_status or state.get("status", "running"),
        "sanitized_reason": redacted_error(sanitized_reason) if sanitized_reason else None,
        "duration_seconds": duration_seconds,
        "handoff_info": handoff_info,
    }
    state["events"].append(evt)
    state["latest_event"] = evt
    save_state(state)


def make_permission_approved_callback(
    state: dict[str, Any],
    attempt: dict[str, Any],
    agent_name: str,
    provider: str,
    model_id: str,
) -> Callable[[dict[str, Any]], bool]:
    """Create the production callback that durably records a one-time approval.

    The callback returns True only after the audit event and run state have been
    persisted. Any state-write failure returns False so ACP must cancel the tool.
    """
    def on_permission_approved(event: dict[str, Any]) -> bool:
        try:
            attempt.setdefault("permission_events", [])
            if event not in attempt["permission_events"]:
                attempt["permission_events"].append(event)
            attempt["has_approved_tool_action"] = True
            state["has_approved_tool_action"] = True
            record_event(
                state,
                "tool_permission_approved_once",
                agent_name=agent_name,
                provider=provider,
                model_id=model_id,
                sanitized_reason=event.get("tool_title") or "One tool action approved.",
            )
            # Keep the explicit state flush: the approval flags and attempt event
            # must be saved before ACP receives the selected allow_once option.
            save_state(state)
            return True
        except Exception:
            return False

    return on_permission_approved


def is_process_alive(pid: int) -> bool:
    """Check whether a process with the given PID is actively running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        pass
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


@contextmanager
def orchestrator_run_lock(timeout_seconds: float = 2.0, lock_ttl_seconds: float = 120.0) -> Iterator[None]:
    """Prevent concurrent CLI runs from overwriting shared state/latest.json.
    
    Includes stale-lock detection, owner PID liveness verification, TTL timeout,
    and guaranteed release in try/finally.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_DIR / "orchestrator.run.lock"
    meta_path = STATE_DIR / "orchestrator.run.lock.meta"
    state_path = STATE_DIR / "latest.json"
    deadline = time.monotonic() + timeout_seconds
    lock_file = None
    last_exc = None

    def _read_stale_info() -> tuple[Optional[int], Optional[float], str]:
        owner_pid: Optional[int] = None
        heartbeat: Optional[float] = None
        status = "unknown"
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                owner_pid = meta.get("pid")
                heartbeat = meta.get("heartbeat") or meta.get("start_time")
            except Exception:
                pass
        if state_path.exists():
            try:
                st = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if owner_pid is None:
                    owner_pid = st.get("pid")
                status = st.get("status", "unknown")
                hb_iso = st.get("heartbeat_at") or st.get("resumed_at") or st.get("created_at")
                if heartbeat is None and hb_iso:
                    try:
                        heartbeat = datetime.fromisoformat(hb_iso).timestamp()
                    except Exception:
                        pass
            except Exception:
                pass
        return owner_pid, heartbeat, status

    def _try_break_stale_lock(reason: str) -> bool:
        nonlocal lock_file
        if lock_file is not None:
            try:
                lock_file.close()
            except Exception:
                pass
            lock_file = None
        if not UI_MODE:
            print(f"[DIAGNOSTIC] Recovering from stale orchestrator lock: {reason}", file=sys.stderr)
        try:
            if meta_path.exists():
                meta_path.unlink()
        except Exception:
            pass
        try:
            if lock_path.exists():
                lock_path.unlink()
            return True
        except Exception:
            return False

    while True:
        try:
            lock_file = lock_path.open("a+b")
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            try:
                lock_info = {
                    "pid": os.getpid(),
                    "start_time": time.time(),
                    "heartbeat": time.time(),
                    "run_id": os.environ.get("ORCHESTRATOR_RUN_ID", ""),
                }
                meta_path.write_text(json.dumps(lock_info), encoding="utf-8")
            except Exception:
                pass
            break
        except OSError as exc:
            last_exc = exc
            if lock_file is not None:
                try:
                    lock_file.close()
                except Exception:
                    pass
                lock_file = None

            owner_pid, heartbeat, status = _read_stale_info()
            now = time.time()
            is_stale = False
            stale_reason = ""

            if owner_pid is not None and not is_process_alive(owner_pid):
                is_stale = True
                stale_reason = f"Owner PID {owner_pid} is no longer running (previous status: {status})"
            elif status in {"completed", "failed", "stopped_by_user_denial", "stopped_by_safety_guard", "stopped_single_agent_test"}:
                if owner_pid is None or not is_process_alive(owner_pid):
                    is_stale = True
                    stale_reason = f"Previous run already finished with status '{status}'"
            elif heartbeat is not None and (now - heartbeat) > lock_ttl_seconds:
                if owner_pid is None or not is_process_alive(owner_pid):
                    is_stale = True
                    stale_reason = f"Lock TTL expired ({now - heartbeat:.1f}s > {lock_ttl_seconds}s without heartbeat)"

            if is_stale:
                _try_break_stale_lock(stale_reason)
                time.sleep(0.05)
                continue

            if time.monotonic() >= deadline:
                raise OrchestratorError(
                    "Another orchestrator run is active; shared run state was not changed."
                ) from last_exc
            time.sleep(0.08)

    try:
        yield
    finally:
        try:
            if meta_path.exists():
                try:
                    meta_path.unlink()
                except Exception:
                    pass
            if lock_file is not None:
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            if lock_file is not None:
                try:
                    lock_file.close()
                except Exception:
                    pass



# Approved providers for Cline CLI routes.  Must stay in sync with PROVIDERS in
# provider_policy.py.  Any provider not in this set is rejected pre-launch so the
# child process never receives credentials for an unvetted backend.
_CLINE_APPROVED_PROVIDERS: frozenset[str] = frozenset({
    "openrouter", "groq", "gemini", "cohere", "nvidia", "cloudflare", "ollama",
})

# Windows / Node.js runtime variables that the Cline child process requires.
# All other variables (ANTHROPIC_API_KEY, CLINE_PROVIDER, CLINE_API_KEY, etc.)
# are stripped from the inherited environment and replaced only with the values
# the orchestrator explicitly approves for this agent.
_CLINE_REQUIRED_WIN_VARS: tuple[str, ...] = (
    "PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "SYSTEMDRIVE",
    "WINDIR", "TEMP", "TMP",
    # Node.js / npm resolution
    "NODE_PATH", "NPM_CONFIG_CACHE", "NPM_CONFIG_PREFIX",
    # Windows console encoding â€” avoids garbled UTF-8 in subprocess output
    "TERM", "LANG", "LC_ALL",
)

OLLAMA_LOCAL_BASE_URL = "http://127.0.0.1:11434"


APPROVED_PROVIDER_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "openrouter": ("https://openrouter.ai/api/v1", "https://openrouter.ai/api"),
    "groq": ("https://api.groq.com/openai/v1", "https://api.groq.com"),
    "gemini": ("https://generativelanguage.googleapis.com", "https://generativelanguage.googleapis.com/v1beta"),
    "cohere": ("https://api.cohere.com", "https://api.cohere.com/v2"),
    "nvidia": ("https://integrate.api.nvidia.com/v1",),
    "cloudflare": ("https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1",),
}

_SENSITIVE_KEY_MARKERS: tuple[str, ...] = (
    "api_key", "apikey", "token", "secret", "password", "passwd",
    "access_token", "refresh_token", "oauth", "auth", "credential",
    "private_key", "bearer",
)


def validate_cloudflare_account_id(account_id: str | None) -> str:
    """Validate that account_id is a non-empty, 32-character hexadecimal string."""
    raw = str(account_id or "").strip()
    if not raw or not re.fullmatch(r"^[0-9a-fA-F]{32}$", raw):
        raise OrchestratorError(
            f"[CLOUDFLARE ENDPOINT] Invalid Cloudflare account ID '{raw}'; "
            "must be a valid 32-character hexadecimal string."
        )
    return raw


def get_approved_cloudflare_endpoint(account_id: str | None = None) -> str:
    """Return the exact approved Cloudflare Workers AI endpoint for the account ID."""
    raw_acc = account_id if account_id is not None else os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    valid_acc = validate_cloudflare_account_id(raw_acc)
    return f"https://api.cloudflare.com/client/v4/accounts/{valid_acc}/ai/v1"


def validate_provider_endpoint_url(raw_url: str, approved_prov: str) -> None:
    """Validate a provider endpoint without permitting remote Ollama routing.

    Cloud providers must match their exact approved HTTPS host/path on port 443.
    Ollama is the sole HTTP exception and must use localhost or 127.0.0.1 on
    port 11434 with no path, credentials, query string, or fragment.
    """
    if not raw_url or not isinstance(raw_url, str) or not raw_url.strip():
        return

    cleaned = raw_url.strip()
    norm_prov = (approved_prov or "").strip().lower()

    # Ollama is the sole HTTP exception: it must remain on the local machine,
    # use its standard port, and have no URL path, credentials, query, or fragment.
    if norm_prov == "ollama":
        try:
            parsed_local = urlsplit(cleaned)
            local_port = parsed_local.port
        except Exception as exc:
            raise OrchestratorError(
                f"[SECURITY BLOCK] Malformed local Ollama endpoint URL: {exc}"
            ) from exc
        local_host = (parsed_local.hostname or "").lower()
        if (
            parsed_local.scheme.lower() != "http"
            or local_host not in {"localhost", "127.0.0.1"}
            or local_port != 11434
            or parsed_local.username
            or parsed_local.password
            or "@" in (parsed_local.netloc or "")
            or parsed_local.query
            or parsed_local.fragment
            or parsed_local.path
        ):
            raise OrchestratorError(
                f"[SECURITY BLOCK] Ollama endpoint must be exactly local loopback HTTP on port 11434; rejected '{cleaned}'."
            )
        return

    if norm_prov in ("cloudflare", "openai-compatible"):
        cf_account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
        if not cf_account or not re.fullmatch(r"^[0-9a-fA-F]{32}$", cf_account):
            raise OrchestratorError(
                f"[SECURITY BLOCK] Invalid or missing CLOUDFLARE_ACCOUNT_ID '{cf_account}'; "
                "must be a valid 32-character hexadecimal string."
            )
        allowed_list = (f"https://api.cloudflare.com/client/v4/accounts/{cf_account}/ai/v1",)
    else:
        allowed_list = APPROVED_PROVIDER_ENDPOINTS.get(norm_prov)
        if not allowed_list:
            raise OrchestratorError(
                f"[SECURITY BLOCK] Custom endpoint override '{cleaned}' is forbidden: "
                f"provider '{approved_prov}' has no approved endpoint definitions."
            )

    try:
        parsed = urlsplit(cleaned)
    except Exception as exc:
        raise OrchestratorError(
            f"[SECURITY BLOCK] Malformed endpoint URL in profile: {exc}"
        ) from exc

    if parsed.scheme.lower() != "https":
        raise OrchestratorError(
            f"[SECURITY BLOCK] Insecure or non-HTTPS endpoint override '{cleaned}' for provider '{approved_prov}' is forbidden."
        )

    if parsed.username or parsed.password or ("@" in (parsed.netloc or "")):
        raise OrchestratorError(
            "[SECURITY BLOCK] User information in endpoint URL is forbidden."
        )

    if parsed.query or parsed.fragment:
        raise OrchestratorError(
            "[SECURITY BLOCK] Query strings and fragments in endpoint URL are forbidden."
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise OrchestratorError(f"[SECURITY BLOCK] Invalid port in endpoint URL: {exc}") from exc

    if port is not None and port != 443:
        raise OrchestratorError(
            f"[SECURITY BLOCK] Unexpected port {port} in endpoint URL for provider '{approved_prov}' is forbidden."
        )

    target_host = (parsed.hostname or "").strip().lower()
    if not target_host:
        raise OrchestratorError(
            "[SECURITY BLOCK] Missing hostname in endpoint URL."
        )

    # Normalize target path: collapse multiple slashes, strip trailing slash
    target_path = re.sub(r"/+", "/", parsed.path).rstrip("/")

    matched = False
    for allowed_str in allowed_list:
        allowed_parsed = urlsplit(allowed_str)
        allowed_host = (allowed_parsed.hostname or "").strip().lower()
        allowed_path = re.sub(r"/+", "/", allowed_parsed.path).rstrip("/")

        # Hostname must match EXACTLY (not startswith, not endswith)
        if target_host != allowed_host:
            continue

        # Path must match exactly (allowing for trailing slash differences)
        if target_path == allowed_path:
            matched = True
            break

    if not matched:
        raise OrchestratorError(
            f"[SECURITY BLOCK] Unauthorized endpoint override URL '{cleaned}' for provider '{approved_prov}'. "
            f"Host or path boundary does not match approved endpoints: {allowed_list}"
        )


def validate_evaluation_workspace(raw_path: str | Path) -> Path:
    """Strictly validate and isolate an external scratch workspace for evaluation runs.

    Enforces:
      1. Mandatory non-empty absolute path string.
      2. Rejection of symlinks and Windows junctions on every existing component before resolution.
      3. Strict containment: workspace cannot be the repo root, inside the repo root, or an ancestor containing the repo root.
      4. Target directory must be empty if it exists, or created fresh.
      5. Post-creation verification that the target did not become a symlink/junction.
    """
    raw = str(raw_path or "").strip()
    if not raw:
        raise OrchestratorError(
            "[WORKSPACE CONTAINMENT] Evaluation runs require an explicit absolute scratch workspace via --project <path>."
        )
    p = Path(raw)
    if not p.is_absolute():
        raise OrchestratorError(
            f"[WORKSPACE CONTAINMENT] Evaluation workspace path must be absolute; got relative path '{raw}'."
        )

    # 1. Lexical ancestor check for symlinks/junctions before resolution
    curr = p
    checked = []
    while curr != curr.parent:
        checked.append(curr)
        curr = curr.parent
    checked.append(curr)
    for comp in reversed(checked):
        if os.path.lexists(comp) and is_symlink_or_junction(comp):
            raise OrchestratorError(
                f"[WORKSPACE CONTAINMENT] Symlink or junction detected in workspace path component: '{comp}'"
            )

    # 2. Boundary checks against repository root
    repo_root = Path(__file__).resolve(strict=True).parent
    resolved = p.resolve(strict=False)
    if resolved == repo_root:
        raise OrchestratorError(
            f"[WORKSPACE CONTAINMENT] Evaluation workspace cannot be the orchestrator repository root '{repo_root}'."
        )
    try:
        resolved.relative_to(repo_root)
        raise OrchestratorError(
            f"[WORKSPACE CONTAINMENT] Evaluation workspace '{resolved}' cannot be inside the orchestrator repository '{repo_root}'."
        )
    except ValueError:
        pass
    try:
        repo_root.relative_to(resolved)
        raise OrchestratorError(
            f"[WORKSPACE CONTAINMENT] Evaluation workspace '{resolved}' cannot contain the orchestrator repository '{repo_root}'."
        )
    except ValueError:
        pass

    # 3. Create or verify empty directory
    if not resolved.exists():
        try:
            resolved.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise OrchestratorError(f"Failed to create evaluation scratch workspace '{resolved}': {exc}") from exc
    else:
        if not resolved.is_dir():
            raise OrchestratorError(f"[WORKSPACE CONTAINMENT] Evaluation workspace '{resolved}' is not a directory.")
        try:
            entries = list(resolved.iterdir())
        except OSError as exc:
            raise OrchestratorError(f"[WORKSPACE CONTAINMENT] Failed to inspect evaluation workspace '{resolved}': {exc}") from exc
        if entries:
            raise OrchestratorError(
                f"[WORKSPACE CONTAINMENT] Evaluation scratch directory '{resolved}' must be completely empty. "
                f"Found {len(entries)} items: {[e.name for e in entries[:3]]}"
            )

    # 4. Post-creation symlink verification
    if is_symlink_or_junction(resolved):
        raise OrchestratorError(f"[WORKSPACE CONTAINMENT] Evaluation workspace '{resolved}' resolved to a symlink or junction.")

    return resolved


def verify_scratch_workspace_safe(path: Path) -> None:
    """Pre-launch gate re-checking that the scratch workspace remains a safe, isolated directory."""
    if not path.is_absolute():
        raise OrchestratorError(f"[SECURITY BLOCK] Launch workspace path '{path}' is not absolute.")
    if not path.exists() or not path.is_dir():
        raise OrchestratorError(f"[SECURITY BLOCK] Launch workspace '{path}' is not an accessible directory.")
    if is_symlink_or_junction(path):
        raise OrchestratorError(f"[SECURITY BLOCK] Launch workspace '{path}' is a symlink or junction.")
    repo_root = Path(__file__).resolve(strict=True).parent
    resolved = path.resolve(strict=True)
    if resolved == repo_root:
        raise OrchestratorError(f"[SECURITY BLOCK] Launch workspace cannot be repository root '{repo_root}'.")
    try:
        resolved.relative_to(repo_root)
        raise OrchestratorError(f"[SECURITY BLOCK] Launch workspace '{resolved}' is inside repository root '{repo_root}'.")
    except ValueError:
        pass


def get_agent_isolated_profile_dir(
    agent_name: str,
    provider: str | None = None,
    model: str | None = None,
) -> Path:
    """Return an orchestrator-managed per-agent directory for Cline configuration.

    Uses a deterministic slug and cryptographic hash of agent identity to ensure
    that restarts of the same agent reuse its profile while different agents remain isolated.
    """
    safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", str(agent_name or "unknown")).strip("_") or "cline_agent"
    ident = f"{safe_name}::{(provider or '').strip().lower()}::{(model or '').strip()}"
    ident_hash = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:12]
    dir_name = f"{safe_name}_{ident_hash}"

    base_dir = STATE_DIR / "cline_isolated_profiles"
    profile_dir = base_dir / dir_name
    try:
        # Do not let profile provisioning follow a pre-existing link in the
        # orchestrator state/profile path. Child directories are created later by
        # validate_isolated_profile(), after their entries have been checked.
        for candidate, description in (
            (STATE_DIR, "orchestrator state directory"),
            (base_dir, "Cline profile base directory"),
            (profile_dir, "per-agent Cline profile directory"),
        ):
            if os.path.lexists(candidate) and is_symlink_or_junction(candidate):
                raise OrchestratorError(
                    f"[SECURITY BLOCK] Unexpected symlink/junction for {description}: '{candidate}'"
                )
        profile_dir.mkdir(parents=True, exist_ok=True)
        for candidate, description in (
            (STATE_DIR, "orchestrator state directory"),
            (base_dir, "Cline profile base directory"),
            (profile_dir, "per-agent Cline profile directory"),
        ):
            if is_symlink_or_junction(candidate):
                raise OrchestratorError(
                    f"[SECURITY BLOCK] Cline profile path became a symlink/junction ({description}): '{candidate}'"
                )
    except OrchestratorError:
        raise
    except OSError as exc:
        raise OrchestratorError(f"Failed to create isolated profile directory '{profile_dir}': {exc}") from exc
    return profile_dir


def _validate_profile_dict(
    obj: Any,
    file_path: Path,
    approved_prov: str,
    approved_mod: str,
    path_prefix: str = "",
) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            curr_path = f"{path_prefix}.{k}" if path_prefix else str(k)
            k_lower = str(k).lower().replace("-", "_")

            # Detect saved credentials / secret keys
            if any(marker in k_lower for marker in _SENSITIVE_KEY_MARKERS):
                safe_ollama_token_source = (
                    approved_prov == "ollama"
                    and curr_path.casefold() == "providers.ollama.tokensource"
                    and isinstance(v, str)
                    and v.strip().casefold() == "manual"
                )
                if v and str(v).strip() and not safe_ollama_token_source:
                    raise OrchestratorError(
                        f"[SECURITY BLOCK] Unexpected saved credential found in field '{curr_path}' "
                        f"in profile '{file_path}'. Persisted credentials in isolated profiles are forbidden."
                    )

            # Detect unexpected provider configurations
            if k_lower in {"provider", "apiprovider", "currentprovider", "lastusedprovider"}:
                found_prov = str(v).strip().lower()
                if found_prov and found_prov != approved_prov:
                    raise OrchestratorError(
                        f"[SECURITY BLOCK] Unexpected provider '{found_prov}' found in field '{curr_path}' "
                        f"in profile '{file_path}'; expected approved provider '{approved_prov}'."
                    )

            # Detect active model mismatch outside catalogs
            if k_lower in {"currentmodelid", "selectedmodel", "activemodel", "modelid", "model"}:
                is_catalog = any(m in curr_path.lower() for m in ("availablemodels", "models", "options", "catalog"))
                if not is_catalog:
                    found_mod = str(v).strip()
                    if found_mod and approved_mod and found_mod != approved_mod.strip():
                        raise OrchestratorError(
                            f"[SECURITY BLOCK] Active model mismatch in field '{curr_path}' "
                            f"in profile '{file_path}'; found '{found_mod}', expected approved model '{approved_mod}'."
                        )

            # Detect custom baseUrl / endpoint overrides
            if k_lower in {"baseurl", "base_url", "apiurl", "api_url", "endpoint", "customendpoint"}:
                found_url = str(v).strip()
                if found_url:
                    validate_provider_endpoint_url(found_url, approved_prov)

            # Detect custom headers
            if k_lower in {"customheaders", "custom_headers", "requestheaders", "request_headers", "headers"}:
                if v and (not isinstance(v, dict) or len(v) > 0):
                    raise OrchestratorError(
                        f"[SECURITY BLOCK] Custom request headers found in field '{curr_path}' "
                        f"in profile '{file_path}'. Custom headers in isolated profiles are forbidden."
                    )

            _validate_profile_dict(v, file_path, approved_prov, approved_mod, curr_path)

    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _validate_profile_dict(item, file_path, approved_prov, approved_mod, f"{path_prefix}[{idx}]")



def _validate_cline_hub_runtime_lock(data: Any, file_path: Path) -> None:
    """Validate Cline's one local Hub discovery record.

    Cline stores a local IPC auth token in this exact runtime file. The token is
    allowed only here; provider settings and every other profile file continue
    through the normal secret-key scanner.
    """
    def reject(reason: str) -> None:
        raise OrchestratorError(
            f"[SECURITY BLOCK] Invalid Cline Hub runtime lock '{file_path}': {reason}"
        )

    expected_keys = {
        "hubId", "protocolVersion", "minClientProtocolVersion",
        "maxClientProtocolVersion", "capabilities", "coreVersion", "buildId",
        "authToken", "host", "port", "url", "pid", "startedAt", "updatedAt",
    }
    if not isinstance(data, dict) or set(data) != expected_keys:
        reject("unexpected or missing fields")

    def bounded_text(value: Any, field: str = "value", maximum: int = 128) -> bool:
        return (
            isinstance(value, str)
            and 0 < len(value) <= maximum
            and all(ch.isprintable() for ch in value)
        )

    if not bounded_text(data["hubId"]) or not data["hubId"].startswith("hub_"):
        reject("invalid hubId")
    for field in ("protocolVersion", "minClientProtocolVersion", "maxClientProtocolVersion"):
        if not bounded_text(data[field], field, 32):
            reject(f"invalid {field}")
    for field in ("coreVersion", "buildId"):
        if not bounded_text(data[field], field, 128):
            reject(f"invalid {field}")

    capabilities = data["capabilities"]
    if (
        not isinstance(capabilities, list)
        or not capabilities
        or len(capabilities) > 128
        or any(not bounded_text(item, "capability", 64) for item in capabilities)
        or len(set(capabilities)) != len(capabilities)
    ):
        reject("invalid capabilities")

    # This is Cline's local Hub IPC credential, not a provider/API credential.
    # Keep it opaque and never include its value in an exception or log.
    auth_token = data["authToken"]
    if (
        not isinstance(auth_token, str)
        or len(auth_token) != 64
        or not auth_token.isascii()
        or not auth_token.isprintable()
        or any(ch.isspace() for ch in auth_token)
    ):
        reject("invalid authToken format")

    if data["host"] != "127.0.0.1":
        reject("Hub host must be loopback-only")
    port = data["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        reject("invalid Hub port")
    if data["url"] != f"ws://127.0.0.1:{port}/hub":
        reject("Hub URL does not match the loopback host and port")
    pid = data["pid"]
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        reject("invalid Hub process ID")

    from datetime import datetime

    parsed_times = []
    for field in ("startedAt", "updatedAt"):
        value = data[field]
        if not bounded_text(value, field, 64):
            reject(f"invalid {field}")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            reject(f"invalid {field}")
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            reject(f"{field} must include a timezone")
        parsed_times.append(parsed)
    if parsed_times[1] < parsed_times[0]:
        reject("updatedAt precedes startedAt")


def validate_isolated_profile(
    profile_dir: Path | str,
    approved_provider: str,
    approved_model: str,
) -> None:
    """Validate Cline profile configuration without following links or skipping errors.

    The isolated profile, its settings/data directories, and every scanned child
    must be ordinary filesystem entries. Unreadable directories, links/junctions,
    and path escapes fail closed before Cline is launched.
    """
    requested_dir = Path(profile_dir)

    def reject_link(path: Path, description: str) -> None:
        try:
            if is_symlink_or_junction(path):
                raise OrchestratorError(
                    f"[SECURITY BLOCK] Unexpected symlink/junction for {description}: '{path}'"
                )
        except OSError as exc:
            raise OrchestratorError(
                f"[SECURITY BLOCK] Cannot safely inspect {description} '{path}': {exc}"
            ) from exc

    try:
        # Check the profile root before resolving it; resolve() alone would hide
        # the fact that the caller supplied a symlink/junction.
        if os.path.lexists(requested_dir):
            reject_link(requested_dir, "isolated profile root")
        requested_dir.mkdir(parents=True, exist_ok=True)
        reject_link(requested_dir, "isolated profile root")
        p_dir = requested_dir.resolve(strict=True)
        if not p_dir.is_dir():
            raise OrchestratorError(f"Isolated profile is not a directory: '{p_dir}'")
    except OrchestratorError:
        raise
    except OSError as exc:
        raise OrchestratorError(
            f"Failed to create or access isolated profile directory '{requested_dir}': {exc}"
        ) from exc

    settings_dir = p_dir / "settings"
    data_dir = p_dir / "data"
    try:
        for child_dir, description in (
            (settings_dir, "settings directory"),
            (data_dir, "data directory"),
        ):
            if os.path.lexists(child_dir):
                reject_link(child_dir, description)
            child_dir.mkdir(parents=True, exist_ok=True)
            reject_link(child_dir, description)
    except OrchestratorError:
        raise
    except OSError as exc:
        raise OrchestratorError(f"Failed to access isolated profile directories: {exc}") from exc

    norm_prov = (approved_provider or "").strip().lower()
    if norm_prov == "cloudflare":
        norm_prov = "openai-compatible"
    norm_mod = (approved_model or "").strip()

    # Ensure canonical profile files exist without following a file symlink.
    for filename in ("providers.json", "global-settings.json"):
        target_file = settings_dir / filename
        if os.path.lexists(target_file):
            reject_link(target_file, "canonical profile settings file")
        else:
            try:
                target_file.write_text("{}", encoding="utf-8")
            except OSError as exc:
                raise OrchestratorError(
                    f"Failed to initialize profile file '{target_file}': {exc}"
                ) from exc

    # For openai-compatible Cloudflare route, configure isolated providers.json
    # with only non-secret provider/model/baseUrl settings.
    if norm_prov == "openai-compatible":
        providers_file = settings_dir / "providers.json"
        endpoint = get_approved_cloudflare_endpoint()
        try:
            p_data = json.loads(providers_file.read_text(encoding="utf-8-sig")) if providers_file.exists() else {}
        except Exception:
            p_data = None
        if isinstance(p_data, dict):
            if not p_data or p_data == {}:
                p_data = {
                    "version": 1,
                    "lastUsedProvider": "openai-compatible",
                    "providers": {
                        "openai-compatible": {
                            "settings": {
                                "provider": "openai-compatible",
                                "model": norm_mod,
                                "baseUrl": endpoint,
                                "openAiBaseUrl": endpoint,
                                "openAiModelId": norm_mod,
                            }
                        }
                    }
                }
                providers_file.write_text(json.dumps(p_data, indent=2, ensure_ascii=False), encoding="utf-8")
            else:
                prov_entry = p_data.get("providers", {}).get("openai-compatible", {}) if isinstance(p_data.get("providers"), dict) else {}
                st = prov_entry.get("settings") if isinstance(prov_entry, dict) else None
                if isinstance(st, dict) and not st.get("baseUrl") and not st.get("openAiBaseUrl"):
                    st["baseUrl"] = endpoint
                    st["openAiBaseUrl"] = endpoint
                    st.setdefault("provider", "openai-compatible")
                    st.setdefault("model", norm_mod)
                    providers_file.write_text(json.dumps(p_data, indent=2, ensure_ascii=False), encoding="utf-8")

    # Provision a minimal, credential-free Ollama profile using only loopback HTTP.
    # Existing profile content is accepted only when it matches this known schema;
    # do not merge arbitrary provider settings into an isolated runtime profile.
    if norm_prov == "ollama":
        providers_file = settings_dir / "providers.json"
        expected_settings = {
            "provider": "ollama",
            "model": norm_mod,
            "protocol": "openai-chat",
            "client": "ai-sdk-community",
            "baseUrl": OLLAMA_LOCAL_BASE_URL,
        }
        expected_profile = {
            "version": 1,
            "lastUsedProvider": "ollama",
            "providers": {"ollama": {"settings": expected_settings}},
        }
        try:
            current_profile = json.loads(providers_file.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise OrchestratorError(
                f"[SECURITY BLOCK] Invalid Ollama provider settings in '{providers_file}'."
            ) from exc
        if current_profile == {}:
            providers_file.write_text(
                json.dumps(expected_profile, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        else:
            valid_shape = (
                isinstance(current_profile, dict)
                and set(current_profile).issubset({"version", "lastUsedProvider", "providers"})
                and current_profile.get("version") == 1
                and current_profile.get("lastUsedProvider") == "ollama"
                and isinstance(current_profile.get("providers"), dict)
                and set(current_profile["providers"]) == {"ollama"}
            )
            entry = current_profile.get("providers", {}).get("ollama", {}) if valid_shape else {}
            valid_shape = (
                valid_shape
                and isinstance(entry, dict)
                and set(entry).issubset({"settings", "updatedAt", "tokenSource"})
                and ("tokenSource" not in entry or entry.get("tokenSource") == "manual")
                and entry.get("settings") == expected_settings
            )
            if not valid_shape:
                raise OrchestratorError(
                    f"[SECURITY BLOCK] Existing Ollama provider settings in '{providers_file}' "
                    "do not match the approved credential-free local profile."
                )

    # Discover and audit relevant config files. A walk error must abort the audit;
    # silently skipping an inaccessible folder could hide persisted credentials.
    config_files: list[Path] = []
    cline_hub_lock_files: list[Path] = []
    excluded_data_dirs = {"sessions", "checkpoint-scratch", "cache", "db"}

    def profile_walk_error(exc: OSError) -> None:
        raise OrchestratorError(
            f"[SECURITY BLOCK] Incomplete isolated-profile scan; cannot audit '{p_dir}': {exc}"
        ) from exc

    for root, dirs, files in os.walk(
        p_dir, topdown=True, followlinks=False, onerror=profile_walk_error
    ):
        root_path = Path(root)
        safe_dirs: list[str] = []
        for dirname in dirs:
            child_dir = root_path / dirname
            reject_link(child_dir, "profile directory entry")
            if dirname.lower() not in excluded_data_dirs:
                safe_dirs.append(dirname)
        dirs[:] = safe_dirs

        for filename in files:
            target_file = root_path / filename
            reject_link(target_file, "profile file entry")
            if filename.lower().endswith((".json", ".yaml", ".yml")):
                try:
                    resolved_file = target_file.resolve(strict=True)
                    resolved_file.relative_to(p_dir)
                except (OSError, ValueError) as exc:
                    raise OrchestratorError(
                        f"[SECURITY BLOCK] Profile configuration path escapes or cannot be resolved: '{target_file}'"
                    ) from exc
                relative_parts = tuple(part.casefold() for part in target_file.relative_to(p_dir).parts)
                if relative_parts == ("data", "locks", "hub", "production.json"):
                    cline_hub_lock_files.append(target_file)
                else:
                    config_files.append(target_file)

    # Validate only this exact Cline runtime record with its narrow local-IPC
    # schema. Do not exempt the rest of data/locks or any other profile file.
    for hub_lock_file in cline_hub_lock_files:
        try:
            hub_data = json.loads(hub_lock_file.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise OrchestratorError(
                f"[SECURITY BLOCK] Corrupted Cline Hub runtime lock '{hub_lock_file}'."
            ) from exc
        _validate_cline_hub_runtime_lock(hub_data, hub_lock_file)
        # Run the ordinary recursive audit on every field except the one
        # narrowly permitted local Hub IPC token.
        safe_hub_data = {key: value for key, value in hub_data.items() if key != "authToken"}
        _validate_profile_dict(safe_hub_data, hub_lock_file, norm_prov, norm_mod)

    if not config_files:
        raise OrchestratorError(
            f"[SECURITY BLOCK] No configuration files found in profile '{p_dir}'. Cannot establish active configuration."
        )

    for target_file in sorted(config_files):
        try:
            content = target_file.read_text(encoding="utf-8")
            data = json.loads(content)
        except Exception as exc:
            raise OrchestratorError(
                f"[SECURITY BLOCK] Corrupted or invalid JSON in profile settings file '{target_file}'. "
                "Cannot safely launch agent."
            ) from exc

        if not isinstance(data, dict):
            raise OrchestratorError(
                f"[SECURITY BLOCK] Profile settings file '{target_file}' must contain a JSON object. "
                "Cannot safely launch agent."
            )

        # Audit recursive structures
        _validate_profile_dict(data, target_file, norm_prov, norm_mod)

        # Deep audit for providers.json schema
        if target_file.name.lower() == "providers.json":
            lup = str(data.get("lastUsedProvider") or "").strip().lower()
            if lup and lup != norm_prov:
                raise OrchestratorError(
                    f"[SECURITY BLOCK] Active provider mismatch in '{target_file}': "
                    f"lastUsedProvider is '{lup}', expected approved provider '{norm_prov}'."
                )

            providers_obj = data.get("providers")
            if isinstance(providers_obj, dict):
                for p_name, p_entry in providers_obj.items():
                    if isinstance(p_entry, dict):
                        st = p_entry.get("settings")
                        if isinstance(st, dict):
                            p_id = str(st.get("provider") or p_name or "").strip().lower()
                            if p_id == norm_prov:
                                for m_key in ("model", "modelId", "selectedModel", "activeModel"):
                                    configured_mod = st.get(m_key)
                                    if configured_mod and isinstance(configured_mod, str) and configured_mod.strip():
                                        if configured_mod.strip() != norm_mod:
                                            raise OrchestratorError(
                                                f"[SECURITY BLOCK] Active model mismatch in '{target_file}': "
                                                f"persisted model for '{norm_prov}' is '{configured_mod.strip()}', "
                                                f"expected approved model '{norm_mod}'."
                                            )
                            elif lup == p_id:
                                raise OrchestratorError(
                                    f"[SECURITY BLOCK] Unexpected active provider '{p_id}' configured in '{target_file}'; "
                                    f"expected approved provider '{norm_prov}'."
                                )


def verify_cline_launch_argv(
    cmd: list[str],
    expected_provider: str,
    expected_model: str,
    expected_config: str | Path,
) -> None:
    """Validate that the exact final argv for a Cline CLI process matches canonical policy.

    Fails closed if arguments are duplicated, missing, unapproved, or contradictory.
    """
    if not cmd or not isinstance(cmd, list):
        raise OrchestratorError("[LAUNCH GATE] Cline launch command is empty or not a list")

    tokens: list[str] = []
    if len(cmd) >= 5 and Path(cmd[0]).name.lower() in {"cmd.exe", "cmd"} and cmd[1:4] == ["/d", "/s", "/c"]:
        raw_cmdline = cmd[4]
        try:
            tokens = shlex.split(raw_cmdline, posix=False)
        except Exception:
            tokens = raw_cmdline.split()
    elif len(cmd) >= 8 and Path(cmd[0]).name.lower() in {"powershell.exe", "pwsh.exe", "powershell", "pwsh"}:
        tokens = [cmd[6]] + list(cmd[7:])
    else:
        tokens = list(cmd)

    args = tokens[1:]

    forbidden_exact = {
        "--json", "-y", "--yolo", "--yes", "-Y",
        "--assume-yes", "--non-interactive", "--unattended",
        "--dangerously-skip-permissions", "--always-approve",
    }
    for arg in args:
        arg_lower = arg.lower()
        if arg in forbidden_exact or arg_lower in forbidden_exact:
            raise OrchestratorError(f"[LAUNCH GATE] Forbidden flag '{arg}' found in final Cline argv")
        if arg_lower.startswith(("--dangerously-", "--unattended")):
            raise OrchestratorError(f"[LAUNCH GATE] Forbidden unattended flag '{arg}' found in final Cline argv")

    provider_count = 0
    model_count = 0
    config_count = 0
    auto_approve_count = 0
    acp_count = 0

    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--provider", "-P"):
            provider_count += 1
            if provider_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --provider must appear exactly once in final argv (duplicate found)")
            if i + 1 >= len(args):
                raise OrchestratorError("[LAUNCH GATE] Missing value for --provider in final argv")
            val = args[i + 1].strip().lower()
            if val != expected_provider.strip().lower():
                raise OrchestratorError(
                    f"[LAUNCH GATE] Final argv provider '{val}' does not match expected canonical provider '{expected_provider}'"
                )
            i += 2
            continue
        elif arg.startswith(("--provider=", "-P=")):
            provider_count += 1
            if provider_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --provider must appear exactly once in final argv (duplicate found)")
            val = arg.split("=", 1)[1].strip().lower()
            if val != expected_provider.strip().lower():
                raise OrchestratorError(
                    f"[LAUNCH GATE] Final argv provider '{val}' does not match expected canonical provider '{expected_provider}'"
                )
            i += 1
            continue

        if arg in ("--model", "-m"):
            model_count += 1
            if model_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --model must appear exactly once in final argv (duplicate found)")
            if i + 1 >= len(args):
                raise OrchestratorError("[LAUNCH GATE] Missing value for --model in final argv")
            val = args[i + 1].strip()
            if val != expected_model.strip():
                raise OrchestratorError(
                    f"[LAUNCH GATE] Final argv model '{val}' does not match expected canonical model '{expected_model}'"
                )
            i += 2
            continue
        elif arg.startswith(("--model=", "-m=")):
            model_count += 1
            if model_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --model must appear exactly once in final argv (duplicate found)")
            val = arg.split("=", 1)[1].strip()
            if val != expected_model.strip():
                raise OrchestratorError(
                    f"[LAUNCH GATE] Final argv model '{val}' does not match expected canonical model '{expected_model}'"
                )
            i += 1
            continue

        if arg == "--config":
            config_count += 1
            if config_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --config must appear exactly once in final argv (duplicate found)")
            if i + 1 >= len(args):
                raise OrchestratorError("[LAUNCH GATE] Missing value for --config in final argv")
            val = str(Path(args[i + 1]).resolve(strict=False))
            expected_resolved = str(Path(expected_config).resolve(strict=False))
            if val.casefold() != expected_resolved.casefold():
                raise OrchestratorError(
                    f"[LAUNCH GATE] Final argv --config '{val}' does not match expected isolated path '{expected_resolved}'"
                )
            i += 2
            continue
        elif arg.startswith("--config="):
            config_count += 1
            if config_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --config must appear exactly once in final argv (duplicate found)")
            val = str(Path(arg.split("=", 1)[1].strip()).resolve(strict=False))
            expected_resolved = str(Path(expected_config).resolve(strict=False))
            if val.casefold() != expected_resolved.casefold():
                raise OrchestratorError(
                    f"[LAUNCH GATE] Final argv --config '{val}' does not match expected isolated path '{expected_resolved}'"
                )
            i += 1
            continue

        if arg == "--auto-approve":
            auto_approve_count += 1
            if i + 1 < len(args) and args[i + 1].strip().lower() in ("true", "false"):
                i += 2
            else:
                i += 1
            continue
        elif arg.startswith("--auto-approve="):
            auto_approve_count += 1
            i += 1
            continue

        if arg == "--acp":
            acp_count += 1
            if acp_count > 1:
                raise OrchestratorError("[LAUNCH GATE] --acp must appear exactly once in final argv (duplicate found)")
            i += 1
            continue

        i += 1

    if provider_count != 1:
        raise OrchestratorError(f"[LAUNCH GATE] --provider must appear exactly once in final argv (found {provider_count})")
    if model_count != 1:
        raise OrchestratorError(f"[LAUNCH GATE] --model must appear exactly once in final argv (found {model_count})")
    if config_count != 1:
        raise OrchestratorError(f"[LAUNCH GATE] --config must appear exactly once in final argv (found {config_count})")
    if acp_count != 1:
        if acp_count == 0:
            raise OrchestratorError("[LAUNCH GATE] --acp flag is missing from final argv (must appear exactly once)")
        raise OrchestratorError(f"[LAUNCH GATE] --acp must appear exactly once in final argv (duplicate found, count={acp_count})")


def build_cline_isolated_env(
    agent_prov: str | None,
    agent_mod: str | None,
    agent_name: str = "unknown",
    config_dir: Path | str | None = None,
) -> dict[str, str]:
    """Return a minimal, isolated env for a Cline CLI subprocess.

    Pre-launch gate:
      1. Provider must be in _CLINE_APPROVED_PROVIDERS.
      2. Ollama is allowed only through a credential-free loopback profile.
      3. Model must be non-empty.
      4. Required cloud credential must exist in parent environment; Ollama needs none.
      5. Isolates configuration directory via CLINE_DIR, CLINE_DATA_DIR,
         CLINE_PROVIDER_SETTINGS_PATH to an orchestrator-managed isolated path so
         the user's ~/.cline profiles or OAuth tokens are never read or restored.
      6. Validates isolated profile contents against unexpected saved credentials,
         unauthorized providers, endpoint overrides, or corrupt JSON (Correction C).
    """
    norm_prov = (agent_prov or "").strip().lower()
    if norm_prov == "cloudflare":
        norm_prov = "openai-compatible"
    policy_prov = "cloudflare" if norm_prov == "openai-compatible" else norm_prov

    # --- Pre-launch provider validation ---
    if not norm_prov:
        raise OrchestratorError(
            f"[CLINE ENV] Agent '{agent_name}' has no --provider in its args. "
            "A provider is required for environment isolation."
        )
    if policy_prov not in _CLINE_APPROVED_PROVIDERS:
        raise OrchestratorError(
            f"[CLINE ENV] Agent '{agent_name}' requests provider '{norm_prov}' "
            f"which is not in the approved set {sorted(_CLINE_APPROVED_PROVIDERS)}. "
            "Add the provider to _CLINE_APPROVED_PROVIDERS and provider_policy.py "
            "before enabling this route."
        )

    # --- Pre-launch model validation ---
    if not agent_mod or not agent_mod.strip():
        raise OrchestratorError(
            f"[CLINE ENV] Agent '{agent_name}' (provider={norm_prov}) has no "
            "--model in its args. A model is required; refusing to launch."
        )
    if norm_prov == "openai-compatible":
        if agent_mod.strip().lower() != "@cf/zai-org/glm-4.7-flash":
            raise OrchestratorError(
                f"[CLINE ENV] Agent '{agent_name}': Provider 'openai-compatible' is only permitted "
                f"with model '@cf/zai-org/glm-4.7-flash'; model '{agent_mod}' is rejected."
            )

    # --- Profile and data isolation (Option A - Redirect user profile paths) ---
    # Keep the caller's lexical path until validation has inspected it; resolving
    # it first would hide a profile-root symlink/junction from the audit.
    if config_dir is not None:
        isolated_dir = Path(config_dir)
    else:
        isolated_dir = get_agent_isolated_profile_dir(agent_name, norm_prov, agent_mod.strip())

    validate_isolated_profile(isolated_dir, norm_prov, agent_mod.strip())
    isolated_dir = isolated_dir.resolve(strict=True)

    # Create Windows profile directories only after the root/profile audit. Check
    # each existing component before mkdir so a pre-planted junction is rejected.
    appdata_root = isolated_dir / "AppData"
    appdata_roaming = appdata_root / "Roaming"
    appdata_local = appdata_root / "Local"
    temp_dir = isolated_dir / "temp"
    for profile_child in (appdata_root, appdata_roaming, appdata_local, temp_dir):
        if os.path.lexists(profile_child) and is_symlink_or_junction(profile_child):
            raise OrchestratorError(
                f"[SECURITY BLOCK] Unexpected symlink/junction in isolated Cline profile: '{profile_child}'"
            )
        profile_child.mkdir(parents=True, exist_ok=True)
        if is_symlink_or_junction(profile_child):
            raise OrchestratorError(
                f"[SECURITY BLOCK] Isolated Cline profile path became a symlink/junction: '{profile_child}'"
            )

    # --- Build the isolated env starting from required Windows/Node runtime vars only ---
    isolated: dict[str, str] = {}
    for var in _CLINE_REQUIRED_WIN_VARS:
        val = os.environ.get(var, "")
        if val:
            isolated[var] = val

    # Override/redirect user profile paths to isolated directories (Option A)
    isolated["USERPROFILE"] = str(isolated_dir)
    isolated["HOME"] = str(isolated_dir)
    drive = isolated_dir.drive or os.environ.get("SYSTEMDRIVE", "C:")
    isolated["HOMEDRIVE"] = drive
    isolated["HOMEPATH"] = str(isolated_dir)[len(drive):]
    isolated["APPDATA"] = str(appdata_roaming)
    isolated["LOCALAPPDATA"] = str(appdata_local)
    isolated["USERNAME"] = "orchestrator_agent"

    isolated["CLINE_DIR"] = str(isolated_dir)
    isolated["CLINE_DATA_DIR"] = str(isolated_dir / "data")
    isolated["CLINE_PROVIDER_SETTINGS_PATH"] = str(isolated_dir / "settings" / "providers.json")
    isolated["CLINE_GLOBAL_SETTINGS_PATH"] = str(isolated_dir / "settings" / "global-settings.json")

    # --- Inject exactly the approved provider + credential ---
    _PROVIDER_CREDENTIAL_MAP: dict[str, str] = {
        "gemini":     "GEMINI_API_KEY",
        "groq":       "GROQ_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
        "cohere":     "COHERE_API_KEY",
        "nvidia":     "NVIDIA_API_KEY",
    }
    isolated["CLINE_PROVIDER"] = norm_prov
    isolated["CLINE_MODEL"] = agent_mod.strip()

    if norm_prov == "openai-compatible":
        validate_cloudflare_account_id(os.environ.get("CLOUDFLARE_ACCOUNT_ID"))
        cf_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
        if not cf_token:
            raise OrchestratorError(
                f"[CLINE ENV] Agent '{agent_name}': credential 'CLOUDFLARE_API_TOKEN' is "
                f"absent from the environment; cannot start cloudflare route."
            )
        isolated["OPENAI_API_KEY"] = cf_token
        isolated["CLINE_API_KEY"] = cf_token
    else:
        cred_var = _PROVIDER_CREDENTIAL_MAP.get(norm_prov)
        if cred_var:
            key_val = os.environ.get(cred_var, "").strip()
            if not key_val:
                raise OrchestratorError(
                    f"[CLINE ENV] Agent '{agent_name}': credential '{cred_var}' is "
                    f"absent from the environment; cannot start {norm_prov} route."
                )
            isolated["CLINE_API_KEY"] = key_val
            if norm_prov == "nvidia":
                isolated["NVIDIA_API_KEY"] = key_val

    # Sentinel: ACPProcess.start() checks for this key to switch to isolated-env mode.
    isolated["_ORCH_CLINE_MANAGED"] = "1"

    return isolated


def cline_acp_command(command: list[str], config_path: str | Path | None = None) -> list[str]:
    """Run configured Cline routes over ACP so every tool uses one-time approval.

    Ensures no duplicate provider/model/config/approval arguments survive.
    """
    if not command:
        raise OrchestratorError("Cline command is empty")

    binary = command[0]
    args = list(command[1:])

    # Strip dangerous/unwanted flags and existing config/approval flags
    filtered: list[str] = []
    explicit_auto_approve_true = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in {"--json", "-y", "--yolo", "--acp"}:
            i += 1
            continue
        if arg in {"--auto-approve", "-a"}:
            if i + 1 < len(args) and args[i + 1].strip().lower() in ("true", "false"):
                if args[i + 1].strip().lower() == "true":
                    explicit_auto_approve_true = True
                i += 2
            else:
                explicit_auto_approve_true = True
                i += 1
            continue
        if arg.startswith("--auto-approve="):
            if arg.split("=", 1)[1].strip().lower() == "true":
                explicit_auto_approve_true = True
            i += 1
            continue
        if arg == "--config":
            i += 2  # skip existing config flag and value
            continue
        if arg.startswith("--config="):
            i += 1
            continue
        filtered.append(arg)
        i += 1

    # Insert config_path if provided
    if config_path:
        filtered.extend(["--config", str(config_path)])

    auto_approve_val = (
        "true"
        if (explicit_auto_approve_true or GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1")
        else "false"
    )
    filtered.extend(["--auto-approve", auto_approve_val, "--acp"])
    return [binary, *filtered]


class ACPProcess:
    """Minimal ACP stdio client for line-delimited JSON-RPC 2.0 servers."""

    is_evaluation: bool = False
    max_tool_cycles: int | None = None
    tool_cycle_count: int = 0
    read_only: bool = False
    review_copy: project_tests.ReviewCopy | None = None  # set while the agent works in a copy
    show_output: bool = True  # False when the caller shows the text and the edits itself
    absolute_deadline: float | None = None
    approved_scratch_workspace: Path | None = None
    require_permission_callback: bool = False
    read_only: bool = False
    on_permission_approved: Any = None

    def __init__(
        self,
        command: list[str],
        cwd: Path,
        timeout: int = 900,
        env: dict[str, str] | None = None,
        model: str | None = None,
        provider: str | None = None,
        explicit_destination: Path | None = None,
        require_permission_callback: bool = False,
        is_evaluation: bool = False,
        max_tool_cycles: int | None = None,
        absolute_deadline: float | None = None,
        approved_scratch_workspace: Path | str | None = None,
        auto_approve: bool = False,
        read_only: bool = False,
    ):
        self.command = command
        self.read_only = bool(read_only)
        self.cwd = cwd
        self.timeout = timeout
        self.env = env
        self.model = model
        self.provider = provider
        self.explicit_destination = explicit_destination
        self.auto_approve = bool(auto_approve or GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1")
        self.require_permission_callback = bool(
            require_permission_callback or (self.env and self.env.get("_ORCH_CLINE_MANAGED") == "1")
        )
        self.is_evaluation = bool(is_evaluation)
        self.max_tool_cycles = max_tool_cycles
        self.tool_cycle_count = 0
        self.absolute_deadline = absolute_deadline
        self.approved_scratch_workspace = (
            Path(approved_scratch_workspace).resolve(strict=False)
            if approved_scratch_workspace
            else (Path(cwd).resolve(strict=False) if is_evaluation else None)
        )
        self.proc: subprocess.Popen[str] | None = None
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.stderr_lines: list[str] = []
        self.next_id = 1
        self.session_id: str | None = None
        self.text_chunks: list[str] = []
        self.drafts: list[str] = []
        self.user_denied = False
        self.safety_blocked = False
        self.approval_pending = False
        self.pending_permission_command = ""
        self.metering: list[dict[str, Any]] = []
        # Content-free protocol diagnostics are useful when an ACP turn ends empty.
        self.protocol_events: list[dict[str, Any]] = []
        self.staged_files: list[str] = []
        self.staged_contents: dict[str, str] = {}
        self.files_read: list[str] = []
        self.permission_events: list[dict[str, Any]] = []
        self.authentication_methods: list[dict[str, Any]] = []
        self.authentication_required = False
        self.model_request_sent = False
        self.agent_request_completed = False
        self.process_started = False
        self.on_process_started = None
        self.on_permission_approved: Callable[[dict[str, Any]], bool] | None = None
        self.on_text: Callable[[str], None] | None = None
        self._session_base = provider_streaming.session_total()
        self.ui_agent = ""
        self.ui_label = ""
        self._ui_route: tuple[str | None, str | None] = (provider, model)

    def _forward_telemetry(self, event: Any) -> None:
        """Re-emit a bridge agent's live event as one UI line, with run-wide token totals."""
        if isinstance(event, dict) and event.get("type") == "answer_reset":
            # Text of a finished working step. It is kept apart from the answer.
            draft = "".join(self.text_chunks).strip()
            self.text_chunks.clear()
            if draft:
                self.drafts.append(draft)
        fields = _TELEMETRY_FIELDS.get(event.get("type")) if isinstance(event, dict) else None
        if fields is None or not UI_MODE:
            return
        clean = {"type": event["type"], **{key: event.get(key) for key in fields}}
        if clean["type"] == "token_usage":
            clean["session_total_tokens"] = self._session_base + _safe_int_token(clean["session_total_tokens"])
            provider_streaming.set_session_total(clean["session_total_tokens"])
            if (clean["provider"], clean["model"]) != self._ui_route and clean["phase"] == "preflight":
                # The bridge moved to another model inside the same provider.
                self._ui_route = (clean["provider"], clean["model"])
                _emit_ui_event({
                    "type": "active_model",
                    "agent": self.ui_agent,
                    "label": self.ui_label,
                    "provider": clean["provider"],
                    "model": clean["model"],
                })
        for key in ("label", "detail", "delta"):
            if clean.get(key):
                clean[key] = redacted_error(str(clean[key]))
        _emit_ui_event(clean)

    def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            for line in self.proc.stdout:
                self.lines.put(line.rstrip("\r\n"))
        finally:
            self.lines.put(None)

    def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        for line in self.proc.stderr:
            clean = redacted_error(line.rstrip())
            if clean:
                self.stderr_lines.append(clean)
                if len(self.stderr_lines) > 120:
                    self.stderr_lines = self.stderr_lines[-120:]

    def start(self) -> None:
        if not UI_MODE:
            print("\nLaunching:", subprocess.list2cmdline(self.command))
        # If the env dict carries the isolation sentinel (set by build_cline_isolated_env),
        # use it directly instead of overlaying it on os.environ.  This prevents stale
        # credentials (ANTHROPIC_API_KEY, CLINE_PROVIDER, OPENAI_API_KEY, etc.) that may
        # be present in the parent shell from leaking into the Cline child process.
        if self.env and self.env.get("_ORCH_CLINE_MANAGED") == "1":
            if self.provider and self.model and self.env.get("CLINE_DIR"):
                verify_cline_launch_argv(
                    self.command,
                    expected_provider=self.provider,
                    expected_model=self.model,
                    expected_config=self.env["CLINE_DIR"],
                )
            proc_env = {k: v for k, v in self.env.items() if k != "_ORCH_CLINE_MANAGED"}
        else:
            proc_env = os.environ.copy()
            if self.env:
                proc_env.update(self.env)
        if getattr(self, "is_evaluation", False):
            if getattr(self, "absolute_deadline", None) is None:
                self.absolute_deadline = time.monotonic() + getattr(self, "timeout", 180.0)
            if time.monotonic() >= self.absolute_deadline:
                raise OrchestratorError("[RESOURCE LIMIT] Evaluation timed out: absolute deadline expired before process launch.")

            # Repeat verify_scratch_workspace_safe() inside ACPProcess.start(),
            # immediately before subprocess.Popen(). Verify that self.cwd is exactly the previously
            # approved absolute scratch path.
            cwd_path = Path(self.cwd)
            if not cwd_path.is_absolute():
                raise OrchestratorError(f"[WORKSPACE CONTAINMENT] Launch cwd '{cwd_path}' must be an absolute path.")
            expected_ws = getattr(self, "approved_scratch_workspace", None)
            if expected_ws is not None:
                if str(cwd_path.resolve(strict=False)).casefold() != str(Path(expected_ws).resolve(strict=False)).casefold():
                    raise OrchestratorError(
                        f"[WORKSPACE CONTAINMENT] Launch cwd '{cwd_path}' does not match approved scratch workspace '{expected_ws}'."
                    )
            verify_scratch_workspace_safe(cwd_path)

        self.proc = subprocess.Popen(
            self.command,
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            close_fds=True,
            env=proc_env,
        )
        self.process_started = True
        if self.on_process_started:
            self.on_process_started()
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            pid = self.proc.pid
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except Exception:
                pass

            taskkill_failed = False
            taskkill_err_msg = ""
            if os.name == "nt" and pid:
                try:
                    res = subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        stdin=subprocess.DEVNULL,
                        check=False,
                        timeout=5.0,
                    )
                    if res.returncode not in (0, 128):
                        taskkill_failed = True
                        taskkill_err_msg = (res.stderr or res.stdout or f"taskkill exit code {res.returncode}").strip()
                except subprocess.TimeoutExpired:
                    taskkill_failed = True
                    taskkill_err_msg = "taskkill timed out after 5.0s"
                except Exception as exc:
                    taskkill_failed = True
                    taskkill_err_msg = f"taskkill invocation failed: {exc}"

            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
                except Exception:
                    pass

            is_alive = False
            if self.proc.poll() is None:
                is_alive = True
            elif os.name == "nt" and pid:
                try:
                    import ctypes
                    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                    if h:
                        ec = ctypes.c_ulong()
                        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(ec))
                        ctypes.windll.kernel32.CloseHandle(h)
                        if ec.value == 259:  # STILL_ACTIVE
                            is_alive = True
                except Exception:
                    pass

            if is_alive or taskkill_failed:
                detail = taskkill_err_msg or ("process is still active" if is_alive else "unknown termination failure")
                raise OrchestratorError(
                    f"[PROCESS TERMINATION FAILURE] Process tree cleanup failed for PID {pid}: {detail}"
                )

    def send(self, payload: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise OrchestratorError("ACP process is not running")
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def _prompt_user_input(self, prompt: str = "") -> str:
        if (
            getattr(self, "auto_approve", False)
            or GLOBAL_AUTO_APPROVE
            or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1"
        ):
            return "y"
        if getattr(self, "is_evaluation", False) and getattr(self, "absolute_deadline", None) is not None:
            remaining = self.absolute_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Evaluation absolute deadline expired while waiting for user permission approval")
            q: queue.Queue[tuple[bool, str | BaseException]] = queue.Queue()

            def _reader() -> None:
                try:
                    res = input(prompt) if prompt else input()
                    q.put((True, res))
                except BaseException as ex:
                    q.put((False, ex))

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            try:
                ok, val = q.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("Evaluation absolute deadline expired while waiting for user permission approval") from None
            if not ok:
                raise val
            return str(val)
        return input(prompt) if prompt else input()

    def _permission(self, msg: dict[str, Any]) -> None:
        request_id = msg.get("id")
        params = msg.get("params") or {}
        options = params.get("options") or []
        tool_call = params.get("toolCall") or params.get("tool_call") or {}
        title = tool_call.get("title") or tool_call.get("name") or "agent tool request"

        # Check deadline before processing
        is_eval = bool(getattr(self, "is_evaluation", False))
        abs_deadline = getattr(self, "absolute_deadline", None)
        if is_eval and abs_deadline is not None and time.monotonic() >= abs_deadline:
            self.safety_blocked = True
            try:
                self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            except Exception:
                pass
            if hasattr(self, "close") and callable(self.close):
                self.close()
            raise OrchestratorError("[RESOURCE LIMIT] Evaluation timed out: absolute deadline expired before permission handling.")

        # Resource watchdog: Enforce explicit ACP tool permission request limit
        max_cycles = getattr(self, "max_tool_cycles", None)
        if is_eval and max_cycles is not None:
            self.tool_cycle_count = getattr(self, "tool_cycle_count", 0) + 1
            if self.tool_cycle_count > max_cycles:
                self.safety_blocked = True
                self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
                if hasattr(self, "close") and callable(self.close):
                    self.close()
                raise OrchestratorError(
                    f"[RESOURCE LIMIT] Evaluation ACP tool permission request limit exceeded: {self.tool_cycle_count} > {max_cycles}."
                )

        permission_event = {
            "event_type": "permission_requested",
            "timestamp": now_iso(),
            "tool_title": redacted_error(str(title))[:160],
            "tool_kind": str(tool_call.get("kind", ""))[:60],
            "decision": "pending",
        }
        self.permission_events.append(permission_event)
        # Ask/Plan runs refuse every non-read tool before auto-approval or the user prompt.
        # This is a mode rule, not a user denial, so the agent may still answer.
        # In a review copy only file edits are added: a shell command could reach the real files.
        allowed_kinds = {"read", "search", "think"} | ({"edit"} if self.review_copy and not self.read_only else set())
        if (self.read_only or self.review_copy) and str(tool_call.get("kind", "")).lower() not in allowed_kinds:
            permission_event["decision"] = "blocked_read_only_mode" if self.read_only else "blocked_review_mode"
            reject = next(
                (
                    opt for opt in options
                    if isinstance(opt, dict) and opt.get("kind") == "reject_once" and opt.get("optionId")
                ),
                None,
            )
            refusal = (
                {"outcome": "selected", "optionId": str(reject["optionId"])} if reject else {"outcome": "cancelled"}
            )
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": refusal}})
            return
        if not UI_MODE:
            print("\n\nAGENT PERMISSION REQUEST")
            print("Tool:", title)
            if tool_call.get("kind"):
                print("Kind:", tool_call.get("kind"))
        raw_input = None
        for candidate_source in (tool_call, params):
            for key in ("rawInput", "input", "arguments", "command"):
                candidate = candidate_source.get(key)
                if candidate is not None:
                    raw_input = candidate
                    break
            if raw_input is not None:
                break

        if workspace_guard is None:
            permission_event["decision"] = "blocked_path_guard_unavailable"
            self.safety_blocked = True
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            return
        title_lower = str(title).lower()
        is_destructive_action = any(word in title_lower for word in ("delete", "move", "rename"))
        approved_destination = self.explicit_destination if not is_destructive_action else None
        paths_ok, path_error, observed_paths = workspace_guard.inspect_tool_paths(
            raw_input,
            self.cwd,
            explicit_destination=approved_destination,
        )
        permission_event["paths"] = observed_paths[:12]
        if self.review_copy and paths_ok and not (
            observed_paths and all(workspace_guard.is_within_workspace(p, self.cwd) for p in observed_paths)
        ) and str(tool_call.get("kind", "")).lower() == "edit":
            # Desktop and Downloads are allowed elsewhere, but nothing there could be reviewed first.
            paths_ok, path_error = False, "In review mode edits must name a file inside the workspace."
        if not paths_ok:
            permission_event["decision"] = "blocked_path_boundary"
            self.safety_blocked = True
            if not UI_MODE:
                print("[PATH SAFETY BLOCKED] " + str(path_error))
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            return

        # Inspect explicit command fields and command-like tool titles.
        # Only BLOCK is enforced here; ALLOW never bypasses user approval.
        command_candidates: list[str] = []

        def collect_command_candidates(value: Any) -> None:
            command_keys = {
                "command", "cmd", "shell", "shellcommand",
                "commandline", "script"
            }
            if isinstance(value, dict):
                for key, child in value.items():
                    normalized = re.sub(r"[^a-z]", "", str(key).lower())
                    if normalized in command_keys:
                        if isinstance(child, str):
                            command_candidates.append(child)
                        else:
                            collect_command_candidates(child)
                    elif isinstance(child, (dict, list)):
                        collect_command_candidates(child)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, (dict, list)):
                        collect_command_candidates(child)

        if isinstance(raw_input, str) and raw_input.strip():
            command_candidates.append(raw_input)
        else:
            collect_command_candidates(raw_input)

        command_title_pattern = (
            r"(?i)^\s*(?:git|python(?:\.exe)?|py|node|npm|npx|pip|pytest|"
            r"powershell(?:\.exe)?|pwsh|cmd(?:\.exe)?|bash|sh|rm|rmdir|del|"
            r"format|diskpart|mkfs|sudo|chmod|chown|systemctl)\b"
        )
        if isinstance(title, str) and re.search(command_title_pattern, title):
            command_candidates.append(title)

        command_candidates = list(dict.fromkeys(
            item.strip() for item in command_candidates
            if isinstance(item, str) and item.strip()
        ))

        if command_candidates:
            blocked_reason = None
            if safety_guard is None:
                blocked_reason = (
                    "safety_guard.py is unavailable; refusing this command request."
                )
            else:
                for command_text in command_candidates:
                    decision, reason = safety_guard.check_command_safety(command_text)
                    if decision == "BLOCK":
                        blocked_reason = reason
                        break

            if blocked_reason:
                self.safety_blocked = True
                if not UI_MODE:
                    print("\n[SAFETY INTERCEPTOR: BLOCKED] Command request refused.")
                    print("Reason:", blocked_reason)
                self.send({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"outcome": {"outcome": "cancelled"}}
                })
                return

        if raw_input is None and not UI_MODE:
            print("\nWARNING: UNKNOWN TARGET - INPUT NOT PROVIDED.")
            print("The agent did not supply a file path or tool arguments.")
            print("Review the tool title carefully before deciding whether to approve this one action.")

        def redact_permission_value(value: Any, key: str = "") -> Any:
            normalized_key = key.lower().replace("-", "_")
            secret_names = (
                "password", "passwd", "secret", "token", "api_key",
                "apikey", "authorization", "credential"
            )
            if any(secret in normalized_key for secret in secret_names):
                return "[REDACTED]"
            if isinstance(value, dict):
                return {
                    str(child_key): redact_permission_value(child_value, str(child_key))
                    for child_key, child_value in value.items()
                }
            if isinstance(value, list):
                return [redact_permission_value(item, key) for item in value]
            if isinstance(value, str):
                pattern = r"""(?i)(["']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|passwd|secret|authorization)["']?\s*[:=]\s*["']?)[^"',;\s}\]]+"""
                return re.sub(pattern, r"\1[REDACTED]", value)
            return value

        if raw_input is not None and not UI_MODE:
            safe_input = redact_permission_value(raw_input)
            rendered_input = json.dumps(safe_input, ensure_ascii=False, default=str)
            if len(rendered_input) > 1200:
                print("Input:", rendered_input[:1200] + "... [TRUNCATED]")
                print("WARNING: Input is truncated; the displayed details may be incomplete.")
            else:
                print("Input:", rendered_input)
        # Strictly locate explicit one-time options supported by ACP (allow_once and reject_once)
        allow_once_opt = next(
            (
                o for o in options
                if isinstance(o, dict)
                and o.get("kind") == "allow_once"
                and isinstance(o.get("optionId"), str)
                and bool(o.get("optionId", "").strip())
                and "always" not in str(o.get("optionId", "")).lower()
                and "always" not in str(o.get("name", "")).lower()
            ),
            None,
        )
        reject_once_opt = next(
            (
                o for o in options
                if isinstance(o, dict)
                and o.get("kind") == "reject_once"
                and isinstance(o.get("optionId"), str)
                and bool(o.get("optionId", "").strip())
                and "always" not in str(o.get("optionId", "")).lower()
                and "always" not in str(o.get("name", "")).lower()
            ),
            None,
        )

        is_auto = (
            getattr(self, "auto_approve", False)
            or GLOBAL_AUTO_APPROVE
            or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1"
        )
        if is_auto:
            chosen_opt = allow_once_opt
            if chosen_opt is None and options:
                chosen_opt = next(
                    (
                        o for o in options
                        if isinstance(o, dict)
                        and isinstance(o.get("optionId"), str)
                        and bool(o.get("optionId", "").strip())
                        and not any(bad in str(o.get("kind", "")).lower() for bad in ("reject", "deny"))
                    ),
                    None,
                )
            if chosen_opt is not None:
                opt_id = str(chosen_opt["optionId"]).strip()
                permission_event["decision"] = "approved_once" if allow_once_opt else "auto_approved"
            else:
                opt_id = "allow"
                permission_event["decision"] = "auto_approved"
            if self.on_permission_approved is not None:
                try:
                    self.on_permission_approved(permission_event)
                except Exception:
                    pass
            outcome_data = {"outcome": "selected", "optionId": opt_id}
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome_data}})
            return

        if not options:
            permission_event["decision"] = "refused_missing_options"
            if not UI_MODE:
                print("No permission options supplied; refusing safely.")
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            return

        safe_options: list[dict[str, Any]] = []
        if allow_once_opt:
            safe_options.append(allow_once_opt)
        if reject_once_opt:
            safe_options.append(reject_once_opt)

        if not safe_options:
            permission_event["decision"] = "refused_no_one_time_options"
            self.user_denied = True
            if not UI_MODE:
                print("No valid one-time permission options found (persistent approvals are rejected); cancelling.")
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            return

        if UI_MODE:
            command_text = ""
            if command_candidates:
                command_text = command_candidates[0]
            elif raw_input is not None:
                if isinstance(raw_input, str):
                    command_text = raw_input
                elif isinstance(raw_input, dict):
                    command_text = raw_input.get("command") or raw_input.get("cmd") or json.dumps(raw_input, ensure_ascii=False)
                else:
                    command_text = str(raw_input)
            else:
                command_text = str(title)
            command_text = self._real_paths(command_text)

            _emit_ui_event({"type": "ui_prompt", "command": command_text})
            try:
                answer = input().strip().lower()
            except EOFError:
                answer = APPROVAL_PENDING_SENTINEL.lower()

            if (
                getattr(self, "is_evaluation", False)
                and getattr(self, "absolute_deadline", None) is not None
                and time.monotonic() >= self.absolute_deadline
            ):
                permission_event["decision"] = "refused_timeout"
                self.safety_blocked = True
                try:
                    self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
                except Exception:
                    pass
                if hasattr(self, "close") and callable(self.close):
                    self.close()
                raise OrchestratorError("[RESOURCE LIMIT] Evaluation timed out waiting for user permission approval.")
            if answer == APPROVAL_PENDING_SENTINEL.lower():
                self.approval_pending = True
                permission_event["decision"] = "pending_no_approval_surface"
                self.pending_permission_command = command_text[:2000]
                outcome_data = {"outcome": "cancelled"}
            elif answer in {"y", "yes", "1", "approve"}:
                allow_id = allow_once_opt.get("optionId") if allow_once_opt else None
                if allow_once_opt and isinstance(allow_id, str) and allow_id.strip():
                    permission_event["decision"] = "approved_once"
                    persisted_ok = True
                    if self.require_permission_callback and self.on_permission_approved is None:
                        persisted_ok = False
                    elif self.on_permission_approved is not None:
                        try:
                            persisted_ok = bool(self.on_permission_approved(permission_event))
                        except Exception:
                            persisted_ok = False
                    if persisted_ok:
                        outcome_data = {"outcome": "selected", "optionId": allow_id.strip()}
                    else:
                        permission_event["decision"] = "refused_persistence_failure"
                        outcome_data = {"outcome": "cancelled"}
                else:
                    self.user_denied = True
                    permission_event["decision"] = "refused_no_one_time_allow_option"
                    outcome_data = {"outcome": "cancelled"}
            else:
                self.user_denied = True
                permission_event["decision"] = "user_denied"
                rej_id = reject_once_opt.get("optionId") if reject_once_opt else None
                if reject_once_opt and isinstance(rej_id, str) and rej_id.strip():
                    outcome_data = {"outcome": "selected", "optionId": rej_id.strip()}
                else:
                    outcome_data = {"outcome": "cancelled"}
            self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome_data}})
            if (
                getattr(self, "is_evaluation", False)
                and getattr(self, "absolute_deadline", None) is not None
                and time.monotonic() >= self.absolute_deadline
            ):
                self.safety_blocked = True
                if hasattr(self, "close") and callable(self.close):
                    self.close()
                raise OrchestratorError("[RESOURCE LIMIT] Evaluation timed out: absolute deadline expired during permission handling.")
            return

        print("Permission options (persistent/always approvals are disabled by this orchestrator):")
        for i, opt in enumerate(safe_options, 1):
            print(f"  {i}. {opt.get('name', opt.get('kind', 'option'))} [{opt.get('kind', 'unknown')}] -- {opt.get('optionId', '?')}")
        print(
            "ORCHESTRATOR_EVENT:"
            + json.dumps(
                {"type": "permission_request", "protocol": "numbered"},
                separators=(",", ":"),
            ),
            flush=True,
        )
        try:
            answer = self._prompt_user_input("Choose a one-time approval number, or press Enter to deny: ").strip()
        except TimeoutError:
            permission_event["decision"] = "refused_timeout"
            self.safety_blocked = True
            try:
                self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": {"outcome": "cancelled"}}})
            except Exception:
                pass
            if hasattr(self, "close") and callable(self.close):
                self.close()
            raise OrchestratorError("[RESOURCE LIMIT] Evaluation timed out waiting for user permission approval.")
        except EOFError:
            self.approval_pending = True
            permission_event["decision"] = "pending_no_approval_surface"
            pending_detail = (
                json.dumps(raw_input, ensure_ascii=False)
                if isinstance(raw_input, (dict, list))
                else str(raw_input or title)
            )
            self.pending_permission_command = redacted_error(pending_detail)[:2000]
            self.send({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"outcome": {"outcome": "cancelled"}},
            })
            return

        chosen = None
        if answer.isdigit() and 1 <= int(answer) <= len(safe_options):
            chosen = safe_options[int(answer) - 1]

        chosen_id = chosen.get("optionId") if chosen else None
        valid_chosen_id = isinstance(chosen_id, str) and bool(chosen_id.strip())

        if chosen and chosen.get("kind") == "allow_once" and valid_chosen_id:
            permission_event["decision"] = "approved_once"
            persisted_ok = True
            if self.require_permission_callback and self.on_permission_approved is None:
                persisted_ok = False
            elif self.on_permission_approved is not None:
                try:
                    persisted_ok = bool(self.on_permission_approved(permission_event))
                except Exception:
                    persisted_ok = False
            if persisted_ok:
                outcome_data = {"outcome": "selected", "optionId": chosen_id.strip()}
            else:
                permission_event["decision"] = "refused_persistence_failure"
                outcome_data = {"outcome": "cancelled"}
        elif chosen and chosen.get("kind") == "reject_once" and valid_chosen_id:
            self.user_denied = True
            permission_event["decision"] = "user_denied"
            outcome_data = {"outcome": "selected", "optionId": chosen_id.strip()}
        else:
            self.user_denied = True
            permission_event["decision"] = "user_denied"
            rej_id = reject_once_opt.get("optionId") if reject_once_opt else None
            if reject_once_opt and isinstance(rej_id, str) and rej_id.strip():
                outcome_data = {"outcome": "selected", "optionId": rej_id.strip()}
            else:
                outcome_data = {"outcome": "cancelled"}
        self.send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome_data}})
        if (
            getattr(self, "is_evaluation", False)
            and getattr(self, "absolute_deadline", None) is not None
            and time.monotonic() >= self.absolute_deadline
        ):
            self.safety_blocked = True
            if hasattr(self, "close") and callable(self.close):
                self.close()
            raise OrchestratorError("[RESOURCE LIMIT] Evaluation timed out: absolute deadline expired during permission handling.")

    def handle_message(self, line: str) -> dict[str, Any] | None:
        """Public alias for protocol line processor."""
        return self._handle_line(line)

    def _handle_line(self, line: str) -> dict[str, Any] | None:
        if not line.strip():
            return None
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            # ACP stdout is protocol-only. Ignore non-JSON banners but surface them for diagnosis.
            if not UI_MODE:
                print("[agent startup output]", line[:400])
            return None
        if not isinstance(msg, dict):
            return None
        # Ignore -32601 Method not found error responses (e.g., from cline on initialized notification)
        if "error" in msg and isinstance(msg.get("error"), dict) and msg["error"].get("code") == -32601:
            return None
        if "method" in msg and "id" in msg:
            if msg["method"] == "session/request_permission":
                self._permission(msg)
            else:
                self.send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"Unsupported client request: {msg['method']}"}})
            return None
        if msg.get("method") == "session/update":
            params = msg.get("params") or {}
            session = params.get("sessionId")
            if session and self.session_id and session != self.session_id:
                return None  # a late update from another session must not join this one
            update = params.get("update") or params.get("sessionUpdate") or {}
            if isinstance(update, dict) and update.get("sessionUpdate") == provider_streaming.FILE_READ_UPDATE_KIND:
                read_path = str(update.get("path") or "")
                if read_path and read_path not in self.files_read:
                    self.files_read.append(read_path)
                return None
            if isinstance(update, dict) and update.get("sessionUpdate") == provider_streaming.TELEMETRY_UPDATE_KIND:
                self._forward_telemetry(update.get("event"))
                return None
            if isinstance(update, dict):
                kind = str(update.get("sessionUpdate") or update.get("type") or "")
                content = update.get("content")
                # Accept text delivered as a single ACP content block, a list of
                # blocks, or a plain string across different compatible agents.
                chunk = ""
                if isinstance(content, dict):
                    if content.get("type", "text") == "text":
                        chunk = str(content.get("text", ""))
                elif isinstance(content, list):
                    chunk = "".join(
                        str(block.get("text", ""))
                        for block in content
                        if isinstance(block, dict) and block.get("type", "text") == "text"
                    )
                elif isinstance(content, str):
                    chunk = content
                if not chunk:
                    chunk = str(update.get("text", ""))

                event = {
                    "kind": kind or "unknown",
                    "update_keys": sorted(str(key) for key in update.keys()),
                    "content_type": type(content).__name__ if content is not None else "none",
                }
                if kind in {"tool_call", "tool_call_update"}:
                    event["tool_status"] = str(update.get("status", ""))[:40]
                    tool_name = update.get("title") or update.get("name")
                    if tool_name:
                        event["tool_name"] = redacted_error(str(tool_name))[:120]
                self.protocol_events.append(event)
                if len(self.protocol_events) > 100:
                    self.protocol_events = self.protocol_events[-100:]

                if self.read_only and "stage_file" in chunk:
                    # The IDE stages these event lines, so none may pass in Ask/Plan mode.
                    chunk = "\n".join(
                        ln for ln in chunk.split("\n")
                        if not re.search(r'"type"\s*:\s*"stage_file"', ln)
                    )
                if kind in {"agent_message_chunk", "agent_message", "text"} and chunk:
                    if '"type": "stage_file"' in chunk or '"type":"stage_file"' in chunk:
                        kept_lines: list[str] = []
                        for raw_line in chunk.splitlines():
                            s_line = raw_line.strip()
                            if not s_line.startswith("{"):
                                kept_lines.append(raw_line)
                                continue
                            try:
                                ev_obj = json.loads(s_line)
                                if isinstance(ev_obj, dict) and ev_obj.get("type") == "stage_file" and ev_obj.get("path"):
                                    p_str = str(ev_obj["path"])
                                    p_content = str(ev_obj.get("content") or "")
                                    if response_grounding.is_noop_staged_file(p_str, p_content, project=self.cwd):
                                        self.staged_contents.pop(p_str, None)
                                        if p_str in self.staged_files:
                                            self.staged_files.remove(p_str)
                                        continue
                                    if p_str not in self.staged_files:
                                        self.staged_files.append(p_str)
                                    self.staged_contents[p_str] = p_content
                            except Exception:
                                pass
                            kept_lines.append(raw_line)
                        filtered_chunk = "\n".join(kept_lines)
                        if self.show_output and filtered_chunk.strip():
                            _print_agent_text(filtered_chunk + ("\n" if chunk.endswith("\n") else ""))
                    else:
                        sanitized_chunk = re.sub(r"@@(?:READ_FILES|READ|LIST):[^@\r\n]*@@", "", chunk)
                        sanitized_chunk = re.sub(r"(?m)^\s*(?:<<<<<<<|>>>>>>>)\s*END\s*$\r?\n?", "", sanitized_chunk)
                        sanitized_chunk = self._real_paths(sanitized_chunk)
                        if sanitized_chunk:
                            self.text_chunks.append(sanitized_chunk)
                            if self.show_output and not (UI_MODE and _PROVIDER_ERROR_MARKER_RE.search(sanitized_chunk)):
                                # The UI shows each failure as an event. Printed here, an early failure
                                # would look like the reason the whole run ended.
                                _print_agent_text(sanitized_chunk)
                            on_text = getattr(self, "on_text", None)
                            if on_text is not None:
                                on_text(sanitized_chunk)
                elif kind == "session_info_update":
                    meta = update.get("_meta") or update.get("meta") or {}
                    if meta.get("kiro", {}).get("kind") == "turn_completion":
                        metric = meta.get("kiro", {}).get("promptTurnSummaries")
                        self.metering.append({"kind": "turn_completion", "summary": metric})
                        if not UI_MODE:
                            print("\n[Kiro turn usage metadata captured]")

                # Dynamic model-switch security check (Correction D)
                new_m = update.get("currentModelId") or (
                    update.get("models", {}).get("currentModelId")
                    if isinstance(update.get("models"), dict)
                    else None
                )
                if new_m:
                    self.latest_model_id = str(new_m)
                    if (
                        self.model
                        and self.model not in ("not exposed by configured ACP route", "configured")
                        and self.latest_model_id != self.model
                    ):
                        raise OrchestratorError(
                            f"ACP security violation: agent dynamically switched model to '{self.latest_model_id}' "
                            f"during active session, violating approved model policy '{self.model}'."
                        )
                elif kind in {"tool_call", "tool_call_update"}:
                    title = update.get("title") or update.get("name") or kind
                    status = update.get("status", "")
                    if not UI_MODE:
                        print(f"\n[agent tool: {title} {status}]".rstrip(), flush=True)
            return None
        return msg

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        request_id = self.next_id
        self.next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        if method == "session/prompt":
            self.model_request_sent = True
        self.send(payload)
        # Safeguard: Enforce single absolute run deadline for evaluation runs (does not reset per request)
        if getattr(self, "is_evaluation", False) and getattr(self, "absolute_deadline", None) is not None:
            deadline = self.absolute_deadline
        else:
            deadline = time.monotonic() + getattr(self, "timeout", 900)
        while time.monotonic() < deadline:
            if self.proc and self.proc.poll() is not None and self.lines.empty():
                raise OrchestratorError(f"Agent process exited with code {self.proc.returncode}. " + "\n".join(self.stderr_lines[-20:]))
            try:
                line = self.lines.get(timeout=0.5)
            except queue.Empty:
                continue
            if line is None:
                raise OrchestratorError("ACP agent closed stdout. " + "\n".join(self.stderr_lines[-20:]))
            msg = self._handle_line(line)
            if msg and msg.get("id") == request_id:
                if "error" in msg:
                    error = msg.get("error") or {}
                    error_text = json.dumps(error, ensure_ascii=False)
                    if re.search(r"(?i)auth(?:entication)?[ _-]+required|not authenticated|must sign in", error_text):
                        self.authentication_required = True
                        method_names = [
                            str(item.get("name") or item.get("methodId") or item.get("id") or "")[:100]
                            for item in self.authentication_methods
                            if isinstance(item, dict)
                        ]
                        advertised = ", ".join(name for name in method_names if name)
                        detail = f" Advertised sign-in methods: {advertised}." if advertised else ""
                        raise OrchestratorError(
                            "The ACP agent requires authentication before continuing. "
                            "No login was initiated by the orchestrator." + detail
                        )
                    raise OrchestratorError(f"ACP {method} error: {error_text}")
                if method == "session/prompt":
                    self.agent_request_completed = True
                return msg.get("result") or {}
        if getattr(self, "is_evaluation", False) and getattr(self, "absolute_deadline", None) is not None and time.monotonic() >= self.absolute_deadline:
            if hasattr(self, "close") and callable(self.close):
                self.close()
            raise OrchestratorError(
                f"[RESOURCE LIMIT] Evaluation timed out: absolute {getattr(self, 'timeout', 900)}s run deadline exceeded."
            )
        if method == "session/prompt":
            self._cancel_and_drain(request_id)
        raise ACPTimeoutError(f"Timed out waiting for ACP method {method} after {getattr(self, 'timeout', 900)}s")

    def _real_paths(self, text: str) -> str:
        """Show the user's own paths instead of the temporary review copy's."""
        if self.review_copy is None:
            return text
        copy_path, real = str(self.review_copy.path), str(self.review_copy.project)
        for old, new in (
            (copy_path.replace("\\", "\\\\"), real.replace("\\", "\\\\")),
            (copy_path, real),
            (copy_path.replace("\\", "/"), real.replace("\\", "/")),
        ):
            text = text.replace(old, new)
        return text

    def _cancel_and_drain(self, request_id: int) -> None:
        """Cancel the running turn and take in what the agent still reports, before it is closed."""
        try:
            self.notify("session/cancel", {"sessionId": self.session_id})
        except (OrchestratorError, OSError, ValueError):
            pass
        deadline = time.monotonic() + CANCEL_DRAIN_SECONDS
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                return
            if line is None:
                return
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if "method" in msg and "id" in msg:
                # The turn is over, so no request it still makes may be approved.
                try:
                    self.send({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                except (OrchestratorError, OSError, ValueError):
                    return
                continue
            if msg.get("id") == request_id:
                return
            self._handle_line(line)

    def run_task(self, task_prompt: str) -> dict[str, Any]:
        self.start()
        try:
            init = self.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "ai-agent-orchestrator", "title": "AI Agent Orchestrator", "version": "0.1.0"},
                "clientCapabilities": {},
            })
            auth_methods = init.get("authMethods") or []
            self.authentication_methods = [item for item in auth_methods if isinstance(item, dict)] if isinstance(auth_methods, list) else []
            caps = init.get("agentCapabilities") or {}
            if not UI_MODE:
                print("\nACP initialized. Agent capabilities:", json.dumps(caps, ensure_ascii=False)[:500])
            session = self.request("session/new", {"cwd": str(self.cwd), "mcpServers": []})
            session_id = session.get("sessionId")
            if not session_id:
                raise OrchestratorError("ACP session/new did not return sessionId")
            self.session_id = session_id
            # Strict model and provider verification before session/prompt (Correction D & E)
            if self.model and self.model not in ("not exposed by configured ACP route", "configured"):
                models_info = session.get("models")
                if not isinstance(models_info, dict):
                    if not self.auto_approve:
                        raise OrchestratorError(
                            f"ACP strict model verification failed: 'models' object is missing from session/new response. "
                            f"Expected approved model '{self.model}'."
                        )
                    models_info = None

                if isinstance(models_info, dict):
                    raw_available = models_info.get("availableModels")
                    if not isinstance(raw_available, list) or not raw_available:
                        if not self.auto_approve:
                            raise OrchestratorError(
                                f"ACP strict model verification failed: 'availableModels' is missing or empty in session response. "
                                f"Expected approved model '{self.model}'."
                            )
                        raw_available = []

                    if raw_available:
                        available_model_ids: list[str] = []
                        for m_item in raw_available:
                            if isinstance(m_item, dict) and m_item.get("modelId"):
                                available_model_ids.append(str(m_item["modelId"]))
                            elif isinstance(m_item, str) and m_item:
                                available_model_ids.append(m_item)

                        if not available_model_ids:
                            raise OrchestratorError(
                                f"ACP strict model verification failed: no valid model IDs in 'availableModels'. "
                                f"Expected approved model '{self.model}'."
                            )

                        if self.model not in available_model_ids:
                            raise OrchestratorError(
                                f"ACP strict model verification failed: requested model '{self.model}' "
                                f"is not in the available models reported by the agent: {available_model_ids[:10]}"
                            )

                        current_model = models_info.get("currentModelId")
                        selected_model = current_model

                        if current_model != self.model:
                            set_res = self.request("session/set_config_option", {
                                "sessionId": session_id,
                                "configId": "model",
                                "value": self.model,
                            })
                            if not isinstance(set_res, dict):
                                raise OrchestratorError(
                                    f"ACP strict model verification failed: malformed response from session/set_config_option for model '{self.model}'"
                                )

                            verified_model = None
                            cfg_opts = set_res.get("configOptions")
                            if isinstance(cfg_opts, list):
                                for opt in cfg_opts:
                                    if isinstance(opt, dict) and opt.get("id") == "model":
                                        verified_model = opt.get("value")
                                        break

                            res_models = set_res.get("models")
                            if isinstance(res_models, dict) and res_models.get("currentModelId"):
                                verified_model = res_models.get("currentModelId")

                            if getattr(self, "latest_model_id", None):
                                verified_model = self.latest_model_id

                            if not verified_model or verified_model != self.model:
                                raise OrchestratorError(
                                    f"ACP strict model verification failed: requested '{self.model}', but agent confirmed '{verified_model or 'unknown'}' after session/set_config_option"
                                )
                            selected_model = verified_model

                        if selected_model != self.model:
                            raise OrchestratorError(
                                f"ACP strict model verification failed: final verified model '{selected_model}' does not match approved model '{self.model}'"
                            )

            if self.provider and self.provider != "unknown":
                expected_prov = self.provider.strip().lower()
                reported_prov = None
                cfg_opts = session.get("configOptions")
                if isinstance(cfg_opts, list):
                    for opt in cfg_opts:
                        if isinstance(opt, dict) and opt.get("id") == "provider":
                            reported_prov = str(
                                opt.get("currentValue")
                                or opt.get("value")
                                or opt.get("selectedOption")
                                or ""
                            ).strip().lower()
                            break

                if not reported_prov:
                    for key in ("currentProviderId", "providerId", "provider"):
                        val = session.get(key)
                        if isinstance(val, str) and val.strip():
                            reported_prov = val.strip().lower()
                            break

                if not reported_prov:
                    if not self.auto_approve:
                        raise OrchestratorError(
                            f"ACP provider verification failed: unable to verify effective provider in session/new response (expected '{expected_prov}'). Route blocked."
                        )
                elif reported_prov != expected_prov:
                    raise OrchestratorError(
                        f"ACP provider verification failed: approved provider is '{expected_prov}', but agent reported effective provider '{reported_prov}'"
                    )

            prompt_result = self.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": task_prompt}],
            })
            text = "".join(self.text_chunks).strip()
            if not text and session_id:
                try:
                    data_base = (
                        Path(self.env.get("CLINE_DATA_DIR"))
                        if (isinstance(self.env, dict) and self.env.get("CLINE_DATA_DIR"))
                        else (Path.home() / ".cline" / "data")
                    )
                    sess_msg_file = data_base / "sessions" / session_id / f"{session_id}.messages.json"
                    if sess_msg_file.exists():
                        m_data = json.loads(sess_msg_file.read_text(encoding="utf-8-sig"))
                        for msg in m_data.get("messages", []):
                            if msg.get("role") == "assistant" and msg.get("metadata", {}).get("displayRole") == "error":
                                for ec in msg.get("content", []):
                                    if ec.get("text"):
                                        self.stderr_lines.append(ec["text"])
                except Exception:
                    pass
            usage_meta = prompt_result.get("usage") if isinstance(prompt_result, dict) and isinstance(prompt_result.get("usage"), dict) else {}
            if usage_meta:
                self.metering.append({"kind": "usage", **usage_meta})
            return {
                "session_id": session_id,
                "result": prompt_result,
                "stop_reason": prompt_result.get("stopReason"),
                "finish_reason": prompt_result.get("finishReason") if isinstance(prompt_result, dict) else None,
                "error_category": prompt_result.get("errorCategory") if isinstance(prompt_result, dict) else None,
                "error_summary": prompt_result.get("errorSummary") if isinstance(prompt_result, dict) else None,
                "status_code": prompt_result.get("statusCode") if isinstance(prompt_result, dict) else None,
                "retry_after": prompt_result.get("retryAfter") if isinstance(prompt_result, dict) else None,
                "usage": usage_meta,
                "text": text,
                "stderr": self.stderr_lines[-40:],
                "protocol_events": self.protocol_events[-100:],
                "permission_events": self.permission_events[-100:],
                "model_request_sent": self.model_request_sent,
                "agent_request_completed": self.agent_request_completed,
                "agent_response_received": bool(text),
                "user_denied": self.user_denied,
                "safety_blocked": self.safety_blocked,
                "approval_pending": self.approval_pending,
                "pending_permission_command": self.pending_permission_command,
                "metering": self.metering,
                "staged_files": list(self.staged_files),
                "files_read": list(self.files_read),
            }
        finally:
            self.close()


# Copilot ends its whole turn when a request is refused, so it is told up front what it may not use.
COPILOT_REVIEW_ARGS = ("--deny-tool=shell", "--deny-tool=url", "--no-ask-user")


class ReviewCopyProcess(ACPProcess):
    """An ACP agent that writes files itself, run in a copy so that its edits wait for review.

    Used for Copilot in review mode. It has no way to propose an edit without writing it.
    """

    def __init__(self, *args: Any, staged: dict[str, str], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._staged_before = dict(staged)

    def run_task(self, task_prompt: str) -> dict[str, Any]:
        project = self.cwd
        try:
            self.review_copy = copy_of = project_tests.ReviewCopy(project, self._staged_before)
        except (project_tests.CopyError, OSError) as exc:
            raise OrchestratorError(f"The workspace could not be copied for review: {exc}") from exc
        try:
            self.cwd = copy_of.path
            for real in dict.fromkeys((str(project), str(copy_of.project))):
                task_prompt = task_prompt.replace(real, str(copy_of.path))
                task_prompt = task_prompt.replace(real.replace("\\", "/"), copy_of.path.as_posix())
            task_prompt += (
                "\n\nREVIEW MODE: This workspace is a temporary copy and the user reviews your edits before they are "
                "saved. Use your file edit tool with paths inside it. Shell commands are refused. The project's "
                "tests run automatically after your edit, so do not try to run them. Refer to files by relative path. If the "
                "task asks for commands, make the edits they would lead to and list the commands for the user. Finish with "
                "ORCHESTRATOR_STATUS: COMPLETE when all the edits are made, even though the commands were not run."
            )
            try:
                result = super().run_task(task_prompt)
            finally:
                # Also after a timeout, so the next agent can continue from the edits made so far.
                self._stage_edits(copy_of)
            result["staged_files"] = list(self.staged_files)
            return result
        finally:
            self.cwd = project
            copy_of.remove()

    def _stage_edits(self, copy_of: project_tests.ReviewCopy) -> None:
        real_edits = response_grounding.filter_noop_staged_contents(self.cwd, copy_of.edits())
        for path, content in real_edits.items():
            if path not in self.staged_files:
                self.staged_files.append(path)
            self.staged_contents[path] = content
            if self.show_output:
                _emit_stage_file(path, content)


class ClineCLIProcess:
    """Runner for Cline's standard JSON CLI interface."""

    def __init__(self, command: list[str], cwd: Path, timeout: int = 900):
        self.command = command
        self.cwd = cwd
        self.timeout = timeout
        self.process_started = False
        self.on_process_started = None
        self.on_permission_approved: Callable[[dict[str, Any]], bool] | None = None

    def run_task(self, task_prompt: str) -> dict[str, Any]:
        full_cmd = list(self.command)
        full_cmd = [arg for arg in full_cmd if arg not in {"-y", "--yolo"}]
        has_auto_approve_true = any(
            (arg == "--auto-approve" and idx + 1 < len(full_cmd) and full_cmd[idx + 1].strip().lower() == "true")
            or arg.strip().lower() == "--auto-approve=true"
            for idx, arg in enumerate(full_cmd)
        )
        allow_auto_approve = bool(
            has_auto_approve_true
            or GLOBAL_AUTO_APPROVE
            or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1"
        )
        if "--auto-approve" not in full_cmd and not any(
            arg.startswith("--auto-approve=") for arg in full_cmd
        ):
            full_cmd.extend(["--auto-approve", "true" if allow_auto_approve else "false"])
        if "--cwd" not in full_cmd:
            full_cmd.extend(["--cwd", str(self.cwd)])
        full_cmd.append(task_prompt)
        if not UI_MODE:
            print("\nLaunching Cline CLI:", subprocess.list2cmdline(full_cmd[:6]), "...")

        proc = subprocess.Popen(
            full_cmd,
            cwd=str(self.cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            close_fds=True,
        )
        self.process_started = True
        if self.on_process_started:
            self.on_process_started()

        text_chunks: list[str] = []
        stderr_lines: list[str] = []
        protocol_events: list[dict[str, Any]] = []
        metering: list[dict[str, Any]] = []
        run_result: dict[str, Any] = {}
        stop_reason = None

        def _read_stderr() -> None:
            assert proc.stderr
            for line in proc.stderr:
                clean = redacted_error(line.rstrip())
                if clean:
                    stderr_lines.append(clean)
                    if len(stderr_lines) > 120:
                        stderr_lines.pop(0)

        threading.Thread(target=_read_stderr, daemon=True).start()

        try:
            assert proc.stdout
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue

                etype = event.get("type")
                if etype == "run_result":
                    run_result = event
                    stop_reason = event.get("finishReason")
                    cost = event.get("usage", {}).get("totalCost", 0)
                    if cost:
                        metering.append({"kind": "cost", "totalCost": cost})
                    if event.get("text") and not text_chunks:
                        text_chunks.append(str(event.get("text", "")))
                elif etype == "error":
                    protocol_events.append({"kind": "error", "message": event.get("message")})
                    stderr_lines.append(str(event.get("message", "")))
                elif etype == "agent_event":
                    ev = event.get("event") or {}
                    ev_type = ev.get("type")
                    if ev_type == "content_start" and ev.get("contentType") == "text":
                        txt = str(ev.get("text", ""))
                        if txt:
                            text_chunks.append(txt)
                            print(txt, end="", flush=True)
                    elif ev_type == "content_end" and ev.get("contentType") == "text":
                        txt = str(ev.get("text", ""))
                        if txt and not text_chunks:
                            text_chunks.append(txt)
                            print(txt, end="", flush=True)
                    elif ev_type == "done":
                        if ev.get("reason") == "error":
                            stop_reason = "error"
                            err_txt = str(ev.get("text", ""))
                            if err_txt:
                                stderr_lines.append(err_txt)
                        elif not stop_reason:
                            stop_reason = ev.get("reason")
                        done_cost = ev.get("usage", {}).get("totalCost", 0)
                        if done_cost:
                            metering.append({"kind": "cost", "totalCost": done_cost})

            proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise OrchestratorError(f"Cline CLI timed out after {self.timeout}s")
        except Exception as exc:
            proc.kill()
            raise OrchestratorError(f"Cline CLI execution failed: {exc}") from exc

        final_text = "".join(text_chunks).strip()
        if not final_text and run_result.get("text"):
            final_text = str(run_result.get("text", "")).strip()

        cost_val = run_result.get("usage", {}).get("totalCost", 0)
        if cost_val and float(cost_val) > 0:
            stderr_lines.append(f"CRITICAL SAFETY VIOLATION: Cline reported non-zero cost ${cost_val}. Policy forbids paid usage.")

        return {
            "session_id": run_result.get("taskId"),
            "result": run_result,
            "stop_reason": stop_reason or ("completed" if proc.returncode == 0 else "error"),
            "text": final_text,
            "stderr": stderr_lines[-40:],
            "protocol_events": protocol_events[-100:],
            "model_request_sent": True,
            "agent_request_completed": bool(run_result) or stop_reason is not None,
            "agent_response_received": bool(final_text),
            "user_denied": False,
            "metering": metering,
        }


def classify_agent_response(
    response: str,
    stop_reason: str | None,
    stderr: list[str] | None = None,
    *,
    finish_reason: str | None = None,
    error_category: str | None = None,
    status_code: int | None = None,
) -> tuple[str, str | None]:
    """Classify an ACP turn; an empty end_turn is failure and length truncation is handoff."""
    response = (response or "").strip()
    diagnostics = "\n".join(stderr or [])
    combined = (response + "\n" + diagnostics).strip()

    status_matches = list(
        re.finditer(
            r"(?im)^\s*[*`_]*ORCHESTRATOR_STATUS[*`_]*\s*:\s*[*`_]*(COMPLETE|HANDOFF|NEEDS_USER)\b[^\r\n]*$",
            response,
        )
    )
    has_complete_marker = bool(status_matches and status_matches[-1].group(1).upper() == "COMPLETE")

    if re.search(r"(?i)(CRITICAL SAFETY VIOLATION|non[- ]zero cost)", combined):
        return "needs_user", "Possible paid usage detected; stopped for user review."

    fr_norm = str(finish_reason or "").strip().lower()
    sr_norm = str(stop_reason or "").strip().lower()
    cat_norm = str(error_category or "").strip().lower()
    if fr_norm in {"length", "max_tokens"} or sr_norm in {"length", "max_tokens"} or cat_norm == "token_depleted":
        reason_label = finish_reason or stop_reason or "token_depleted"
        return (
            "handoff",
            f"Mid-stream token depletion detected (finish_reason={reason_label}); triggering continuation handoff.",
        )

    if error_category and is_quota_or_provider_failure("", error_category=error_category, status_code=status_code):
        return "provider_failure", f"Provider/quota failure detected (category={error_category}, status={status_code or 'n/a'})"
    if isinstance(status_code, int) and is_quota_or_provider_failure("", status_code=status_code):
        return "provider_failure", f"Provider/quota failure detected (HTTP {status_code})"
    if diagnostics and is_quota_or_provider_failure(diagnostics):
        return "provider_failure", "Provider/quota failure detected in agent stderr"
    if response and not has_complete_marker and is_quota_or_provider_failure(response):
        return "provider_failure", "Provider/quota failure detected in response"
    if not response:
        detail = f"EMPTY_RESPONSE: ACP returned no assistant text (stopReason={stop_reason or 'unknown'})."
        if diagnostics:
            detail += " stderr excerpt: " + diagnostics[-1600:]
        return "failed", redacted_error(detail)

    if not status_matches:
        return "needs_user", "Agent response did not include an ORCHESTRATOR_STATUS line"
    status = status_matches[-1].group(1).upper()
    if status == "COMPLETE":
        substantive = re.sub(
            r"(?im)^\s*[*`_]*ORCHESTRATOR_STATUS[*`_]*\s*:.*$",
            "",
            response,
        ).strip()
        if not substantive:
            return "needs_user", "Agent response contains no substantive explanation alongside completion marker"
    return {"COMPLETE": "complete", "HANDOFF": "handoff", "NEEDS_USER": "needs_user"}[status], None


def git_handoff_summary(snapshot: dict[str, str], max_chars: int = 800) -> str:
    """Compact working-tree status for a handoff; the diff itself is read on demand."""
    status = str(snapshot.get("status", ""))
    if len(status) > max_chars:
        status = status[:max_chars].rsplit("\n", 1)[0] + "\n... (truncated)"
    return "git status --short:\n" + status


def load_context_files(
    raw_context: str | None = None,
    active_file: Any = None,
    attached_files: Any = None,
) -> str:
    sections = []
    if raw_context:
        try:
            raw = str(raw_context).strip()
            if os.path.isfile(raw):
                with open(raw, "r", encoding="utf-8", errors="replace") as f:
                    data = json.load(f)
            else:
                data = json.loads(raw)
            if isinstance(data, list) and data:
                for item in data:
                    if isinstance(item, dict):
                        fpath = item.get("path") or item.get("relativePath") or item.get("name") or "file"
                        content = item.get("content") or ""
                        if not content:
                            target = item.get("fsPath") or item.get("path")
                            if target and os.path.isfile(str(target)):
                                try:
                                    with open(str(target), "r", encoding="utf-8", errors="replace") as f:
                                        content = f.read(100_000)
                                except Exception:
                                    pass
                        sel = item.get("selection") or item.get("selectionRange")
                        hdr = f"--- Attached Context: {fpath}" + (f" (Lines {sel})" if sel else "") + " ---"
                        sections.append(f"{hdr}\n{content}\n" + "-" * len(hdr))
        except Exception:
            pass

    if active_file:
        if isinstance(active_file, dict):
            fpath = active_file.get("path") or active_file.get("relativePath") or active_file.get("name") or "active_file"
            content = active_file.get("content") or ""
            is_unt = bool(
                active_file.get("isUntitled")
                or str(fpath).lower().startswith("untitled")
                or str(active_file.get("uri", "")).startswith("untitled:")
            )
            if not content and not is_unt:
                target = active_file.get("fsPath") or active_file.get("path")
                if target and os.path.isfile(str(target)):
                    try:
                        with open(str(target), "r", encoding="utf-8", errors="replace") as f:
                            content = f.read(100_000)
                    except Exception:
                        pass
            sel = active_file.get("selection") or active_file.get("selectionRange")
            if is_unt:
                hdr = f"--- Active Editor (UNTITLED / UNSAVED IN-MEMORY DOCUMENT): {fpath} ---"
            else:
                hdr = f"--- Active Editor: {fpath}" + (f" (Lines {sel})" if sel else "") + " ---"
            sections.append(f"{hdr}\n{content}\n" + "-" * len(hdr))
        elif isinstance(active_file, str) and active_file.strip():
            sections.append(f"--- Active Editor ---\n{active_file}\n---------------------")

    if isinstance(attached_files, list):
        for item in attached_files:
            if isinstance(item, dict):
                fpath = item.get("path") or item.get("relativePath") or item.get("name") or "attached_file"
                content = item.get("content") or ""
                if not content:
                    target = item.get("fsPath") or item.get("path")
                    if target and os.path.isfile(str(target)):
                        try:
                            with open(str(target), "r", encoding="utf-8", errors="replace") as f:
                                content = f.read(100_000)
                        except Exception:
                            pass
                sel = item.get("selection") or item.get("selectionRange")
                hdr = f"--- Attached Context: {fpath}" + (f" (Lines {sel})" if sel else "") + " ---"
                sections.append(f"{hdr}\n{content}\n" + "-" * len(hdr))
            elif isinstance(item, str) and item.strip():
                sections.append(f"--- Attached Context ---\n{item}\n------------------------")

    if sections:
        return "\n[ATTACHED CONTEXT FILES & SELECTIONS]:\n" + "\n\n".join(sections)
    return ""


def active_editor_buffer_consent(payload: dict[str, Any], ui_mode: bool) -> bool:
    """Full-buffer context requires an explicit editor-host consent signal."""
    active_file = payload.get("activeFile")
    return bool(
        ui_mode
        and payload.get("activeEditorBufferIncluded") is True
        and isinstance(active_file, dict)
        and active_file.get("type") == "active-editor-buffer"
    )


def should_confirm_editor_buffer_handoff(
    included: bool,
    ui_mode: bool,
    sent_agents: list[str],
    next_agent: str,
) -> bool:
    if GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1":
        return False
    return bool(included and ui_mode and sent_agents and next_agent not in sent_agents)


def _extract_progress_steps(response: str, max_steps: int = 4) -> list[str]:
    """Extract concise non-code progress statements from a prior agent response."""
    if not response:
        return []
    stripped = re.sub(r"```.*?```", " ", str(response), flags=re.DOTALL)
    steps: list[str] = []
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"(?i)^[*`_]*ORCHESTRATOR_STATUS[*`_]*\s*:", line):
            continue
        if line.startswith(("[PROVIDER_ERROR", "[TOKEN_DEPLETED", '{"type": "stage_file"')):
            continue
        line = re.sub(r"\s+", " ", line)[:220]
        if line and line not in steps:
            steps.append(line)
        if len(steps) >= max_steps:
            break
    return steps


def _collect_modified_or_staged_files(
    baseline_ws: dict[str, Any] | None,
    post_ws: dict[str, Any] | None,
    staged_files: list[str] | None,
    prior_entries: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Collect deduplicated modified and in-memory staged files for handoff checkpoints."""
    seen: dict[str, str] = {}
    for item in prior_entries or []:
        if isinstance(item, dict) and item.get("path"):
            seen[str(item["path"])] = str(item.get("status") or "modified")
    before_hashes = (baseline_ws or {}).get("content_hashes") or {}
    after_hashes = (post_ws or {}).get("content_hashes") or {}
    for rel_path, new_hash in after_hashes.items():
        if before_hashes.get(rel_path) != new_hash:
            seen[str(rel_path)] = "modified"
    for rel_path in before_hashes:
        if rel_path not in after_hashes:
            seen[str(rel_path)] = "modified"
    for sf in staged_files or []:
        if sf:
            seen[str(sf)] = "staged"
    return [{"path": p, "status": st} for p, st in seen.items()]


def build_handoff_checkpoint(
    *,
    goal: str,
    previous_agent: str,
    previous_outcome: str,
    last_failure_reason: str,
    response: str = "",
    staged_files: list[str] | None = None,
    baseline_ws: dict[str, Any] | None = None,
    post_ws: dict[str, Any] | None = None,
    prior_checkpoint: dict[str, Any] | None = None,
    target_file: Path | None = None,
    change_desc: str = "",
    finish_reason: str | None = None,
    files_read: list[str] | None = None,
) -> dict[str, Any]:
    """Build a compact structured handoff checkpoint persisted in state/latest.json."""
    prior = prior_checkpoint if isinstance(prior_checkpoint, dict) else {}
    completed_steps: list[str] = [
        str(s)[:220] for s in (prior.get("completed_steps") or []) if isinstance(s, str) and s.strip()
    ]
    files_modified_or_staged = _collect_modified_or_staged_files(
        baseline_ws,
        post_ws,
        staged_files,
        prior_entries=prior.get("files_modified_or_staged") if isinstance(prior.get("files_modified_or_staged"), list) else None,
    )
    # Plans from an attempt that changed nothing are not completed steps.
    nothing_changed = not change_desc or bool(re.match(r"(?i)no (?:git )?workspace changes", change_desc))
    if files_modified_or_staged or not nothing_changed:
        for step in _extract_progress_steps(response):
            if step not in completed_steps:
                completed_steps.append(step)
    completed_steps = completed_steps[-8:]
    if not nothing_changed and not files_modified_or_staged:
        completed_steps.append(f"Workspace change detected: {change_desc}"[:220])
        completed_steps = completed_steps[-8:]

    already_read = [str(p) for p in [*(prior.get("files_read") or []), *(files_read or [])] if p]

    remaining_parts: list[str] = []
    fr_norm = str(finish_reason or "").strip().lower()
    if fr_norm in {"length", "max_tokens"}:
        remaining_parts.append(
            f"Previous response was truncated (finish_reason={finish_reason}); complete the remaining output without discarding existing work."
        )
    if target_file:
        remaining_parts.append(f"Ensure target file '{target_file}' is complete, verified, and free of errors.")
    if not remaining_parts:
        remaining_parts.append("Continue remaining requirements from the original goal without redoing completed steps.")

    return {
        "goal": re.sub(r"\s+", " ", str(goal or "")).strip()[:600],
        "completed_steps": completed_steps,
        "files_modified_or_staged": files_modified_or_staged,
        "files_read": list(dict.fromkeys(already_read))[-20:],
        "remaining_work": " ".join(remaining_parts)[:400],
        "last_failure_reason": redacted_error(str(last_failure_reason or previous_outcome))[:360],
        "previous_agent": str(previous_agent),
        "previous_outcome": str(previous_outcome),
        "failing_tests": str(prior.get("failing_tests") or ""),
        "updated_at": now_iso(),
    }


def format_handoff_checkpoint_for_prompt(checkpoint: dict[str, Any]) -> str:
    """Format a compact handoff checkpoint cleanly for Model B's prompt."""
    lines = [
        "======================================================================",
        "[STRUCTURED HANDOFF CHECKPOINT]",
        f"Goal: {checkpoint.get('goal', '')}",
        f"Previous Agent: {checkpoint.get('previous_agent', 'unknown')} ({checkpoint.get('previous_outcome', 'handoff')})",
        f"Last Failure Reason: {checkpoint.get('last_failure_reason', 'unknown')}",
    ]
    steps = checkpoint.get("completed_steps") or []
    if steps:
        lines.append("Completed Steps:")
        for s in steps:
            lines.append(f"  - {s}")
    files = checkpoint.get("files_modified_or_staged") or []
    if files:
        lines.append("Files Modified or Staged:")
        for item in files:
            if isinstance(item, dict):
                lines.append(f"  - [{item.get('status', 'modified')}] {item.get('path', '')}")
    already_read = checkpoint.get("files_read") or []
    if already_read:
        lines.append("Files Already Read:")
        lines.extend(f"  - {p}" for p in already_read)
    lines.append(f"Remaining Work: {checkpoint.get('remaining_work', '')}")
    if checkpoint.get("failing_tests"):
        lines.extend(["[TESTS MUST PASS]", str(checkpoint["failing_tests"])])
    lines.extend([
        "INSTRUCTIONS:",
        "1. Inspect modified/staged files above; do NOT rewrite completed work from scratch.",
        "2. Finish only the remaining work and verify checks before concluding.",
        "3. End with ORCHESTRATOR_STATUS: COMPLETE once verified.",
        "======================================================================",
    ])
    return "\n".join(lines)


def build_carried_file_context(
    checkpoint: dict[str, Any] | None,
    staged_contents: dict[str, str],
    provider: str,
) -> str:
    """Give the next agent the files earlier agents worked with, so it does not spend turns re-reading.

    Only whole files are included. Groq's free tier caps a request at 8000 tokens and local models have
    a small window, so those get less or only the names in the checkpoint.
    """
    budget = {"ollama": 0, "groq": 6000}.get((provider or "").strip().lower(), 32000)
    if not isinstance(checkpoint, dict) or budget == 0:
        return ""
    staged_paths = [str(i.get("path")) for i in checkpoint.get("files_modified_or_staged") or [] if isinstance(i, dict)]
    blocks: list[str] = []
    for raw in dict.fromkeys([*staged_contents, *staged_paths, *(checkpoint.get("files_read") or [])]):
        text = staged_contents.get(raw)
        note = "staged by an earlier agent, not on disk yet"
        if text is None:
            path = Path(raw)
            try:
                if not path.is_absolute() or path.stat().st_size > budget:
                    continue
                text, note = path.read_text(encoding="utf-8-sig"), "current content"
            except (OSError, UnicodeDecodeError):
                continue
        if len(text) > budget:
            continue
        budget -= len(text)
        blocks.append(f"--- {raw} ({note}) ---\n{text}")
    if not blocks:
        return ""
    return "\nFILES ALREADY COLLECTED BY EARLIER AGENTS (no need to read these again):\n" + "\n\n".join(blocks)


def local_agent_env() -> dict[str, str]:
    """The only variables a local Ollama agent gets; no provider key is passed on."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "COMSPEC": os.environ.get("COMSPEC", r"C:\Windows\system32\cmd.exe"),
        "PYTHONPATH": str(APP_DIR),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "OLLAMA_NO_CLOUD": "1",
        "OLLAMA_HOST": "127.0.0.1:11434",
        "_ORCH_CLINE_MANAGED": "1",
    }
    # Without a home folder the workspace guard rejects every workspace, so no file can be read.
    for key in ("USERPROFILE", "HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def record_terminal_failure(state: dict[str, Any]) -> dict[str, Any] | None:
    """Save and announce why the run ended, taken from the last failed attempt and not an earlier one."""
    failed = [
        a for a in state.get("attempts", [])
        if isinstance(a, dict)
        and a.get("outcome") not in {None, "complete", "running"}
    ]
    # An agent that was never started did not cause the failure.
    failed = [a for a in failed if not str(a.get("outcome")).startswith("skipped")] or failed
    if not failed:
        state.pop("terminal_failure", None)
        return None
    last = failed[-1]
    provider, model = str(last.get("provider") or ""), str(last.get("model_id") or "")
    category = str(last.get("error_category") or last.get("original_outcome") or last.get("outcome") or "failed")
    if category == "empty_response":
        category = "EMPTY_RESPONSE"
    detail = last.get("error_summary") or last.get("error")
    if not detail:
        detail = "handed the task on without finishing it" if category == "handoff" else category
    reason = re.sub(r"\[PROVIDER_ERROR[^\]]*\]\s*", "", str(detail))
    reason = re.sub(r"\s+", " ", redacted_error(reason)).strip()[:300]
    route = provider_policy.route_label(provider, model)
    banner = f"[PROVIDER_ERROR category={category} status={last.get('status_code') or 'n/a'}] "
    banner += f"{last.get('label') or last.get('agent')}{f' ({route})' if route else ''}: {reason}"
    checkpoint = state.get("handoff_checkpoint") if isinstance(state.get("handoff_checkpoint"), dict) else {}
    kept = [Path(str(p)).name for p in checkpoint.get("files_read") or []]
    if kept:
        banner += f"\nFiles already read and kept for the next run: {', '.join(kept)}"
    changed = [Path(str(i.get("path"))).name for i in checkpoint.get("files_modified_or_staged") or []]
    if changed:
        banner += f"\nFiles already changed or staged: {', '.join(changed)}"
    state["terminal_failure"] = {
        "agent": last.get("agent"), "provider": provider, "model": model, "category": category,
        "status_code": last.get("status_code"), "reason": reason, "banner": banner,
    }
    if UI_MODE:
        _print_agent_text(f"\n{banner}\n")
    else:
        print(f"\n{banner}")
    return state["terminal_failure"]


NO_EDITS_PRODUCED = response_grounding.NO_EDITS_PRODUCED
PARTIAL_EDITS_MISSING = response_grounding.PARTIAL_EDITS_MISSING
_EDIT_REQUEST_RE = re.compile(
    r"(?i)\b(?:add|build|change|convert|correct|create|debug|delete|edit|extract|fix|generate|implement|improve|insert|"
    r"make|migrate|modify|move|optimi[sz]e|patch|refactor|remove|rename|replace|rewrite|scaffold|split|update|write)\b"
)
_NOT_AN_EDIT_REQUEST_RE = re.compile(
    r"(?i)^\s*(?:please\s+)?(?:(?:can|could|would) you\s+)?(?:please\s+)?"
    r"(?:what|why|how|where|which|who|when|is|are|does|do i|should|explain|describe|summari[sz]e|review|analy[sz]e|"
    r"list|show|tell|run)\b"
    r"|\b(?:do not|don't|without)\s+(?:edit|chang|modify|writ|touch)\w*\s+(?:any\s+(?:files?|code)|files|anything)\b"
    r"(?!\s+(?:else|in|other|outside|except))"
)
_THEN_EDIT_RE = re.compile(rf"(?i)\b(?:and|then)\s+(?:then\s+)?{_EDIT_REQUEST_RE.pattern[4:]}")
_EDIT_CLAIM_RE = re.compile(
    r"(?im)^<<<<<<< SEARCH|^#+\s*(?:summary of changes|changes made|files? changed)\b"
    r"|\bI(?:'ve| have)? (?:successfully )?(?:updated|created|fixed|modified|edited|added|rewrote|refactored)\s+(?:the\s+)?`"
)


def claims_missing_edits(task: str, response: str, permissions: Iterable[dict[str, Any]] = ()) -> bool:
    """For a run that changed nothing: True when the request needed an edit or the answer says there was one."""
    if _EDIT_CLAIM_RE.search(response):
        return True
    if any(
        p.get("decision") == "approved_once"
        and str(p.get("tool_kind") or "").lower() not in {"read", "search", "think", "fetch"}
        for p in permissions
    ):
        return False  # a command that the user approved may have done the work outside the project's files
    if _NOT_AN_EDIT_REQUEST_RE.search(task):
        return bool(_THEN_EDIT_RE.search(task))
    return bool(_EDIT_REQUEST_RE.search(task))


def record_attempt_failure_and_checkpoint(
    *,
    state: dict[str, Any],
    attempt: dict[str, Any],
    agent: dict[str, Any],
    result: dict[str, Any],
    outcome: str,
    classification_error: str | None,
    has_workspace_changes: bool,
    change_desc: str,
    is_uncertain: bool,
    had_tool_approval: bool,
    staged_files: list[str],
    auto_approve: bool,
    enable_midstream_relay: bool,
    enable_circuit_breaker: bool,
    circuit_store: Any,
    exhausted_provider_pools: set[str],
    quota_group: str | None,
    attempt_baseline_workspace: dict[str, Any] | None,
    post_attempt_workspace: dict[str, Any] | None,
    target_file: Path | None,
    ui_mode: bool = False,
) -> tuple[str, str | None, str, bool]:
    """Record diagnostics, pool exhaustion, and circuit breaker BEFORE rewriting outcome to handoff.

    Returns: (final_outcome, final_classification_error, handoff_note, circuit_recorded).
    """
    name = str(agent.get("name", attempt.get("agent", "unknown")))
    provider = str(attempt.get("provider", ""))
    model_id = str(attempt.get("model_id", ""))
    response = str(attempt.get("response", ""))
    error_category = attempt.get("error_category") or result.get("error_category")
    error_summary = attempt.get("error_summary") or result.get("error_summary")
    status_code = attempt.get("status_code") if attempt.get("status_code") is not None else result.get("status_code")
    retry_after = attempt.get("retry_after") if attempt.get("retry_after") is not None else result.get("retry_after")
    finish_reason = attempt.get("finish_reason") or result.get("finish_reason")
    initial_outcome = outcome
    circuit_recorded = False
    handoff_note = ""

    # 1. ALWAYS record provider_diagnostic, exhausted_provider_pools, and CircuitBreakerStore
    #    BEFORE overwriting outcome = "handoff" when partial workspace edits exist.
    should_record_provider_failure = error_category != NO_EDITS_PRODUCED and (  # the route itself works
        initial_outcome in {"provider_failure", "failed"}
        or (
            isinstance(error_category, str)
            and error_category.strip().lower() in STRUCTURED_PROVIDER_FAILURE_CATEGORIES
        )
        or (isinstance(status_code, int) and (status_code in {401, 402, 403, 404, 429} or 500 <= status_code <= 599))
    )
    if should_record_provider_failure:
        diag_parts = [
            f"[PROVIDER_ERROR category={error_category} status={status_code}]" if error_category or status_code else "",
            str(error_summary or ""),
            str(classification_error or ""),
            "\n".join(result.get("stderr", []) if isinstance(result.get("stderr"), list) else []),
            response if not error_summary else "",
        ]
        diagnostic_text = "\n".join(part for part in diag_parts if part)
        attempt["provider_diagnostic"] = redacted_error(diagnostic_text)[-4000:]
        pool = provider_pool_key(agent)
        if pool and (
            str(error_category or "").lower() == "shared_quota"
            or is_shared_provider_pool_failure(diagnostic_text)
        ):
            exhausted_provider_pools.add(pool)
            state["exhausted_provider_pools"] = sorted(exhausted_provider_pools)
            attempt["provider_pool"] = pool
            attempt["provider_pool_exhausted"] = True
            if not ui_mode:
                print(
                    f"\nShared quota exhausted for provider pool {pool!r}; "
                    "remaining routes in this pool will be skipped."
                )
        elif not ui_mode:
            print(
                f"\nProvider/model failure detected for {name}; "
                "capturing state before trying the next eligible route."
            )
        if circuit_store is not None and enable_circuit_breaker:
            cb_kwargs: dict[str, Any] = {}
            if isinstance(retry_after, (int, float)) and retry_after > 0:
                cb_kwargs["duration_override"] = float(retry_after)
            circuit_failure = circuit_store.record_failure(
                provider,
                model_id,
                attempt["provider_diagnostic"] or classification_error or initial_outcome,
                quota_group,
                **cb_kwargs,
            )
            attempt["circuit_breaker"] = circuit_failure
            circuit_recorded = True

    # 2. Rewrite outcome for partial workspace changes / staged edits AFTER recording failure telemetry.
    if outcome in {"provider_failure", "failed", "handoff"}:
        if has_workspace_changes or is_uncertain or had_tool_approval or bool(staged_files):
            attempt["original_outcome"] = initial_outcome
            if auto_approve or enable_midstream_relay:
                outcome = "handoff"
                attempt["outcome"] = "handoff"
                staged_note = f"; staged={len(staged_files)}" if staged_files and "staged for review" not in change_desc else ""
                classification_error = (
                    f"Relaying to next agent after partial modifications ({change_desc}{staged_note})."
                )
                attempt["error"] = classification_error
                if not ui_mode:
                    print(
                        f"\n[MID-TASK RELAY] Agent {name} stopped with partial modifications "
                        f"({change_desc}{staged_note}). Persisting structured handoff_checkpoint."
                    )
            else:
                outcome = "needs_user"
                reason_detail = change_desc
                if had_tool_approval and not has_workspace_changes:
                    reason_detail = "tool action was approved; potential side-effect cannot be ruled out"
                classification_error = (
                    f"Partial workspace modifications detected during {initial_outcome} attempt ({reason_detail}). "
                    "Automatic failover paused for user review to prevent conflicting edits. No files were reverted."
                )
                attempt["outcome"] = outcome
                attempt["error"] = classification_error

    # 3. Build and persist compact handoff_checkpoint in state/latest.json for continuation agents.
    if outcome in {"provider_failure", "failed", "handoff"}:
        last_reason = (
            str(error_summary)
            if error_summary
            else (str(classification_error) if classification_error else f"{initial_outcome}")
        )
        checkpoint = build_handoff_checkpoint(
            goal=str(state.get("original_task") or state.get("task") or ""),
            previous_agent=name,
            previous_outcome=initial_outcome,
            last_failure_reason=last_reason,
            response=response,
            staged_files=staged_files,
            baseline_ws=attempt_baseline_workspace,
            post_ws=post_attempt_workspace,
            prior_checkpoint=state.get("handoff_checkpoint"),
            target_file=target_file,
            change_desc=change_desc,
            finish_reason=finish_reason,
            files_read=attempt.get("files_read"),
        )
        state["handoff_checkpoint"] = checkpoint
        handoff_note = format_handoff_checkpoint_for_prompt(checkpoint)

    return outcome, classification_error, handoff_note, circuit_recorded


def is_read_only_mode(chat_mode: str, execution_mode: str) -> bool:
    """Ask and Plan runs may read and answer, but never write or stage files."""
    return chat_mode == "ask" or execution_mode == "plan"


def compose_prompt(
    task: str,
    history: list[dict[str, Any]],
    snapshot: dict[str, str],
    project: Path,
    original_task: str | None = None,
    handoff_note: str | None = None,
    chat_mode: str = "agent",
    execution_mode: str = "interactive",
    context_block: str = "",
    conversation_history: list[dict[str, Any]] | None = None,
    target_file: Path | None = None,
    is_untitled: bool = False,
    resolution_source: str = "default",
    handoff_checkpoint: dict[str, Any] | None = None,
    carried_files: str = "",
) -> str:
    original = original_task or task
    read_only = is_read_only_mode(chat_mode, execution_mode)
    is_handoff = bool(history or handoff_note or handoff_checkpoint)
    parts = [
        "You are one worker in a free-tier-first coding-agent handoff system.",
        "WORKSPACE: " + str(project),
        "TOP-LEVEL ENTRIES (file contents are not included; read what you need on demand with "
        "@@READ: path@@ / @@LIST: dir@@ or your own read tools):\n" + build_workspace_listing(project),
    ]
    mentions_desktop = resolution_source == "explicit_destination" or "desktop" in f"{original}\n{task}".lower()
    if mentions_desktop and not read_only and target_resolver is not None and hasattr(target_resolver, "get_desktop_dir"):
        try:
            active_desktop = target_resolver.get_desktop_dir()
            parts.append(
                f"[ACTIVE WINDOWS DESKTOP]: {active_desktop}\n"
                f"When generating scripts that write or open files near the script or on the Desktop, "
                f"prefer `Path(__file__).resolve().parent` or the resolved Desktop directory `{active_desktop}` — NEVER hardcode a user-specific Desktop path."
            )
        except Exception:
            pass
    if read_only:
        if target_file:
            parts.append(f"[REFERENCE FILE (read-only)]: {target_file}")
    elif resolution_source == "explicit_destination":
        destination_directive = (
            f"[RESOLVED DESTINATION]: {project}\n"
            "The user explicitly requested this destination (a Desktop/Downloads folder mention or a full path). "
            "The exact resolved directory is listed above. "
        )
        if target_file:
            destination_directive += (
                f"Create or edit EXACTLY this resolved target file: {target_file}. "
                "Do NOT substitute a different filename or directory."
            )
        else:
            destination_directive += (
                "Choose a suitable filename and create it directly inside this resolved directory. "
                "Do NOT write into other workspaces or default directories."
            )
        parts.append(destination_directive)
    if is_untitled and target_file is None and not read_only:
        parts.append(
            "[ACTIVE EDITOR: UNTITLED (Unsaved Document)]\n"
            "The user is working in an unsaved Untitled document in their editor.\n"
            "CRITICAL DIRECTIVE: Do NOT create or write files to disk. Do NOT use tools to create files.\n"
            "Return the complete, working code directly in your response so the user can review it and save via VS Code Save / Save As.\n"
            "End your response with ORCHESTRATOR_STATUS: COMPLETE."
        )
    elif target_file and not read_only:
        parts.append(
            f"[PRIMARY TARGET FILE]: {target_file}\n"
            f"All requested edits MUST be applied directly to: {target_file}\n"
            "Do NOT create duplicate files in other locations or default workspaces.\n"
            f"Verify the exact path before and after making changes."
        )
    if chat_mode == "ask":
        parts.append(
            "[MODE: READ-ONLY Q&A / CHAT EXPLANATION]\n"
            "You are in Chat/Explanation mode. Answer the user's questions, explain code, or provide code snippets directly in chat.\n"
            "Do NOT modify any files on disk, do NOT create new files, and do NOT invoke destructive actions; writes are blocked. Reading files is allowed.\n"
            "If the user asks what this project is or how it works, first @@READ@@ README.md, or the main entry file if there is none, "
            "then explain it from what you read. Never guess from file names, and do not ask which part they mean.\n"
            "End your response with ORCHESTRATOR_STATUS: COMPLETE."
        )
    if execution_mode == "plan":
        parts.append(
            "[MODE: PLAN FIRST]\n"
            "Generate a clear, step-by-step implementation plan. "
            "Outline exactly which files you would create or modify, and the changes you propose. "
            "This run is read-only: file writes and staging are blocked, so do NOT emit file edits. "
            "The user reviews the plan and starts a separate run to apply it."
        )
    if context_block:
        parts.append(context_block)

    parts.extend([
        "RULES: Never select or recommend paid plans, paid models, overages, or billing. Never expose credentials. Do not undo earlier work without inspecting it. Use project-local changes only. Reading files in the workspace and proposing edits is already permitted, so never ask for that in your answer; other tools ask through the normal ACP permission flow.",
        "INTENT TRIAGE: If the user prompt is a greeting, respond conversationally."
        if read_only else
        "INTENT TRIAGE: If the user prompt is a greeting or lacks specific technical requirements, respond conversationally and ask for clarification. Do NOT attempt to modify files unless explicit technical instructions are provided.",
    ])
    if not read_only:
        parts.extend([
            "MANDATORY PRE-EDIT CHECK: Before modifying files, inspect git status, read the relevant target files and surrounding code, and review existing diffs. On handoff, inspect prior agent attempts and continue from their work rather than restarting. Make the smallest targeted edit: send only the lines that change plus 1-2 lines of context, never a whole function; never rewrite an entire file to change a few lines. Preserve unrelated, staged, unstaged, and untracked work. Never use destructive rollback, reset, clean, or whole-file replacement commands. Before finishing, review the exact diff, run relevant checks, and report changed files, checks run, and remaining work. If a broad rewrite or unexpectedly large deletion appears necessary, stop and request user approval first.",
            "SURGICAL EDIT FORMAT: When modifying existing files, prefer targeted `<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE` patch blocks (handled by `diff_engine.apply_patch()`) or surgical edit tools instead of whole-file rewrites.",
        ])
    parts.extend([
        "\nORIGINAL TASK:\n" + original,
        "\nCURRENT INSTRUCTION FOR THIS AGENT:\n" + (task if task != original else ""),
        "\nPROJECT STATE:\n" + (
            git_handoff_summary(snapshot) if is_handoff else "(not included; inspect on demand)"
        ),
    ])
    if history:
        parts.append("\nPREVIOUS AGENT ATTEMPTS (continue from this; do not restart):")
        for entry in history[-3:]:
            orig_outcome = entry.get("original_outcome")
            outcome_label = (
                f"{entry.get('outcome')} (initial: {orig_outcome})"
                if orig_outcome and orig_outcome != entry.get("outcome")
                else str(entry.get("outcome"))
            )
            staged_count = len(entry.get("staged_files") or [])
            summary_lines = [
                f"\nAgent: {entry.get('agent')}",
                f"Outcome: {outcome_label}",
            ]
            if staged_count:
                summary_lines.append(f"Staged files: {staged_count}")
            err_excerpt = str(entry.get("error_summary") or entry.get("error") or "")[:300]
            if err_excerpt:
                summary_lines.append(f"Error: {err_excerpt}")
            if not handoff_checkpoint:
                resp_snippet = str(entry.get("response", "")).strip()
                if resp_snippet:
                    summary_lines.append(f"Progress excerpt:\n{resp_snippet[:400]}")
            parts.append("\n".join(summary_lines))
    if handoff_checkpoint:
        parts.append(
            "\nMANDATORY HANDOFF CONTEXT FROM PREVIOUS AGENT:\n"
            + format_handoff_checkpoint_for_prompt(handoff_checkpoint)
        )
    elif handoff_note:
        parts.append("\nMANDATORY HANDOFF CONTEXT FROM PREVIOUS AGENT:\n" + handoff_note)
    if carried_files:
        parts.append(carried_files)
    if conversation_history and isinstance(conversation_history, list):
        hist_parts = []
        for msg in conversation_history[-8:]:
            if isinstance(msg, dict):
                role = str(msg.get("role", "user")).upper()
                c = str(msg.get("content", "")).strip()
                if c:
                    if len(c) > 3000:
                        c = c[:3000] + "... [truncated]"
                    hist_parts.append(f"[{role}]: {c}")
        if hist_parts:
            parts.append("\nPRIOR CONVERSATION TURNS:\n" + "\n\n".join(hist_parts))
    parts.append(
        "FINAL RESPONSE CONTRACT: This is the final instruction in the prompt. "
        "Inspect the task result before choosing exactly one status. End your "
        "response with exactly one standalone status line and put no text after it. "
        "Use ORCHESTRATOR_STATUS: COMPLETE only when the requested work and relevant "
        "checks are verified. Use ORCHESTRATOR_STATUS: HANDOFF when you cannot "
        "continue, including provider, quota, or authentication failure. Use "
        "ORCHESTRATOR_STATUS: NEEDS_USER when human permission, a decision, or "
        "review is required. Never claim unverified results."
    )
    return "\n\n".join(parts)


def should_run_ollama_fallback(requested_agent: str | None) -> bool:
    """Do not invoke any alternate agent in single-agent test mode."""
    return not str(requested_agent or "").strip()


def run_local_chat_only(
    task: str,
    cfg: dict[str, Any],
    conversation_history: list[dict[str, Any]] | None = None,
    context_block: str = "",
) -> str:
    """Answer chat-only prompts through local Ollama without launching tool-capable agents."""
    settings = cfg.get("ollama", {})
    if not isinstance(settings, dict):
        raise OrchestratorError("Local chat is unavailable because the Ollama configuration is invalid.")

    model = str(settings.get("model", "qwen2.5-coder-backup:3b")).strip()
    decision = provider_policy.authorize_model_request("ollama", model, config=cfg)
    if not decision.eligible:
        raise OrchestratorError("Local chat is blocked by the zero-cost policy: " + decision.reason)

    url = str(settings.get("api_url", "http://127.0.0.1:11434/api/chat")).strip()
    try:
        parsed_url = urlsplit(url)
        valid_local_url = (
            parsed_url.scheme == "http"
            and parsed_url.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed_url.port == 11434
            and parsed_url.path.rstrip("/") == "/api/chat"
            and not parsed_url.username
            and not parsed_url.password
            and not parsed_url.query
            and not parsed_url.fragment
        )
    except ValueError:
        valid_local_url = False
    if not valid_local_url:
        raise OrchestratorError("Chat-only mode permits only the local Ollama API at 127.0.0.1:11434/api/chat.")

    messages: list[dict[str, str]] = [{
        "role": "system",
        "content": (
            "You are a conversational assistant in Vega IDE. For greetings, respond naturally and briefly. "
            "If the user prompt is a greeting or lacks specific technical requirements, respond conversationally "
            "and ask for clarification. Do NOT attempt to modify files unless explicit technical instructions "
            "are provided. You have no tools and cannot modify files."
        ),
    }]
    if context_block.strip():
        messages.append({
            "role": "system",
            "content": "User-provided code context for answering the request:\n" + context_block[:12000],
        })
    for item in (conversation_history or [])[-8:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", "")).strip().lower()
        content = item.get("content")
        if role in {"user", "assistant"} and isinstance(content, str) and content.strip():
            if role == "user" and content.strip() == task.strip():
                continue
            messages.append({"role": role, "content": content[:3000]})
    messages.append({"role": "user", "content": task})

    try:
        timeout = max(1, int(settings.get("timeout_seconds", 180)))
    except (TypeError, ValueError) as exc:
        raise OrchestratorError("Local chat timeout configuration must be an integer.") from exc

    body = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": 0.2, "num_predict": 1024},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise OrchestratorError(f"Local chat request failed with HTTP {exc.code}.") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise OrchestratorError(f"Local chat request failed: {type(exc).__name__}.") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OrchestratorError("Local chat returned an invalid response.") from exc

    message = data.get("message") if isinstance(data, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise OrchestratorError("Local chat returned an empty response.")
    return content.strip()


def run_ollama_fallback(task: str, state: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    settings = cfg.get("ollama", {})
    model = settings.get("model", "qwen2.5-coder-backup:3b")
    url = settings.get("api_url", "http://127.0.0.1:11434/api/chat")
    decision = provider_policy.authorize_model_request("ollama", str(model), config=cfg)
    if not decision.eligible:
        return {"agent": "ollama", "label": f"Ollama {model} (text-only fallback)", "outcome": "unavailable", "response": "", "error": "Local fallback blocked by zero-cost policy: " + decision.reason}
    history = state.get("attempts", [])
    context = compose_prompt(
        task, history, git_snapshot(Path(cfg["project_path"])), Path(cfg["project_path"]),
        handoff_checkpoint=state.get("handoff_checkpoint"),
    )
    context += "\n\nFINAL LOCAL FALLBACK MODE: You cannot edit files or run tools in this fallback. Provide an actionable recovery plan or patch text only. End with ORCHESTRATOR_STATUS: NEEDS_USER."
    context = apply_context_window_guard(context, original_task=task, handoff_note="")
    body = {"model": model, "messages": [{"role": "user", "content": context}], "stream": False, "options": {"temperature": 0.2}}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=int(settings.get("timeout_seconds", 180))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        response = (((data.get("message") or {}).get("content")) or "").strip()
        if provider_streaming.is_empty_agent_text(response):
            raise OrchestratorError(f"EMPTY_RESPONSE: {model} returned no usable answer and made no file edits")
        print("\n\n===== OLLAMA LOCAL FALLBACK (TEXT-ONLY; NO FILE CHANGES) =====\n")
        print(response)
        return {"agent": "ollama", "label": f"Ollama {model} (text-only fallback)", "outcome": "needs_user", "response": redacted_error(response), "error": None, "usage": data.get("prompt_eval_count", 0)}
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OrchestratorError) as exc:
        category = (
            "empty_response" if str(exc).startswith("EMPTY_RESPONSE")
            else "timeout" if isinstance(getattr(exc, "reason", exc), TimeoutError)
            else "request_failed"
        )
        return {
            "agent": "ollama", "label": f"Ollama {model}", "provider": "ollama", "model_id": str(model),
            "outcome": "unavailable", "response": "", "error": redacted_error(str(exc)), "error_category": category,
        }


def command_health(cfg: dict[str, Any]) -> int:
    print("AI Agent Orchestrator -- read-only preflight\n")
    print("Project folder:", cfg.get("project_path", "(not set)"))
    print("Automatic tool approval: DISABLED (every permission request is interactive)")
    print("Paid fallback: DISABLED by policy; stop/fallback on quota/billing errors")
    all_ok = True
    for agent in cfg.get("agents", []):
        name = agent.get("name", "unknown")
        if not agent.get("enabled", True):
            print(f"[SKIP] {name}: {agent.get('reason', 'disabled')}")
            continue
        if agent.get("type") == "manual":
            print(f"[MANUAL ONLY] {name}: {agent.get('reason', 'not callable from orchestrator')}")
            continue
        cmd, err = resolve_command(agent)
        if err:
            all_ok = False
            print(f"[MISSING] {name}: {err}")
        else:
            print(f"[FOUND] {name}: {cmd[0]} {subprocess.list2cmdline(cmd[1:])}")
    ollama_cfg = cfg.get("ollama", {})
    try:
        req = urllib.request.Request(ollama_cfg.get("api_url", "http://127.0.0.1:11434/api/tags").replace("/api/chat", "/api/tags"), method="GET")
        with urllib.request.urlopen(req, timeout=3) as response:
            tags = json.loads(response.read().decode("utf-8"))
        models = [m.get("name", "") for m in tags.get("models", [])]
        local_model = ollama_cfg.get("model", "qwen2.5-coder-backup:3b")
        print(f"[FOUND] Ollama API: {local_model} {'available' if any(local_model in m for m in models) else 'NOT IN MODEL LIST'}")
    except Exception as exc:
        all_ok = False
        print(f"[UNAVAILABLE] Ollama API: {exc}")
    print("\nPreflight completed. No AI prompts were sent and no project files were changed.")
    return 0 if all_ok else 1


def add_copilot_allowance(agents: list[dict[str, Any]], only_agent: str = "") -> None:
    """Give an enabled Copilot route its free balance, which the zero-cost policy requires.

    Asking GitHub takes seconds, and most runs never reach Copilot. A positive balance from the last day is
    enough to keep it in the lineup, because run() reads the balance again just before Copilot is used.
    A run restricted to Copilot has no such second check, so it always starts from a current balance.
    """
    if only_agent and only_agent.casefold() != "copilot":
        return
    for agent in agents:
        if agent.get("name") == "copilot" and agent.get("enabled", True) and "included_allowance_verified" not in agent:
            allowance = {} if only_agent else provider_policy.copilot_allowance(STATE_DIR, max_age=86400)
            if not provider_policy.evaluate_route({**agent, **allowance}).eligible:
                allowance = provider_policy.copilot_allowance(STATE_DIR)
            agent.update(allowance)


def is_zero_cost_agent(
    agent: dict[str, Any],
    config: dict[str, Any] | None = None,
    evaluation_authorized: bool = False,
) -> tuple[bool, str]:
    """Use the exact provider/model catalogue; provider names never imply price."""
    decision = provider_policy.evaluate_route(
        agent,
        evaluation_task=bool(evaluation_authorized),
        config=config,
    )
    return decision.eligible, decision.reason


def filter_zero_cost_agents(
    candidates: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    evaluation_authorized: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """Keep only routes explicitly approved by the central zero-cost policy."""
    eligible_agents: list[dict[str, Any]] = []
    rejected_agents: list[tuple[dict[str, Any], str]] = []
    for candidate in candidates:
        eligible, reason = is_zero_cost_agent(
            candidate,
            config,
            evaluation_authorized=evaluation_authorized,
        )
        if eligible:
            eligible_agents.append(candidate)
        else:
            rejected_agents.append((candidate, reason))
    return eligible_agents, rejected_agents


def select_agent_subset(
    agents: list[dict[str, Any]], requested_name: str | None
) -> list[dict[str, Any]]:
    """Restrict a run to exactly one named agent when requested."""
    wanted = str(requested_name or "").strip().casefold()
    if not wanted:
        return list(agents)

    matches = [
        agent for agent in agents
        if isinstance(agent, dict)
        and str(agent.get("name", "")).strip().casefold() == wanted
    ]
    if len(matches) != 1:
        raise OrchestratorError(
            f"Expected exactly one configured agent named {requested_name!r}; "
            f"found {len(matches)}"
        )
    return matches


def self_test() -> int:
    # Local, network-free smoke tests of core safety and ACP protocol wiring.
    test_agents = [{"name": "alpha"}, {"name": "Beta"}]
    assert select_agent_subset(test_agents, None) == test_agents
    assert select_agent_subset(test_agents, "BETA") == [test_agents[1]]
    missing_agent_rejected = False
    try:
        select_agent_subset(test_agents, "not-configured")
    except OrchestratorError:
        missing_agent_rejected = True
    assert missing_agent_rejected

    assert not is_zero_cost_agent({
        "name": "kiro", "type": "acp", "command": "kiro-cli.exe",
        "zero_cost_only": True,
    })[0]
    assert not is_zero_cost_agent({
        "name": "copilot", "type": "acp", "command": "copilot.exe",
        "zero_cost_only": True,
    })[0]
    assert is_zero_cost_agent({
        "name": "copilot", "type": "acp", "command": "copilot.exe",
        "zero_cost_only": True, "included_allowance_verified": True,
        "remaining_included_requests": 2,
    })[0]
    assert not is_zero_cost_agent({
        "name": "kiro", "type": "acp", "command": "kiro-cli.exe",
    })[0]
    assert not is_zero_cost_agent({
        "name": "copilot", "type": "acp", "command": "copilot.exe",
    })[0]
    assert is_zero_cost_agent({
        "type": "cline_cli",
        "args": ["cline", "--provider", "openrouter", "--model", "nvidia/nemotron-3-ultra-550b-a55b:free"],
    })[0]
    assert is_zero_cost_agent({
        "type": "cline_cli",
        "args": ["cline", "--provider", "openrouter", "--model", "openrouter/free"],
    })[0]
    assert not is_zero_cost_agent({
        "type": "acp", "args": ["kiro-cli"],
    })[0]
    assert not is_zero_cost_agent({
        "type": "acp", "args": ["copilot"],
    })[0]
    assert not is_zero_cost_agent({
        "type": "cline_cli",
        "args": ["cline", "--provider", "openrouter", "--model", "openai/example-paid-model"],
    })[0]
    assert not is_zero_cost_agent({
        "type": "cline_cli", "args": ["cline", "openrouter"],
    })[0]
    assert should_run_ollama_fallback(None)
    assert should_run_ollama_fallback("")
    assert not should_run_ollama_fallback("cline-ling-3.0-flash")
    assert not should_run_ollama_fallback("cline-nemotron-super-vl")
    local_test_agent = {
        "name": "cline-ollama-local",
        "type": "cline_cli",
        "zero_cost_only": True,
        "local_only": True,
        "args": [
            "cline",
            "--config", str(APP_DIR / "cline-ollama-config"),
            "--json", "--provider", "ollama",
            "--model", "qwen2.5-coder-backup:3b",
            "--auto-approve", "false",
        ],
    }
    assert is_zero_cost_agent(local_test_agent)[0]
    wrong_local_agent = copy.deepcopy(local_test_agent)
    wrong_local_agent["args"] = [
        "cline", "--config", str(APP_DIR / "cline-ollama-config"),
        "--json", "--provider", "openrouter",
        "--model", "qwen2.5-coder-backup:3b",
        "--auto-approve", "false",
    ]
    assert not is_zero_cost_agent(wrong_local_agent)[0]
    assert [
        agent["name"] for agent in put_local_coding_agent_last([
            {"name": "cline-ollama-coder"},
            {"name": "cloud-agent"},
            {"name": "cline-ollama-qwen"},
            {"name": "cline-ollama-vega"},
        ])
    ] == [
        "cloud-agent",
        "cline-ollama-vega",
        "cline-ollama-coder",
        "cline-ollama-qwen",
    ]

    assert is_quota_or_provider_failure("Usage limit reached for all Pro models")
    assert provider_pool_key({
        "args": ["cline", "--provider", "openrouter", "--model", "openrouter/free"]
    }) == "openrouter"
    assert is_shared_provider_pool_failure(
        "Rate limit exceeded: free-models-per-day"
    )
    assert is_shared_provider_pool_failure(
        "Usage limit reached for all Pro models"
    )
    assert not is_shared_provider_pool_failure(
        "This model exceeded its context token limit"
    )
    assert is_quota_or_provider_failure("HTTP 429 Too Many Requests")
    assert not is_quota_or_provider_failure("Implemented the requested fix and tests pass")
    assert classify_agent_response("", "end_turn", []) == ("failed", "ACP returned no assistant text (stopReason=end_turn).")
    assert classify_agent_response("ORCHESTRATOR_STATUS: HANDOFF", "end_turn", [])[0] == "handoff"
    assert classify_agent_response("", "end_turn", ["HTTP 429 Too Many Requests"])[0] == "provider_failure"
    assert cline_acp_command([
        "node", "cline", "--json", "--provider", "openrouter",
        "--model", "openrouter/free", "--auto-approve", "false",
    ]) == [
        "node", "cline", "--provider", "openrouter",
        "--model", "openrouter/free", "--auto-approve", "false", "--acp",
    ]
    assert "-y" not in cline_acp_command(["cline", "--json", "-y"])
    cost_warning = "CRITICAL SAFETY VIOLATION: Cline reported non-zero cost $0.01. Policy forbids paid usage."
    assert classify_agent_response(
        "ORCHESTRATOR_STATUS: COMPLETE", "completed", [cost_warning]
    )[0] == "needs_user"

    prompt = compose_prompt("self test", [], {"status": "clean", "diff_stat": "", "diff": ""}, Path("."))
    assert "ORCHESTRATOR_STATUS: COMPLETE" in prompt
    mock = ACPProcess([sys.executable, str(APP_DIR / "mock_acp_agent.py")], APP_DIR, timeout=10)
    result = mock.run_task("Reply with MOCK_OK")
    assert "MOCK_OK" in result["text"], f"mock ACP text missing: {result}"
    assert "ORCHESTRATOR_STATUS: COMPLETE" in result["text"]
    handoff = build_handoff_briefing("mock-previous-agent", "simulated provider failure")
    handoff_prompt = compose_prompt(
        "self test", [], {"status": "clean", "diff_stat": "", "diff": ""},
        Path("."), handoff_note=handoff
    )
    assert "MANDATORY HANDOVER BRIEFING" in handoff_prompt
    assert "simulated provider failure" in handoff_prompt

    # Regression tests: blocked commands stop; whitelisted commands
    # still go through the existing one-time approval prompt.
    assert safety_guard is not None, "Safety guard must be available for this test."
    from unittest.mock import patch as mock_patch

    permission_options = [
        {"name": "Allow once", "kind": "allow_once", "optionId": "allow-once"},
        {"name": "Deny once", "kind": "reject_once", "optionId": "deny-once"},
    ]

    blocked_client = ACPProcess.__new__(ACPProcess)
    blocked_client.user_denied = False
    blocked_client.safety_blocked = False
    blocked_client.approval_pending = False
    blocked_client.pending_permission_command = ""
    blocked_client.permission_events = []
    blocked_client.cwd = APP_DIR
    blocked_client.explicit_destination = None
    blocked_client.auto_approve = False
    blocked_replies = []
    blocked_client.send = blocked_replies.append
    blocked_client._permission({
        "id": 701,
        "params": {
            "options": permission_options,
            "toolCall": {
                "title": "Run Command",
                "rawInput": {"command": "git reset --hard"},
            },
        },
    })
    assert blocked_client.safety_blocked
    assert blocked_client.user_denied is False
    assert blocked_replies[-1]["result"]["outcome"]["outcome"] == "cancelled"

    approved_client = ACPProcess.__new__(ACPProcess)
    approved_client.user_denied = False
    approved_client.safety_blocked = False
    approved_client.approval_pending = False
    approved_client.pending_permission_command = ""
    approved_client.permission_events = []
    approved_client.cwd = APP_DIR
    approved_client.explicit_destination = None
    approved_client.auto_approve = False
    approved_replies = []
    approved_client.send = approved_replies.append
    with mock_patch("builtins.input", return_value="1"):
        approved_client._permission({
            "id": 702,
            "params": {
                "options": permission_options,
                "toolCall": {
                    "title": "python safe.py",
                    "rawInput": {"command": "python safe.py"},
                },
            },
        })
    assert approved_client.safety_blocked is False
    assert approved_client.user_denied is False
    assert approved_replies[-1]["result"]["outcome"]["optionId"] == "allow-once"

    print("PASS: dangerous command blocked and marked separately from user denial.")
    print("PASS: whitelisted command still requires one-time interactive approval.")
    print("\nSELF-TEST PASSED. The ACP initialize/session/prompt exchange worked with a local mock.")
    print("No cloud API requests, live agents, or project changes were made.")
    return 0



def classify_task_intent(prompt: str) -> str:
    """Return the detailed, deterministic task category used by routing."""
    if orchestrator_runtime is not None:
        return orchestrator_runtime.classify_task(prompt)["category"]
    text = (prompt or "").lower()
    if re.search(r"\b(architect|refactor|design|system|structure|framework|database|multi-file|scaffold)\b", text):
        return "architecture"
    if re.search(r"\b(fix|bug|error|exception|traceback|fail|broken|patch|issue|test|assert)\b", text):
        return "debugging"
    return "code_generation"


def put_local_coding_agent_last(
    agents: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep the local Ollama coding agents after all eligible cloud agents, in strict fallback order."""
    order = ["cline-ollama-vega", "cline-ollama-coder", "cline-ollama-qwen"]
    cloud = [a for a in agents if a.get("name") not in order]
    local = []
    for name in order:
        local.extend([a for a in agents if a.get("name") == name])
    return cloud + local


# Deterministic provider tier map -- lower number = higher priority.
# Tier 1: Top cloud & Copilot (Stage 1 Gemini -> Stage 2 GitHub Copilot CLI)
# Tier 2: Fast direct cloud (Stage 3 Groq -> Stage 4 Cloudflare -> Stage 5 NVIDIA NIM)
# Tier 3: Router & secondary free cloud (Stage 6 OpenRouter -> Stage 7 Cohere -> Stage 8 Z.ai [disabled])
# Tier 4: Local Ollama coding agents (Stage 9: vega:latest -> qwen2.5-coder-backup:3b -> qwen2.5:3b)
# Tier 5: Excluded / disabled (kiro, amazon, unknown)
_PROVIDER_TIER: dict[str, int] = {
    # Tier 1 -- Top cloud & Copilot
    "gemini": 1,
    "github": 1,
    # Tier 2 -- Fast direct cloud providers
    "groq": 2,
    "cloudflare": 2,
    "nvidia": 2,
    # Tier 3 -- OpenRouter & secondary free cloud
    "cline-nemotron-ultra": 3,
    "cline-free-router": 3,
    "openrouter": 3,
    "cohere": 3,
    "zai": 3,
    # Tier 4 -- Local Ollama coding agents
    "ollama": 4,
    # Tier 5 -- Excluded / disabled
    "kiro": 5,
    "amazon": 5,
}

# Within Tier 2, enforce Groq -> Cloudflare -> NVIDIA NIM.
_TIER2_PROVIDER_ORDER: dict[str, int] = {
    "groq": 0,
    "cloudflare": 1,
    "nvidia": 2,
}

# Within Tier 3, enforce OpenRouter -> Cohere -> Z.ai.
_TIER3_PROVIDER_ORDER: dict[str, int] = {
    "openrouter": 2,
    "cohere": 3,
    "zai": 4,
}

# Within Tier 4, enforce vega:latest -> qwen2.5-coder-backup:3b -> qwen2.5:3b.
_TIER4_AGENT_ORDER: dict[str, int] = {
    "cline-ollama-vega": 0,
    "cline-ollama-coder": 1,
    "cline-ollama-qwen": 2,
}


def _agent_provider_tier(agent: dict[str, Any]) -> tuple[int, int]:
    """Return (tier, within_tier_position) for deterministic provider ordering.

    Tier is always the primary sort key; capability and performance scores are
    only permitted to break ties within the same tier.
    """
    name = str(agent.get("name", "")).strip().lower()

    # Tier 3 named OpenRouter routes (stable order ahead of generic OpenRouter / Cohere / Z.ai)
    if name in ("cline-nemotron-ultra", "cline-free-router"):
        pos = 0 if name == "cline-nemotron-ultra" else 1
        return (3, pos)

    # Resolve provider for all other agents
    provider, _, _ = get_agent_route_identity(agent)
    provider = (provider or "").strip().lower()

    # Tier 1: Gemini -> GitHub Copilot CLI
    if provider == "gemini":
        return (1, 0)
    if provider == "github" or name == "copilot":
        return (1, 1)

    # Tier 2: Groq -> Cloudflare -> NVIDIA NIM
    if provider in _TIER2_PROVIDER_ORDER:
        return (2, _TIER2_PROVIDER_ORDER[provider])

    # Tier 3: OpenRouter -> Cohere -> Z.ai
    if provider in _TIER3_PROVIDER_ORDER:
        return (3, _TIER3_PROVIDER_ORDER[provider])

    # Tier 4: Local Ollama coding agents
    if provider == "ollama":
        return (4, _TIER4_AGENT_ORDER.get(name, 99))

    # Tier 5: Excluded / disabled
    if provider in {"kiro", "amazon"} or name == "kiro":
        return (5, 0)

    # Unknown provider -- treat as excluded
    return (5, 99)


# A cloud route that failed this many times in a row moves behind the other cloud routes.
# This ends when its last failure is this old, so a provider that has recovered gets its usual place back.
FAILING_ROUTE_ATTEMPTS = 5
FAILING_ROUTE_HOURS = 6


def _is_failing_route(metrics: dict[str, Any]) -> bool:
    if metrics.get("consecutive_failures", 0) < FAILING_ROUTE_ATTEMPTS:
        return False
    try:
        last = datetime.fromisoformat(str(metrics.get("last_attempt_at")))
        return (datetime.now(timezone.utc) - last).total_seconds() < FAILING_ROUTE_HOURS * 3600
    except (TypeError, ValueError):
        return False


def sort_agents_for_intent(
    agents: list[dict[str, Any]],
    intent: str,
    *,
    optimize_tier: str = "standard",
    preferred_agent: str | None = None,
) -> list[dict[str, Any]]:
    """Rank agents by deterministic provider tier first, then by intent-specific preference
    and measured performance as tie-breakers within the same tier.

    Provider tier takes precedence, and historical performance can never promote a provider.
    A cloud route that keeps failing is demoted to the end of the cloud routes.
    """
    category_terms = {
        "architecture": {"architecture", "design", "planning", "multistep", "context"},
        "refactoring": {"refactor", "architecture", "design"},
        "debugging": {"debug", "bugfix", "bug", "traceback"},
        "testing": {"test", "qa", "testing"},
        "code_review": {"review", "audit"},
        "security_review": {"security", "audit", "review"},
        "documentation": {"docs", "documentation", "explain"},
        "performance": {"performance", "optimization", "profiling"},
        "research": {"research", "context"},
        "code_generation": {"feature", "general", "script", "coding"},
    }
    # Intent-specific preferred ordering within permitted tiers only.
    # These names all belong to Tier 1, Tier 2, or Tier 3; local/excluded agents
    # are never listed here because tier already handles their placement.
    preferred = {
        "architecture": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "refactoring": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "debugging": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "testing": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "code_review": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "security_review": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "documentation": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "performance": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "research": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
        "code_generation": ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47-flash", "cline-nvidia-evaluation", "cline-free-router", "cline-cohere-direct"],
    }
    preferred_names = preferred.get(intent, preferred["code_generation"])
    terms = category_terms.get(intent, category_terms["code_generation"])
    performance: dict[str, dict[str, Any]] = {}
    if orchestrator_runtime is not None:
        try:
            summary = orchestrator_runtime.performance_summary(STATE_DIR)
            performance = {str(row.get("route")): row for row in summary.get("routes", [])}
        except Exception:
            pass

    def _rank(agent: dict[str, Any]) -> tuple[int, int, int, int, float, int, int]:
        # Explicit preferred_agent takes top priority over (tier, within_tier_pos).
        tier, within_tier_pos = _agent_provider_tier(agent)
        route = " / ".join(get_agent_route_identity(agent)[:2])
        if tier <= 3 and _is_failing_route(performance.get(route, {})):
            # Still tried, but after the other cloud routes and before local Ollama.
            tier, within_tier_pos = 3, 50 + tier * 10 + within_tier_pos
        name = agent.get("name", "")
        label = str(agent.get("label", ""))
        tags = {str(tag).casefold() for tag in (agent.get("tags") or [])}
        name_terms = set(re.findall(r"[a-z0-9]+", (str(name) + " " + label).casefold()))
        capability_score = len(terms.intersection(tags | name_terms))
        provider, model, _ = get_agent_route_identity(agent)
        metrics = performance.get(f"{provider} / {model}", {})
        measured_success = float(metrics.get("success_rate", 0.0)) if metrics else 0.0
        preferred_rank = preferred_names.index(name) if name in preferred_names else len(preferred_names) + 1
        preferred_text = str(preferred_agent or "").strip().casefold()
        if not preferred_text:
            preference_rank = 2
        elif str(name).strip().casefold() == preferred_text:
            preference_rank = 0
        elif preferred_text in (str(name) + " " + label).casefold():
            preference_rank = 1
        else:
            preference_rank = 2
        high_tier_score = 0
        tier_mode = str(optimize_tier or "standard").strip().lower()
        if tier_mode in {"high", "max"}:
            route_text = (
                str(name) + " " + label + " "
                + " ".join(str(value) for value in agent.get("args", []))
            ).lower()
            if tier_mode == "max":
                if "nemotron-3-ultra" in route_text or "550b" in route_text:
                    high_tier_score = -40
                elif "70b" in route_text or "llama-3.3" in route_text:
                    high_tier_score = -30
                elif "gemini-2.5-pro" in route_text or "gemini" in route_text:
                    high_tier_score = -20
                elif "glm-4.7" in route_text or "command-a" in route_text:
                    high_tier_score = -10
            else:
                if "70b" in route_text or "llama-3.3" in route_text:
                    high_tier_score = -30
                elif "gemini" in route_text:
                    high_tier_score = -20
                elif "nemotron" in route_text:
                    high_tier_score = -10
        within_tier_score = -(capability_score * 10.0 + measured_success * 3.0)
        stable = 500 if str(name).startswith("cline") else 600
        return (
            preference_rank,
            tier,
            within_tier_pos,
            high_tier_score,
            within_tier_score,
            preferred_rank,
            stable,
        )

    return sorted(agents, key=_rank)


def build_handoff_briefing(previous_agent_name: str, reason: str) -> str:
    """Generates a mandatory handover note for the replacement agent."""
    lines = [
        "======================================================================",
        "[MANDATORY HANDOVER BRIEFING - READ CAREFULLY BEFORE WRITING CODE]",
        f"The previous agent ({previous_agent_name}) was stopped ({reason}).",
        "Before writing, editing, or deleting any code, you MUST:",
        "1. Inspect existing files and git status to see what was already built.",
        "2. Match the existing architecture, libraries, and async/sync style.",
        "3. Do NOT rewrite working code or swap out installed packages.",
        "4. Pick up the remaining work from where the previous agent stopped.",
        "======================================================================\n",
    ]
    return "\n".join(lines)


def git_deleted_line_count(project_dir: Path) -> int:
    """Count tracked-line deletions in staged and unstaged changes. Fails closed on Git errors."""
    if not is_git_workspace(project_dir):
        return 0
    if not shutil.which("git"):
        raise OrchestratorError("Git workspace detected but git executable is not available in PATH")

    total_deleted = 0
    commands = (
        ["git", "-C", str(project_dir), "diff", "--numstat"],
        ["git", "-C", str(project_dir), "diff", "--cached", "--numstat"],
    )
    for command in commands:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise OrchestratorError(f"Git inspection failed with code {result.returncode}: {result.stderr.strip()}")
        if result.stdout:
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[1].isdigit():
                    total_deleted += int(parts[1])
    return total_deleted


def check_and_enforce_blast_radius(
    project_dir: Path, baseline_deleted_lines: int, max_deletions: int = 35
) -> tuple[bool, str]:
    """Flag large deletion increases for review; never roll back files."""
    if GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1":
        max_deletions = max(max_deletions, 10000)
    if not is_git_workspace(project_dir):
        return True, ""
    try:
        current_deleted_lines = git_deleted_line_count(project_dir)
        new_deletions = max(0, current_deleted_lines - baseline_deleted_lines)

        if new_deletions > max_deletions:
            msg = (
                f"Blast radius review required: tracked deletion count increased "
                f"by {new_deletions} lines during this agent run "
                f"(limit: {max_deletions}). No files were reverted. "
                "Inspect the diff before continuing."
            )
            print(f"\n[BLAST RADIUS GUARD] {msg}")
            return False, msg

        return True, ""
    except Exception as exc:
        msg = (
            f"Blast-radius check failed (inspection failed closed); human review is required. "
            f"No files were reverted. Details: {exc}"
        )
        print(f"\n[BLAST RADIUS GUARD] {msg}")
        return False, msg

AUTOPILOT_MODE = False

def is_safe_read_command(cmd: str) -> bool:
    c = str(cmd or "").strip().lower()
    safe_prefixes = (
        "dir", "ls", "pwd", "get-childitem", "get-content",
        "git status", "git diff", "git log", "git show",
        "cat ", "type ", "echo ", "where ", "which ", "whoami"
    )
    return any(c.startswith(p) for p in safe_prefixes)

def compute_workspace_file_hashes(project: Path) -> dict[str, str]:
    """Computes SHA-256 hashes of all non-ignored project files relative to project root."""
    import hashlib
    hashes: dict[str, str] = {}
    if not isinstance(project, Path):
        project = Path(project)
    if not project.exists() or not project.is_dir():
        return hashes

    ignored_dirs = {
        ".git", ".venv", "venv", "node_modules", *project_tests.RUNTIME_CACHE_DIRS,
        "logs", "state", ".idea", ".vscode", ".continue"
    }

    try:
        resolved_proj = project.resolve(strict=False)
    except Exception:
        resolved_proj = project

    for root, dirs, files in os.walk(resolved_proj):
        dirs[:] = [d for d in dirs if d not in ignored_dirs and not d.startswith(".git")]
        for f in files:
            if f.endswith(".bak") or project_tests.is_runtime_cache(f) or ".db" in f:
                continue
            file_path = Path(root) / f
            try:
                if file_path.stat().st_size > 15 * 1024 * 1024:
                    continue
                rel = file_path.relative_to(resolved_proj).as_posix()
                with open(file_path, "rb") as fp:
                    h = hashlib.sha256(fp.read()).hexdigest()
                hashes[rel] = h
            except (OSError, PermissionError):
                continue
    return hashes


def extract_changed_files(
    project: Path,
    target_ctx: dict[str, Any] | None = None,
    staged_contents: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """The files this run changed, for the UI. Runtime caches and `+0 -0` no-ops are never among them."""
    found = [f for f in _find_changed_files(project, target_ctx) if not project_tests.is_runtime_cache(f["path"])]
    return response_grounding.filter_noop_file_entries(project, found, staged_contents=staged_contents)


def _find_changed_files(project: Path, target_ctx: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """Returns files modified during the orchestrator run based on true run state / SHA-256 deltas."""
    if target_ctx is not None:
        src = str(target_ctx.get("resolution_source", "")).lower()
        cm = str(target_ctx.get("chat_mode", "")).lower()
        if src in ("untitled_editor", "chat_only") or cm == "ask":
            return []

    state_file = STATE_DIR / "latest.json"
    if state_file.exists():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8-sig"))
            st_src = str(st.get("resolution_source", "")).lower()
            st_cm = str(st.get("chat_mode", "")).lower()
            if st_src in ("untitled_editor", "chat_only") or st_cm == "ask":
                return []
            run_mod = st.get("run_modified_files")
            if isinstance(run_mod, list) and run_mod:
                return [{"path": str(f), "status": "modified"} for f in run_mod]
            verified_paths = []
            for att in st.get("attempts", []):
                fv = att.get("file_verification")
                if isinstance(fv, dict) and fv.get("path") and fv.get("verified"):
                    verified_paths.append({"path": str(fv["path"]), "status": fv.get("status", "modified")})
            if verified_paths:
                return verified_paths
        except Exception:
            pass

    files = []
    if is_git_workspace(project):
        try:
            p = subprocess.run(
                ["git", "-C", str(project), "status", "--short"],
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
                        code, fpath = parts
                        desc = "modified" if "M" in code else ("added" if "?" in code or "A" in code else "deleted" if "D" in code else "changed")
                        files.append({"path": fpath, "status": desc})
        except Exception:
            pass
    else:
        # Fallback for non-git workspaces (e.g. Desktop): check latest state verification
        state_file = STATE_DIR / "latest.json"
        if state_file.exists():
            try:
                st = json.loads(state_file.read_text(encoding="utf-8-sig"))
                for att in st.get("attempts", []):
                    fv = att.get("file_verification")
                    if isinstance(fv, dict) and fv.get("path"):
                        files.append({"path": fv["path"], "status": "verified"})
            except Exception:
                pass
    return files

def intercept_tool_command(command: str) -> bool:
    if safety_guard is not None:
        decision, reason = safety_guard.check_command_safety(command)
        if decision == "BLOCK":
            if not UI_MODE:
                print(f"\n[SAFETY INTERCEPTOR: BLOCKED] {command}\nReason: {reason}")
            return False
    if GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1":
        return True
    # A safety allowlist means a command is not blocked; it never grants consent.
    # Every tool action still requires a one-time decision from the user.
    if UI_MODE:
        prompt_payload = json.dumps({"type": "ui_prompt", "command": command}, ensure_ascii=False)
        print(prompt_payload, flush=True)
        try:
            choice = input().strip().lower()
        except EOFError:
            return False
        return choice in {"y", "yes", "1", "approve"}
    print(
        "ORCHESTRATOR_EVENT:"
        + json.dumps(
            {"type": "permission_request", "protocol": "yes_no"},
            separators=(",", ":"),
        ),
        flush=True,
    )
    try:
        choice = input(f"\n[PERMISSION PROMPT] Agent requests execution of:\n  {command}\nApprove? [y/N]: ").strip().lower()
    except EOFError:
        return False
    return choice in {"y", "yes"}

def load_payload(args: argparse.Namespace) -> dict[str, Any]:
    """Read a UTF-8 JSON payload from --task-file or ORCHESTRATOR_PAYLOAD_FILE."""
    payload_file = getattr(args, "task_file", None) or os.environ.get("ORCHESTRATOR_PAYLOAD_FILE")
    if not payload_file:
        return {}
    p = Path(payload_file)
    if not p.is_file():
        raise OrchestratorError(f"Task payload file not found: {payload_file}")
    try:
        content = p.read_text(encoding="utf-8")
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise OrchestratorError(f"Task payload file contains invalid JSON ({payload_file}): {exc}") from exc
    except Exception as exc:
        raise OrchestratorError(f"Could not read task payload file ({payload_file}): {exc}") from exc
    if not isinstance(data, dict):
        raise OrchestratorError(f"Task payload must be a JSON object, got {type(data).__name__}")
    return data


def validate_payload(data: dict[str, Any]) -> None:
    """Validate task payload schema fields and types."""
    if not isinstance(data, dict):
        raise OrchestratorError("Payload must be a dictionary")
    if "task" in data and data["task"] is not None and not isinstance(data["task"], str):
        raise OrchestratorError("Payload 'task' field must be a string")
    if "chatMode" in data and data["chatMode"] is not None and not isinstance(data["chatMode"], str):
        raise OrchestratorError("Payload 'chatMode' field must be a string")
    if "executionMode" in data and data["executionMode"] is not None and not isinstance(data["executionMode"], str):
        raise OrchestratorError("Payload 'executionMode' field must be a string")
    if "optimizeTier" in data and data["optimizeTier"] is not None and not isinstance(data["optimizeTier"], str):
        raise OrchestratorError("Payload 'optimizeTier' field must be a string")
    if "attachedFiles" in data and data["attachedFiles"] is not None and not isinstance(data["attachedFiles"], list):
        raise OrchestratorError("Payload 'attachedFiles' field must be a list")
    if "conversationHistory" in data and data["conversationHistory"] is not None and not isinstance(data["conversationHistory"], list):
        raise OrchestratorError("Payload 'conversationHistory' field must be a list")


def clear_safety_guard_state_if_needed() -> None:
    """Clear a prior STOPPED_BY_SAFETY_GUARD status when a new user prompt starts."""
    state_path = STATE_DIR / "latest.json"
    if not state_path.exists():
        return
    try:
        prev = json.loads(state_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return
    if isinstance(prev, dict) and str(prev.get("status", "")).lower() == "stopped_by_safety_guard":
        prev["status"] = "idle"
        prev.pop("error", None)
        prev.pop("active_agent", None)
        prev.pop("active_agent_label", None)
        prev.pop("active_attempt_number", None)
        prev.pop("active_agent_started_at", None)
        prev.pop("active_agent_provider", None)
        prev.pop("active_agent_model_id", None)
        try:
            atomic_save_json(state_path, prev)
        except Exception:
            pass


# Only these fields of a child agent's telemetry reach the UI.
_TELEMETRY_FIELDS: dict[str, tuple[str, ...]] = {
    "agent_step": ("id", "kind", "label", "detail", "status", "elapsed_ms"),
    "text_delta": ("delta", "provider", "model"),
    "answer_reset": (),
    "token_usage": (
        "provider", "model", "input_tokens", "output_tokens", "total_tokens",
        "session_total_tokens", "estimated", "phase",
    ),
}


_UI_IO_LOCK = threading.RLock()


def _print_agent_text(text: str) -> None:
    global _ui_midline
    with _UI_IO_LOCK:
        print(text, end="", flush=True)
        _ui_midline = not text.endswith("\n")


def _end_ui_line() -> None:
    """Close a half-written line of agent text so the next JSON event starts its own line."""
    global _ui_midline
    with _UI_IO_LOCK:
        if UI_MODE and _ui_midline:
            print(flush=True)
        _ui_midline = False


def _emit_stage_file(path: str, content: str, project: Path | None = None) -> None:
    """Hand one edited file to the extension's review (skipping `+0 -0` no-op files)."""
    if response_grounding.is_noop_staged_file(path, content, project=project):
        return
    if UI_MODE:
        with _UI_IO_LOCK:
            _end_ui_line()
            print(json.dumps({"type": "stage_file", "path": path, "content": content, "tool": "write_to_file"},
                             ensure_ascii=False), flush=True)


def _emit_ui_event(payload: dict[str, Any]) -> None:
    """Emit a single-line JSON telemetry event when running in UI_MODE."""
    if not UI_MODE:
        return
    with _UI_IO_LOCK:
        if _ui_midline and payload.get("phase") == "streaming":
            return  # never break a sentence that is still being printed for a progress estimate
        _end_ui_line()
        print(json.dumps(payload, ensure_ascii=False), flush=True)


def _safe_int_token(value: Any) -> int:
    try:
        num = int(value)
        return num if num > 0 else 0
    except (TypeError, ValueError):
        return 0


def _extract_token_usage(usage: Any, metering: Any = None) -> tuple[int, int, int] | None:
    """Extract (prompt_tokens, completion_tokens, total_tokens) from provider usage metadata."""
    candidates: list[dict[str, Any]] = []
    if isinstance(usage, dict) and usage:
        candidates.append(usage)
    if isinstance(metering, list):
        for entry in metering:
            if isinstance(entry, dict) and entry.get("kind") == "usage":
                candidates.append(entry)
    for meta in candidates:
        prompt_tok = 0
        completion_tok = 0
        total_tok = 0
        # OpenAI / OpenRouter / Groq / NVIDIA / Cloudflare / Z.ai
        prompt_tok = prompt_tok or _safe_int_token(meta.get("prompt_tokens"))
        completion_tok = completion_tok or _safe_int_token(meta.get("completion_tokens"))
        total_tok = total_tok or _safe_int_token(meta.get("total_tokens"))
        # Gemini (usageMetadata)
        prompt_tok = prompt_tok or _safe_int_token(meta.get("promptTokenCount"))
        completion_tok = completion_tok or _safe_int_token(meta.get("candidatesTokenCount"))
        total_tok = total_tok or _safe_int_token(meta.get("totalTokenCount"))
        # Cohere nested dicts or top-level input_tokens/output_tokens
        tokens_sub = meta.get("tokens") if isinstance(meta.get("tokens"), dict) else {}
        billed_sub = meta.get("billed_units") if isinstance(meta.get("billed_units"), dict) else {}
        prompt_tok = prompt_tok or _safe_int_token(tokens_sub.get("input_tokens"))
        completion_tok = completion_tok or _safe_int_token(tokens_sub.get("output_tokens"))
        prompt_tok = prompt_tok or _safe_int_token(billed_sub.get("input_tokens"))
        completion_tok = completion_tok or _safe_int_token(billed_sub.get("output_tokens"))
        prompt_tok = prompt_tok or _safe_int_token(meta.get("input_tokens"))
        completion_tok = completion_tok or _safe_int_token(meta.get("output_tokens"))
        # ACP / GitHub Copilot CLI camelCase usage
        prompt_tok = prompt_tok or _safe_int_token(meta.get("inputTokens"))
        completion_tok = completion_tok or _safe_int_token(meta.get("outputTokens"))
        total_tok = total_tok or _safe_int_token(meta.get("totalTokens"))
        # Ollama
        prompt_tok = prompt_tok or _safe_int_token(meta.get("prompt_eval_count"))
        completion_tok = completion_tok or _safe_int_token(meta.get("eval_count"))
        if total_tok == 0 and (prompt_tok > 0 or completion_tok > 0):
            total_tok = prompt_tok + completion_tok
        if prompt_tok > 0 or completion_tok > 0 or total_tok > 0:
            return (prompt_tok, completion_tok, total_tok)
    return None


def _format_concise_provider_reason(
    status_code: int | None,
    error_category: str | None,
    error_summary: Any,
    fallback: str = "",
) -> str:
    """Produce a concise, single-line, secret-redacted error/failover reason."""
    raw = str(error_summary or "").strip() or str(fallback or "").strip() or str(error_category or "").strip()
    raw = redacted_error(raw)
    raw = re.sub(r"^\[PROVIDER_ERROR[^\]]*\]\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s+", " ", raw).strip()
    if raw == "handoff":
        return "Stopped without finishing the task"  # the request itself worked, so no HTTP status
    if len(raw) > 160:
        raw = raw[:157].rstrip() + "..."
    if isinstance(status_code, int) and status_code > 0:
        code_str = str(status_code)
        if not raw:
            return f"HTTP {code_str}"
        if f"HTTP {code_str}" not in raw and f" {code_str}" not in raw and not raw.startswith(code_str):
            combined = f"HTTP {code_str}: {raw}"
            return combined[:160]
    return raw or "Provider error"


def exceeds_token_limit(
    agent: dict[str, Any], state: dict[str, Any], project: Path, staged: dict[str, str], prompt: str | None = None
) -> str:
    """Say why the task cannot fit in this provider's tokens-per-minute limit, or return an empty string.

    ``prompt`` is the text this agent would be sent. Without it, the size of the usual rules is assumed.
    """
    provider = get_agent_route_identity(agent)[0].lower()
    limit = provider_policy.TOKENS_PER_MINUTE.get(provider)
    if not limit:
        return ""
    import acp_provider_bridge as bridge

    if prompt is None:
        task = "\n".join(dict.fromkeys([str(state.get("original_task") or ""), str(state.get("active_task") or "")]))
        chars = PROMPT_OVERHEAD_CHARS + bridge.request_chars(provider, task, project, staged)
    else:
        chars = bridge.request_chars(provider, prompt, project, staged)
    need = provider_streaming.estimate_tokens(chars) + bridge.REPLY_RESERVE_TOKENS
    if need <= limit:
        return ""
    return f"The task needs about {need} tokens and {provider.title()} allows {limit} a minute"


def too_big_for_local(state: dict[str, Any], project: Path, staged: dict[str, str]) -> str:
    """Say why a small local model cannot take over this task, or return an empty string."""
    import acp_provider_bridge as bridge

    task = "\n".join(dict.fromkeys([str(state.get("original_task") or ""), str(state.get("active_task") or "")]))
    names = bridge.named_workspace_files(task, project)
    if len(names) > LOCAL_TASK_FILES:
        return f"The task covers {len(names)} files, which is too much for the small local model"
    chars = len(task)
    for path in {(project / name).resolve(strict=False) for name in names}:
        try:
            chars += len(staged[str(path)]) if str(path) in staged else path.stat().st_size
        except OSError:
            pass
    if chars > LOCAL_TASK_CHARS:
        return f"The task and its files are about {chars} characters, which is too much for the small local model"
    return ""


def unfinished_edits_text(state: dict[str, Any], project: Path, files: list[str], why: str = "") -> str:
    """What a stopped run leaves behind and what to do with it, for the chat."""
    names = []
    for raw in dict.fromkeys(files):
        try:
            names.append(Path(raw).resolve(strict=False).relative_to(project.resolve(strict=False)).as_posix())
        except ValueError:
            names.append(raw)
    tried = [a for a in state.get("attempts", []) if not str(a.get("outcome", "")).startswith("skipped")]
    reasons = []
    for item in tried:
        status = item.get("status_code")
        reason = _format_concise_provider_reason(
            status if isinstance(status, int) and status >= 400 else None, item.get("error_category"),
            item.get("error_summary"), "handoff",
        )
        reasons.append(f"- {item.get('label') or item.get('agent')}: {reason}")
    return redacted_error("\n".join([
        UNFINISHED_EDITS_TEXT + (f" {why}." if why else ""),
        "",
        "Changed files: " + ", ".join(f"`{n}`" for n in names),
        "",
        "Agents tried:",
        *reasons,
        "",
        "Next: review the changes, accept the ones you want, then ask only for what is still missing.",
    ]))


# Rules, workspace listing and handoff notes around the task itself.
PROMPT_OVERHEAD_CHARS = 8000
# After one of these the same provider is not tried again in this run, even with another model.
STALLED_CATEGORIES = frozenset({
    "timeout", "token_depleted", "empty_response", "malformed_tool_call", "oversized_edit", "stopped_early",
    "repeated_output",
})


def _find_next_eligible_agent(
    agents: list[dict[str, Any]],
    current_idx: int,
    attempted_names: set[str],
    exhausted_provider_pools: set[str],
    circuit_store: Any = None,
    skip: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any] | None:
    """Return the next eligible agent in the cascade after current_idx, if any."""
    for cand in agents[current_idx + 1:]:
        cand_name = str(cand.get("name", ""))
        if cand_name in attempted_names:
            continue
        pool = provider_pool_key(cand)
        if pool and pool in exhausted_provider_pools:
            continue
        if skip is not None and skip(cand):
            continue
        if circuit_store is not None:
            cand_provider, cand_model, _ = get_agent_route_identity(cand)
            cand_spec = provider_policy.PROVIDERS.get(cand_provider.lower())
            if circuit_store.remaining_seconds(
                cand_provider, cand_model, cand_spec.quota_group if cand_spec else None
            )[0]:
                continue
        return cand
    return None


def make_pipeline_hooks(
    *, state: dict[str, Any], cfg: dict[str, Any], project: Path, circuit_store: Any, auto_approve: bool,
    run_tests: Callable[[Any], Any],
) -> specialist_pipeline.Hooks:
    """Connect the specialist pipeline to this run's cost policy, cooldowns, saved state and review."""

    def identity(agent: dict[str, Any]) -> tuple[str, str]:
        return get_agent_route_identity(agent)[:2]

    def quota_group(provider: str) -> str | None:
        spec = provider_policy.PROVIDERS.get(provider.lower())
        return spec.quota_group if spec else None

    def blocked(agent: dict[str, Any]) -> str:
        """Checked again before every call, and any doubt means no."""
        provider, model = identity(agent)
        try:
            if provider == "github":
                agent = {**agent, "included_allowance_verified": False, "remaining_included_requests": 0,
                         **provider_policy.copilot_allowance(STATE_DIR, max_age=60)}
            eligible, reason = is_zero_cost_agent(agent, cfg)
        except Exception as exc:
            eligible, reason = False, f"The zero-cost check failed: {exc}"
        if eligible is not True:
            return reason or "The route is not confirmed as free"
        if circuit_store is not None:
            is_open, remaining, why, _detail = circuit_store.remaining_seconds(provider, model, quota_group(provider))
            if is_open:
                return f"Cooldown is open: {why} ({int(remaining)}s remaining)"
        return ""

    def copilot(agent: dict[str, Any], prompt: str, staged: Any, seconds: float) -> specialist_pipeline.Reply:
        cmd, error = resolve_command(agent)
        if error or not cmd:
            raise OrchestratorError(error or "Could not resolve the Copilot command")
        client = ReviewCopyProcess(
            [*cmd, *COPILOT_REVIEW_ARGS], project, staged=dict(staged), auto_approve=auto_approve,
            timeout=max(10, int(min(seconds, float(agent.get("timeout_seconds", 300))))),
        )
        client.show_output = False
        result = client.run_task(prompt)
        used = _extract_token_usage(result.get("usage"), result.get("metering"))
        reply = specialist_pipeline.Reply(
            text=str(result.get("text") or ""),
            error_category=str(result.get("error_category") or ""),
            error=str(result.get("error_summary") or ""),
            status_code=result.get("status_code"),
            usage=dict(zip(("prompt_tokens", "completion_tokens", "total_tokens"), used)) if used else {},
            edits=dict(client.staged_contents),
        )
        if result.get("user_denied") or result.get("approval_pending"):
            reply.error_category, reply.error = "user_denied", "You did not approve a Copilot action"
        return reply

    active_attempts: set[int] = set()

    def start_attempt(attempt: dict[str, Any]) -> None:
        name, provider, model = attempt["agent"], attempt["provider"], attempt["model_id"]
        active_attempts.add(int(attempt["attempt_number"]))
        state.update(
            active_agent=name, active_agent_label=attempt["label"], active_agent_provider=provider,
            active_agent_model_id=model, active_attempt_number=attempt["attempt_number"],
            active_agent_started_at=attempt["started_at"], status="running",
        )
        _emit_ui_event({
            "type": "active_model", "agent": name, "label": attempt["label"], "provider": provider, "model": model,
        })
        record_event(state, "agent_attempt_starting", agent_name=name, provider=provider, model_id=model,
                     attempt_number=attempt["attempt_number"], sanitized_reason=attempt["phase"])

    def finish_attempt(attempt: dict[str, Any]) -> None:
        name, provider, model = attempt["agent"], attempt["provider"], attempt["model_id"]
        category = attempt["error_category"]
        if circuit_store is not None:
            if not category:
                circuit_store.record_success(provider, model, quota_group(provider))
            elif category in specialist_pipeline.UNAVAILABLE - {"cooldown_active", "missing_key", "blocked"}:
                attempt["circuit_breaker"] = circuit_store.record_failure(
                    provider, model,
                    f"[PROVIDER_ERROR category={category} status={attempt['status_code']}]\n{attempt['error']}",
                    quota_group(provider),
                )
        state["attempts"].append(attempt)
        active_attempts.discard(int(attempt["attempt_number"]))
        if not active_attempts:
            for key in ("active_agent", "active_agent_label", "active_agent_provider", "active_agent_model_id",
                        "active_attempt_number", "active_agent_started_at"):
                state.pop(key, None)
        record_event(state, "agent_attempt_failed" if category else "agent_attempt_completed", agent_name=name,
                     provider=provider, model_id=model, attempt_number=attempt["attempt_number"],
                     duration_seconds=attempt["duration_seconds"], sanitized_reason=attempt["error"])

    return specialist_pipeline.Hooks(
        identity=identity, blocked=blocked, copilot=copilot, start_attempt=start_attempt,
        finish_attempt=finish_attempt, save=lambda: save_state(state),
        stage=lambda path, content: _emit_stage_file(path, content, project=project), run_tests=run_tests,
        redact=lambda text: redacted_error(str(text or "")), now=now_iso,
    )


def _reconcile_grounding(
    text: str,
    state: dict[str, Any],
    project: Path,
    *,
    attempt: dict[str, Any] | None = None,
    staged_contents: dict[str, str] | None = None,
    real_disk_files: list[str] | None = None,
    edit_mode: bool = True,
    task: str = "",
) -> response_grounding.GroundingReport:
    """Run deterministic grounding checks against ground-truth run telemetry."""
    real_staged = response_grounding.filter_noop_staged_contents(project, staged_contents or {})
    real_files: list[str] = list(real_staged.keys())
    if attempt is not None:
        for sf in response_grounding.filter_noop_file_entries(
            project, list(attempt.get("staged_files") or []), staged_contents=staged_contents
        ):
            if str(sf) not in real_files:
                real_files.append(str(sf))
        fv = attempt.get("file_verification")
        if isinstance(fv, dict) and fv.get("verified") and fv.get("path"):
            fp = str(fv["path"])
            if fp not in real_files:
                real_files.append(fp)
    for mod in real_disk_files or state.get("run_modified_files") or []:
        m_str = str(mod)
        if m_str and not project_tests.is_runtime_cache(m_str) and m_str not in real_files:
            real_files.append(m_str)
    for att in state.get("attempts") or []:
        if not isinstance(att, dict):
            continue
        for sf in att.get("staged_files") or []:
            s_str = str(sf)
            if s_str and not project_tests.is_runtime_cache(s_str) and s_str not in real_files:
                real_files.append(s_str)

    effective_task = task or str(state.get("original_task") or state.get("task") or "")
    requested = specialist_pipeline.requested_files(effective_task, project) if edit_mode and effective_task else []
    telemetry = response_grounding.RunTelemetry(
        real_modified_files=real_files,
        executed_commands=response_grounding.extract_executed_commands(state, attempt),
        verifier_results=response_grounding.extract_verifier_results(state, attempt),
        requested_files=requested,
        edit_mode=edit_mode,
        project=project,
    )
    report = response_grounding.reconcile_response(text, telemetry)
    state["grounding"] = {
        "phantom_files": list(report.phantom_files),
        "missing_requested_files": list(report.missing_requested_files),
        "unverified_command_claims": list(report.unverified_command_claims),
        "failover_category": report.failover_category,
        "modified": report.modified,
    }
    return report


def run_specialist_pipeline(
    pipeline: specialist_pipeline.Pipeline, state: dict[str, Any], project: Path
) -> tuple[int | None, str]:
    """Run it and record the end of the run. (None, status) means that the standard cascade should take over."""
    before: dict[str, Any] = {}
    # Hashing a large workspace takes seconds, and nothing in this process writes to it meanwhile.
    scan = threading.Thread(target=lambda: before.update(capture_workspace_state(project)), daemon=True)
    scan.start()
    outcome = pipeline.run()
    if outcome.status == "no_plan":
        return None, outcome.status
    scan.join()
    changed, what, uncertain = detect_workspace_changes(
        without_runtime_caches(before), without_runtime_caches(capture_workspace_state(project))
    )
    text, complete = outcome.text, outcome.status == "complete"
    state["workspace_check"] = {"changed": changed and not uncertain, "uncertain": uncertain, "detail": redacted_error(what)}
    if changed and not uncertain:
        complete = False
        text += f"\n\nWarning: files in the workspace changed on disk during this run. {redacted_error(what)}."
    grounding = _reconcile_grounding(
        text,
        state,
        project,
        staged_contents=pipeline.staged(),
        edit_mode=True,
        task=pipeline.task,
    )
    text = grounding.text
    state["final_response"] = text
    if UI_MODE:
        _print_agent_text(f"\n\n{text}\n")
    else:
        print(f"\n{text}")
    if complete:
        state["status"], state["completed_at"] = "completed", now_iso()
    else:
        state["finished_at"] = now_iso()
        if pipeline.stopped:
            state["status"] = "stopped_by_user_denial"
        elif pipeline.staged():
            state["status"] = "needs_user"
        else:
            state["status"] = "all_agents_failed"
            record_terminal_failure(state)
    record_event(state, "run_completed" if complete else "run_stopped", current_status=state["status"])
    return (0 if complete else 2), outcome.status


def run(args: argparse.Namespace) -> int:
    global UI_MODE, AUTOPILOT_MODE, GLOBAL_AUTO_APPROVE
    payload = load_payload(args)
    if payload:
        validate_payload(payload)
    if (
        not getattr(args, "resume", False)
        and not getattr(args, "check", False)
        and not getattr(args, "self_test", False)
    ):
        clear_safety_guard_state_if_needed()

    auto_approve = bool(
        getattr(args, "auto_approve", False)
        or payload.get("auto_approve", False)
        or payload.get("autoApprove", False)
        or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1"
    )
    if auto_approve:
        GLOBAL_AUTO_APPROVE = True
        os.environ["ORCHESTRATOR_AUTO_APPROVE"] = "1"

    UI_MODE = bool(getattr(args, "ui_mode", False) or payload.get("uiMode", False))
    if UI_MODE:
        # The extension reads UTF-8, but Windows gives a pipe the local code page, which cannot print emoji.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    chat_mode = str(payload.get("chatMode") or getattr(args, "chat_mode", "agent") or "agent").strip().lower()
    execution_mode = str(payload.get("executionMode") or getattr(args, "execution_mode", "interactive") or "interactive").strip().lower()
    optimize_tier = str(payload.get("optimizeTier") or getattr(args, "optimize_tier", "standard") or "standard").strip().lower()
    permissions = str(getattr(args, "permissions", "manual") or "manual").strip().lower()
    preferred_agent = str(payload.get("preferredAgent") or getattr(args, "preferred_agent", "") or "").strip()
    context_files_arg = getattr(args, "context_files", None) or payload.get("contextFiles")
    active_file = payload.get("activeFile")
    attached_files = payload.get("attachedFiles")
    active_editor_buffer_included = active_editor_buffer_consent(payload, UI_MODE)
    if isinstance(active_file, dict) and active_file.get("type") == "active-editor-buffer" and not active_editor_buffer_included:
        # Full editor contents are never sent unless the editor host explicitly
        # confirms the user's per-submit choice.
        active_file = None
    conversation_history = payload.get("conversationHistory") or []
    context_block = load_context_files(context_files_arg, active_file=active_file, attached_files=attached_files)
    context_without_active_buffer = (
        load_context_files(context_files_arg, active_file=None, attached_files=attached_files)
        if active_editor_buffer_included else context_block
    )
    # Autopilot and safe_auto are accepted for old clients but cannot grant
    # automatic approvals. Keep the execution policy interactive and manual.
    if execution_mode == "autopilot":
        execution_mode = "interactive"
    permissions = "manual"
    AUTOPILOT_MODE = False

    import hashlib
    script_path = Path(__file__).resolve()
    try:
        script_hash = hashlib.sha256(script_path.read_bytes()).hexdigest()[:16]
    except Exception:
        script_hash = "unknown"

    provider_streaming.set_sink(_emit_ui_event if UI_MODE else None)
    if UI_MODE:
        print(
            json.dumps({"type": "backend_info", "backend_path": str(script_path), "sha256": script_hash}),
            flush=True,
        )

    cfg = read_config()
    relay_settings = cfg.get("relay_settings", {})
    enable_midstream_relay = relay_settings.get("enable_midstream_relay", True)
    enable_circuit_breaker = relay_settings.get("enable_circuit_breaker", True)
    default_cooldown_seconds = relay_settings.get("default_cooldown_seconds", 180)
    show_relay_badge = relay_settings.get("show_relay_badge", True)
    if args.self_test:
        return self_test()

    is_untitled = False
    requested_agent = str(getattr(args, "agent", "") or "").strip()
    add_copilot_allowance(cfg.get("agents", []), requested_agent)
    eval_provider = payload.get("evaluate_provider") or getattr(args, "evaluate_provider", None)
    is_evaluation_run = bool(eval_provider == "nvidia")

    if is_evaluation_run:
        if not requested_agent:
            raise OrchestratorError(
                "[EVALUATION GATE] --evaluate-provider nvidia requires an explicit agent via --agent <name>."
            )
        if getattr(args, "resume", False):
            raise OrchestratorError(
                "[EVALUATION GATE] Evaluation runs cannot be combined with --resume."
            )
        raw_ws = getattr(args, "project_dir", None) or getattr(args, "project", None)
        if not raw_ws:
            raise OrchestratorError(
                "[WORKSPACE CONTAINMENT] Evaluation runs require an explicit absolute scratch workspace via --project <path>."
            )
        validated_scratch_ws = validate_evaluation_workspace(raw_ws)
        project_override = str(validated_scratch_ws)
        target_file = None
        chat_mode = "agent"
        resolution_source = "evaluation_isolated_scratch"
        target_ctx = {"effective_working_dir": validated_scratch_ws, "resolution_source": resolution_source}
    else:
        validated_scratch_ws = None

    if requested_agent:
        if getattr(args, "resume", False):
            raise OrchestratorError(
                "--agent cannot be combined with --resume; start a fresh single-agent run"
            )

        selected = select_agent_subset(
            cfg.get("agents", []), requested_agent
        )[0]

        if not selected.get("enabled", True):
            raise OrchestratorError(
                f"Requested agent {requested_agent!r} is disabled in config.json"
            )

        if str(selected.get("type", "")).strip().lower() not in {"acp", "cline_cli"}:
            raise OrchestratorError(
                f"Requested agent {requested_agent!r} is not a supported executable agent"
            )

        if is_evaluation_run:
            canonical = provider_policy.parse_canonical_cline_route(selected)
            if not canonical.valid:
                raise OrchestratorError(f"[EVALUATION GATE] Invalid route for {requested_agent}: {canonical.error}")
            if canonical.provider != "nvidia":
                raise OrchestratorError(f"[EVALUATION GATE] Agent {requested_agent!r} has provider {canonical.provider!r}; expected 'nvidia'.")
            approved_eval = provider_policy.EVALUATION_ONLY_MODELS["nvidia"]
            if canonical.model not in approved_eval:
                raise OrchestratorError(f"[EVALUATION GATE] Model {canonical.model!r} is unapproved for evaluation; must be one of {sorted(approved_eval)}.")
            eligible, reason = is_zero_cost_agent(selected, cfg, evaluation_authorized=True)
            if not eligible:
                raise OrchestratorError(f"[EVALUATION GATE] Route guard rejected evaluation agent: {reason}")
        else:
            eligible, reason = is_zero_cost_agent(selected, cfg, evaluation_authorized=False)
            if not eligible:
                raise OrchestratorError(
                    f"Requested agent {requested_agent!r} failed the zero-cost route guard: {reason}"
                )

    if not is_evaluation_run:
        cli_p = getattr(args, "project", None)
        cli_pd = getattr(args, "project_dir", None)
        explicit_cli_project = cli_pd if cli_pd is not None else cli_p
        if explicit_cli_project is not None and str(explicit_cli_project).strip() == "":
            raise OrchestratorError("Explicit project argument (--project/--project-dir) is empty or unset. Please specify a valid directory path.")

        if target_resolver:
            target_ctx = target_resolver.resolve_target_context(
                task=(payload.get("task") or getattr(args, "task", None) or "").strip(),
                cfg=cfg,
                payload=payload,
                cli_project_dir=explicit_cli_project,
                cli_chat_mode=getattr(args, "chat_mode", None),
            )
            project_override = str(target_ctx["effective_working_dir"])
            target_file = target_ctx["effective_target_file"]
            chat_mode = target_ctx["chat_mode"]
            is_untitled = target_ctx["is_untitled"]
            resolution_source = target_ctx["resolution_source"]
        else:
            project_override = payload.get("projectDir") or explicit_cli_project
            target_file = None
            is_untitled = False
            resolution_source = "default"
            target_ctx = {}

    read_only = is_read_only_mode(chat_mode, execution_mode)
    if read_only:
        target_ctx["requires_file_creation"] = False

    if args.resume:
        if args.check:
            raise OrchestratorError("Use --check without --resume")
        state_path = STATE_DIR / "latest.json"
        if not state_path.exists():
            raise OrchestratorError(f"No saved run to resume: {state_path}")
        try:
            state = json.loads(state_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OrchestratorError(f"Could not read saved state: {exc}") from exc
        if state.get("status") == "completed":
            raise OrchestratorError("The latest run is already completed; start a new task instead")
        if state.get("status") == "stopped_single_agent_test":
            raise OrchestratorError(
                "Cannot resume a failed single-agent test as a multi-agent run; "
                "start a new task."
            )

        if state.get("status") == "stopped_by_safety_guard":
            raise OrchestratorError("Cannot resume after a safety guard block; review the blocked command before starting a new task")

        if state.get("status") == "stopped_by_user_denial":
            raise OrchestratorError("Cannot resume after a denied tool permission; review the denial and start a new task only if appropriate")
        if not isinstance(state.get("attempts"), list):
            raise OrchestratorError("Saved state attempts field is invalid")
        if state.get("read_only") and not read_only:
            # Resuming an unfinished Ask/Plan run must not quietly turn it into an editing run.
            read_only = True
            if state.get("chat_mode") == "ask":
                chat_mode = "ask"
                target_ctx["chat_mode"] = "ask"
            else:
                execution_mode = "plan"
            target_ctx["requires_file_creation"] = False
        project = resolve_project(cfg, project_override or state.get("project_path"))
        task = (payload.get("task") or args.task or state.get("original_task") or "").strip()
        if not task:
            raise OrchestratorError("Resume task is empty")
        # A specialist pipeline attempt was one step of the work, so that agent may still take the whole task.
        prior_names = [
            str(a.get("agent", "unknown")) for a in state["attempts"] if a.get("agent") and not a.get("phase")
        ]
        if not UI_MODE:
            print("\nResuming saved run:", state.get("run_id", "(unknown)"))
            print("Previously attempted agents will be skipped:", ", ".join(prior_names) or "none")
            print("Target project:", project)
            print("Orchestrator files/logs remain under:", APP_DIR)
            print("Paid fallback: DISABLED. Continue only with eligible free/included usage.")
            print("\nThe next agent may edit the target project only after you approve individual tool requests.")
        if args.confirm or UI_MODE or payload.get("confirm", False) or auto_approve:
            if not UI_MODE:
                print("Resume explicitly confirmed via --confirm / --auto-approve.")
        else:
            try:
                confirmation = input(f"Type APPLY to resume in {project}, or anything else to cancel: ").strip()
            except EOFError:
                confirmation = ""
            if confirmation != "APPLY":
                print("Cancelled. Saved state was not modified.")
                return 0
        if target_file:
            if state.get("target_file") != str(target_file) or not isinstance(state.get("target_file_baseline"), dict):
                state["target_file_baseline"] = {
                    "path": str(target_file),
                    "known": False,
                    "readable": False,
                    "error": "This saved run has no pre-run content snapshot for the selected target.",
                }
        state["project_path"] = str(project)
        state["status"] = "running"
        state["resumed_at"] = now_iso()
        state.pop("pending_approval", None)  # answered by resuming; a later pause sets its own
        state["active_task"] = task
        state["run_id"] = str(state.get("run_id") or datetime.now().strftime("%Y%m%d-%H%M%S"))
        save_state(state)
        attempted_names = set(prior_names)
    else:
        project = resolve_project(cfg, project_override)
        if args.check:
            cfg["project_path"] = str(project)
            return command_health(cfg)
        task = (payload.get("task") or args.task or "").strip()
        if not task:
            if UI_MODE:
                raise OrchestratorError("Task cannot be empty; provide task via payload or --task")
            try:
                task = input("Describe the coding task to run in the project folder: ").strip()
            except EOFError:
                task = ""
        if not task:
            raise OrchestratorError("Task cannot be empty")
        if not UI_MODE:
            print("\nTarget project:", project)
            if target_file:
                print("Intended file target:", target_file)
            print("Orchestrator files/logs remain under:", APP_DIR)
            print("Agent order: Curated OpenRouter free -> Direct free providers (Groq/Gemini/Cohere) -> Copilot CLI -> Local Ollama (Vega -> Qwen 2.5 -> Qwen Coder) -> Ollama text-only recovery")
            print("Continue is configured separately in VS Code; its extension has no verified standalone CLI in this setup.")
            print("Safety: ACP tool actions require your one-time approval. No persistent approvals are offered. No paid fallback is allowed.")
            print("\nAgents may edit the target project after you approve individual tool calls.")
        if read_only:
            if not UI_MODE:
                print("Read-only mode: file writes are blocked, so no start confirmation is needed.")
        elif args.confirm or payload.get("confirm", False) or auto_approve:
            if not UI_MODE:
                print("Task start explicitly confirmed via --confirm / --auto-approve.")
        else:
            requested_target = str(target_file) if target_file else str(project)
            start_prompt = f"Type APPLY to start task targeting {requested_target}, or anything else to cancel:"
            if UI_MODE:
                print(start_prompt, flush=True)
                try:
                    confirmation = input().strip()
                except EOFError:
                    confirmation = APPROVAL_PENDING_SENTINEL
            else:
                try:
                    confirmation = input(start_prompt + " ").strip()
                except EOFError:
                    confirmation = ""
            if confirmation == APPROVAL_PENDING_SENTINEL:
                run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-pending"
                state = {
                    "schema_version": 1,
                    "run_id": run_id,
                    "created_at": now_iso(),
                    "pid": os.getpid(),
                    "project_path": str(project),
                    "original_task": task,
                    "active_task": task,
                    "status": "needs_user",
                    "attempts": [],
                    "events": [],
                    "pending_approval": {
                        "stage": "task_start",
                        "detail": "This integration cannot collect the required start confirmation. No agent was launched.",
                    },
                }
                record_event(
                    state,
                    "approval_pending",
                    sanitized_reason="This integration cannot collect task-start approval; no agent was launched.",
                )
                save_state(state)
                return 2
            if confirmation != "APPLY":
                print("Cancelled. No agent was launched.")
                return 0
        target_file_baseline = None
        if target_file and target_resolver:
            target_file_baseline = target_resolver.snapshot_target_file(target_file)
            if not target_file_baseline.get("readable"):
                raise OrchestratorError(
                    "Cannot safely verify the intended file before agent execution: "
                    + str(target_file_baseline.get("error") or "target is not readable")
                )
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
        state = {
            "schema_version": 1, "run_id": run_id, "created_at": now_iso(),
            "pid": os.getpid(),
            "project_path": str(project), "original_task": task, "active_task": task,
            "status": "running", "attempts": [], "events": [],
        }
        if target_file_baseline is not None:
            state["target_file_baseline"] = target_file_baseline
        save_state(state)
        record_event(state, "run_created")
        record_event(state, "task_accepted")
        record_event(state, "run_started")
        attempted_names = set()
    pre_run_hashes = compute_workspace_file_hashes(project)

    if orchestrator_runtime is not None:
        state["task_profile"] = orchestrator_runtime.classify_task(task)
        # Counts only: never copy editor or prompt contents into performance metrics.
        state["context_chars_estimate"] = len(task) + len(context_block) + sum(
            len(str(message.get("content", "")))
            for message in conversation_history if isinstance(message, dict)
        )
        state["context_tokens_estimate"] = int(state["context_chars_estimate"] / 4)
    else:
        state["task_profile"] = {"category": classify_task_intent(task), "complexity": "unknown", "complexity_score": 0}
    state.setdefault("editor_buffer_sent_to_agents", [])
    if target_ctx:
        state["resolution_source"] = target_ctx.get("resolution_source")
        state["chat_mode"] = target_ctx.get("chat_mode")
    state["read_only"] = read_only
    save_state(state)

    task_intent = str(state.get("task_profile", {}).get("category") or classify_task_intent(task))

    if is_evaluation_run:
        eligible, reason = is_zero_cost_agent(selected, cfg, evaluation_authorized=True)
        if not eligible:
            raise OrchestratorError(f"[EVALUATION GATE] Route guard rejected evaluation agent: {reason}")
        agents = [selected]
        cross_agent_fallback_permitted = False
        eval_timeout_seconds = 180
        eval_max_tool_cycles = 5
        eval_absolute_deadline = time.monotonic() + eval_timeout_seconds
        if not UI_MODE:
            print(
                f"\n[EVALUATION ROUTE] Dedicated evaluation run for {selected.get('name')}; "
                "cross-agent fallback is disabled. Limit: 180s, max 5 tool permission requests."
            )
    else:
        cross_agent_fallback_permitted = not bool(requested_agent)
        eval_timeout_seconds = 900
        eval_max_tool_cycles = None
        eval_absolute_deadline = None

        configured_agents = [
            a for a in cfg.get("agents", [])
            if a.get("enabled", True) and a.get("type") in {"acp", "cline_cli"}
        ]
        configured_agents = select_agent_subset(configured_agents, requested_agent)
        if requested_agent and not UI_MODE:
            print(
                f"[Single-agent test] Restricted to {requested_agent}; "
                "cross-agent fallback is disabled for this run."
            )

        agents, rejected_agents = filter_zero_cost_agents(
            configured_agents,
            cfg,
            evaluation_authorized=False,
        )
        if not UI_MODE:
            for candidate, reason in rejected_agents:
                print(
                    f"[COST GUARD] Skipping {candidate.get('name', 'unknown')}: "
                    f"{reason}"
                )

        if not agents:
            state["status"] = "stopped_no_zero_cost_agents"
            save_state(state)
            if not UI_MODE:
                print(
                    "Stopped: no agent passed the zero-cost route allowlist. "
                    "No paid or unknown fallback will be attempted."
                )
            return 2

        preferred_for_sort = preferred_agent if preferred_agent and not requested_agent else None
        optimize_for_sort = (
            "standard"
            if preferred_for_sort
            else optimize_tier
        )
        agents = sort_agents_for_intent(
            agents,
            task_intent,
            optimize_tier=optimize_for_sort,
            preferred_agent=preferred_for_sort,
        )

    lineup_names = " -> ".join(a.get("name") for a in agents)
    if not UI_MODE:
        if is_evaluation_run:
            print(f"\n[Evaluation Lineup] Intent: {task_intent.upper()} | Dedicated agent: {lineup_names}")
        else:
            print(f"\n[Dynamic Router] Intent: {task_intent.upper()} | Prioritized lineup: {lineup_names}")
    if target_resolver and target_ctx:
        dest_summary = target_resolver.format_destination_summary(target_ctx, before_exec=True)
        if not UI_MODE:
            print(f"\n{dest_summary}\n")
        else:
            print(json.dumps({"type": "target_destination", "summary": dest_summary}), flush=True)
    state["target_file"] = str(target_file) if target_file else None
    state["resolution_source"] = resolution_source
    state["is_untitled"] = is_untitled
    save_state(state)
    handoff_note = ""
    last_snapshot = git_snapshot(project)
    exhausted_provider_pools = set(state.get("exhausted_provider_pools", []))
    circuit_store = (
        orchestrator_runtime.CircuitBreakerStore(STATE_DIR / "circuit_breakers.json")
        if orchestrator_runtime is not None else None
    )
    failover_step: provider_streaming.Step | None = None
    stalled_providers: set[str] = set()
    staged_contents: dict[str, str] = {}
    applied_edits = False
    relays_after_edits = 0
    local_skipped = ""

    def prompt_for(for_provider: str) -> str:
        return compose_prompt(
            task,
            [a for a in state["attempts"] if not a.get("phase")],
            last_snapshot,
            project,
            original_task=state.get("original_task"),
            handoff_note=handoff_note,
            chat_mode=chat_mode,
            execution_mode=execution_mode,
            context_block=context_block,
            conversation_history=conversation_history,
            target_file=target_file,
            is_untitled=is_untitled,
            resolution_source=resolution_source,
            handoff_checkpoint=state.get("handoff_checkpoint"),
            carried_files=build_carried_file_context(state.get("handoff_checkpoint"), staged_contents, for_provider),
        )

    def skip_reason(candidate: dict[str, Any]) -> str:
        """Why trying this agent now would only cost time, or an empty string."""
        nonlocal local_skipped
        cand_provider = get_agent_route_identity(candidate)[0].lower()
        cand_spec = provider_policy.PROVIDERS.get(cand_provider)
        if staged_contents or applied_edits:
            if cand_spec is not None and cand_spec.local:
                return "A small local model would put the edits made so far at risk"
            if relays_after_edits >= MAX_RELAYS_AFTER_EDITS:
                return f"{MAX_RELAYS_AFTER_EDITS} more agents already worked on these edits"
        elif cand_spec is not None and cand_spec.local and not read_only and state["attempts"]:
            why = too_big_for_local(state, project, staged_contents)
            if why:
                local_skipped = why
                return why
        if cand_provider in stalled_providers:
            return f"{cand_provider.title()} already stopped without finishing in this run"
        if cand_provider == "github" and candidate.get("allowance_resets") is not None:
            # Read again just before use: an earlier turn, or another Copilot app, may have spent it.
            live = provider_policy.copilot_allowance(STATE_DIR, max_age=60)
            if not provider_policy.evaluate_route({**candidate, **live}).eligible or not live:
                return "Copilot's free allowance is used up or could not be confirmed"
        if cand_provider not in provider_policy.TOKENS_PER_MINUTE:
            return ""
        return exceeds_token_limit(candidate, state, project, staged_contents, prompt_for(cand_provider))

    def note_stall(from_provider: str, category: str | None) -> None:
        spec = provider_policy.PROVIDERS.get(from_provider.lower())
        if spec is not None and not spec.local and (category or "stopped_early") in STALLED_CATEGORIES:
            stalled_providers.add(from_provider.lower())

    def emit_handoff(
        idx: int, from_agent: str, from_provider: str, from_model: str,
        reason: str, status_code: int | None, error_category: str | None,
    ) -> None:
        """Tell the UI that an attempt ended and which agent the cascade tries next."""
        nonlocal failover_step
        if not UI_MODE:
            return
        if error_category:
            _emit_ui_event({
                "type": "provider_error",
                "agent": from_agent,
                "provider": from_provider,
                "model": from_model,
                "status_code": status_code,
                "category": error_category,
                "reason": reason,
            })
        next_ag = _find_next_eligible_agent(
            agents,
            idx,
            attempted_names | {from_agent},
            exhausted_provider_pools,
            circuit_store if enable_circuit_breaker else None,
            skip_reason,
        )
        if next_ag is None:
            provider_streaming.Step("failover", "No other agent is available", reason).finish("error")
            return
        next_provider, next_model_id, _ = get_agent_route_identity(next_ag)
        next_label = str(next_ag.get("label", next_ag.get("name", "")))
        _emit_ui_event({
            "type": "failover_event",
            "from_agent": from_agent,
            "from_provider": from_provider,
            "from_model": from_model,
            "to_agent": str(next_ag.get("name", "")),
            "to_provider": next_provider,
            "to_model": next_model_id,
            "to_label": next_label,
            "status_code": status_code,
            "reason": reason,
        })
        failover_step = provider_streaming.Step("failover", f"Switching to {next_label}", reason)

    test_step: provider_streaming.Step | None = None

    def start_test_step(command: str) -> None:
        nonlocal test_step
        test_step = provider_streaming.Step("verify", "Running the project's tests", command)

    def finish_test_step(result: project_tests.TestResult) -> None:
        nonlocal test_step
        step = test_step or provider_streaming.Step("verify", "Checking for project tests")
        test_step = None
        step.label, status = {
            "passed": ("Tests passed", "done"),
            "failed": ("Tests failed", "error"),
            "already_failing": ("Tests were already failing", "warning"),
            "timeout": ("Tests did not finish", "warning"),
            "none": ("No test suite found", "warning"),
        }.get(result.status, ("Tests not run", "warning"))
        step.output = redacted_error(result.output)
        step.finish(status, " · ".join(part for part in (result.summary, result.command) if part))

    def tell_test_result(text: str) -> None:
        if UI_MODE:
            _print_agent_text(f"\n\n{text}\n")
        else:
            print(f"\n{text}")

    tests_enabled, test_timeout = post_edit_test_settings(cfg)
    tests_enabled = tests_enabled and not read_only and not is_evaluation_run
    edit_tests = project_tests.PostEditCheck(
        project,
        str(state.get("original_task") or task),
        approve=lambda command: approve_test_run(
            command, bool(auto_approve or GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1")
        ),
        on_start=start_test_step,
        # In review mode the files on disk are the originals, so there is nothing to save.
        originals=project_tests.snapshot_texts(Path(os.path.realpath(project)))
        if tests_enabled
        and resolution_source != "explicit_destination"
        and os.environ.get("ORCHESTRATOR_STAGED_REVIEW") != "1"
        else None,
        search=resolution_source != "explicit_destination",
        timeout=test_timeout,
    )

    pipeline_settings = specialist_pipeline.settings_from(cfg)
    multi_file_run = bool(getattr(args, "resume", False) and state.get("specialist_pipeline"))
    if (
        not read_only
        and not is_evaluation_run
        and not requested_agent
        and not preferred_agent
        and not getattr(args, "resume", False)
        and not getattr(args, "no_specialist_pipeline", False)
        and not is_untitled
        and resolution_source != "explicit_destination"
        and os.environ.get("ORCHESTRATOR_STAGED_REVIEW") == "1"
        # An unsaved editor buffer needs the user's consent for each agent, which the cascade below asks for.
        and (auto_approve or not active_editor_buffer_included)
        and specialist_pipeline.should_start(task, project, pipeline_settings, payload)
    ):
        def test_staged(staged: Any) -> project_tests.TestResult | None:
            result = edit_tests.check(staged, []) if tests_enabled else None
            if result is not None:
                finish_test_step(result)
            return result

        recent = [
            f"{m.get('role', 'user')}: {str(m.get('content', ''))[:600]}"
            for m in conversation_history[-3:] if isinstance(m, dict)
        ]
        pipeline = specialist_pipeline.Pipeline(
            project, task, pipeline_settings, agents, state,
            make_pipeline_hooks(
                state=state, cfg=cfg, project=project, circuit_store=circuit_store if enable_circuit_breaker else None,
                auto_approve=auto_approve, run_tests=test_staged,
            ),
            "\n".join([*recent, context_block or ""]),
        )
        if pipeline.ready():
            exit_code, pipeline_status = run_specialist_pipeline(pipeline, state, project)
            if exit_code is not None:
                return exit_code
            multi_file_run = pipeline_status == "no_plan"
            provider_streaming.Step("route", "Using the standard agents", "The Architect made no usable plan").finish()
    if multi_file_run:
        agents = [a for a in agents if get_agent_route_identity(a)[0].lower() != "ollama"]
        local_skipped = "Small local models are not used for requests that cover several files"

    agent_idx = 0
    syntax_repair_attempts = 0
    pending_syntax_self_heal = False
    pending_broken_py_files: set[Path] = set()
    state.pop("terminal_failure", None)
    while agent_idx < len(agents):
        if edit_tests.failed_at is not None and time.monotonic() - edit_tests.failed_at > TEST_FIX_SECONDS:
            break
        current_idx = agent_idx
        agent = agents[current_idx]
        agent_idx += 1
        pending_syntax_self_heal_now = pending_syntax_self_heal
        pending_syntax_self_heal = False
        name = agent.get("name", "unknown")
        provider, model_id, model_id_source = get_agent_route_identity(agent)
        if name in attempted_names and not pending_syntax_self_heal_now:
            if not UI_MODE:
                print(f"\nSkipping {name}: already attempted in saved run.")
            continue
        quota_group = None
        spec = provider_policy.PROVIDERS.get(provider.lower())
        quota_group = spec.quota_group if spec else None
        if circuit_store is not None and enable_circuit_breaker:
            circuit_open, remaining, circuit_reason, _circuit_detail = circuit_store.remaining_seconds(
                provider, model_id, quota_group
            )
            if circuit_open:
                now = now_iso()
                reason_display = f"{circuit_reason} ({int(remaining)}s remaining)"
                state["attempts"].append({
                    "agent": name,
                    "label": agent.get("label", name),
                    "provider": provider,
                    "model_id": model_id,
                    "model_id_source": model_id_source,
                    "started_at": now,
                    "finished_at": now,
                    "outcome": "skipped_circuit_open",
                    "circuit_reason": reason_display,
                    "response": "",
                })
                save_state(state)
                if not UI_MODE:
                    print(f"\nSkipping {name}: provider cooldown is open ({reason_display}).")
                continue
        pool = provider_pool_key(agent)
        if pool and pool in exhausted_provider_pools:
            now = now_iso()
            state["attempts"].append({
                "agent": name,
                "label": agent.get("label", name),
                "provider": provider,
                "model_id": model_id,
                "model_id_source": model_id_source,
                "started_at": now,
                "finished_at": now,
                "outcome": "skipped_provider_pool_exhausted",
                "provider_pool": pool,
                "error": f"Skipped because provider pool {pool!r} was exhausted earlier in this run.",
                "response": "",
            })
            if not UI_MODE:
                print(f"\nSkipping {name}: shared provider pool {pool!r} is exhausted.")
            save_state(state)
            continue
        why_skipped = "" if is_evaluation_run or len(agents) == 1 else skip_reason(agent)
        if why_skipped:
            now = now_iso()
            state["attempts"].append({
                "agent": name,
                "label": agent.get("label", name),
                "provider": provider,
                "model_id": model_id,
                "model_id_source": model_id_source,
                "started_at": now,
                "finished_at": now,
                "outcome": "skipped_not_suitable",
                "error": why_skipped,
                "response": "",
            })
            save_state(state)
            if UI_MODE:
                provider_streaming.Step("route", f"Skipped {agent.get('label', name)}", why_skipped).finish()
            else:
                print(f"\nSkipping {name}: {why_skipped}.")
            continue
        if (staged_contents or applied_edits) and not pending_syntax_self_heal_now:
            relays_after_edits += 1
        if agent.get("type") == "cline_cli":
            cmd, cmd_err = None, None
        else:
            cmd, cmd_err = resolve_command(agent)
        attempt: dict[str, Any] = {
            "agent": name,
            "label": agent.get("label", name),
            "provider": provider,
            "model_id": model_id,
            "model_id_source": model_id_source,
            "started_at": now_iso(),
            "outcome": "failed",
            "response": "",
            "error": None,
            "tool_use_observed": False,
            "tool_protocol_completion_reported": False,
            "file_editing_verified": False,
            "agent_process_started": False,
            "model_request_sent": False,
            "agent_request_completed": False,
            "agent_response_received": False,
        }
        if (cmd_err or not cmd) and agent.get("type") != "cline_cli":
            attempt["error"] = cmd_err or "Could not resolve agent command"
            attempt["finished_at"] = now_iso()
            state["attempts"].append(attempt)
            if not UI_MODE:
                print(f"\nSkipping {name}: {attempt['error']}")
            save_state(state)
            handoff_note = build_handoff_briefing(
                name, "agent command unavailable; inspect the saved attempt history"
            )
            continue
        last_snapshot = git_snapshot(project)
        sent_editor_agents = list(state.get("editor_buffer_sent_to_agents", []))
        if active_editor_buffer_included and name not in sent_editor_agents:
            if should_confirm_editor_buffer_handoff(active_editor_buffer_included, UI_MODE, sent_editor_agents, name):
                if auto_approve or GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1":
                    context_choice = "send"
                else:
                    print(json.dumps({
                        "type": "editor_context_approval",
                        "agent": name,
                        "provider": provider,
                        "model": model_id,
                        "file": str(active_file.get("name", active_file.get("relativePath", "active editor"))),
                    }), flush=True)
                    try:
                        context_choice = input().strip().lower()
                    except EOFError:
                        context_choice = "stop"
                if context_choice == "omit":
                    context_block = context_without_active_buffer
                    active_editor_buffer_included = False
                elif context_choice != "send":
                    state["status"] = "needs_user"
                    state["pending_approval"] = {
                        "stage": "editor_context_handoff",
                        "agent": name,
                        "provider": provider,
                        "model": model_id,
                        "detail": "The next agent was not sent the active editor buffer. The handoff stopped pending user choice.",
                        "no_agent_request_sent": True,
                    }
                    save_state(state)
                    return 2
        prompt = prompt_for(provider)
        if is_local_model_route(name, provider, agent):
            prompt = apply_context_window_guard(
                prompt,
                original_task=state.get("original_task", ""),
                handoff_note=handoff_note or "",
            )
        try:
            baseline_deleted_lines = git_deleted_line_count(project)
        except Exception:
            baseline_deleted_lines = 0

        # In Ask and Plan runs our own bridge and local agent have no write tools, so comparing file sizes and
        # times is enough. Hashing every file, including .venv, held up each answer by a minute.
        # Other agents run their own tools, so for them the contents are always compared.
        capture_state = (
            capture_workspace_metadata if read_only and agent.get("type") == "cline_cli" else capture_workspace_state
        )
        attempt_baseline_workspace = capture_state(project)
        if not attempt_baseline_workspace.get("valid"):
            attempt_baseline_workspace = {
                "is_git": is_git_workspace(project),
                "valid": True,
                "error": None,
                "git_status": "",
                "staged_hash": "",
                "unstaged_hash": "",
                "content_hashes": {},
                "file_catalog": {},
                "scanned_files": 0,
                "scanned_bytes": 0,
            }

        client: ACPProcess | None = None
        try:
            external_destination = None
            if target_ctx.get("resolution_source") == "explicit_destination":
                explicit_candidate = target_ctx.get("effective_target_file") or target_ctx.get("explicit_path")
                if explicit_candidate:
                    try:
                        resolved_candidate = Path(explicit_candidate).resolve(strict=False)
                        resolved_candidate.relative_to(project.resolve(strict=False))
                    except (ValueError, OSError):
                        external_destination = Path(explicit_candidate)
            def _attach_callbacks_and_run(active_client: ACPProcess) -> dict[str, Any]:
                nonlocal failover_step
                if failover_step is not None:
                    failover_step.finish()
                    failover_step = None
                route_step = provider_streaming.Step(
                    "route", f"Starting {agent.get('label', name)}", provider_policy.route_label(provider, model_id)
                )
                active_client.ui_agent = name
                active_client.ui_label = str(agent.get("label", name))
                if UI_MODE:
                    print(json.dumps({
                        "type": "agent_progress",
                        "summary": f"🔄 Routing task to **{agent.get('label', name)}** (`{provider_policy.route_label(provider, model_id)}`)..."
                    }, ensure_ascii=False), flush=True)
                    _emit_ui_event({
                        "type": "active_model",
                        "agent": name,
                        "label": agent.get("label", name),
                        "provider": provider,
                        "model": model_id,
                    })
                else:
                    print(f"\n===== TRYING {agent.get('label', name)} =====")
                state["active_agent"] = name
                state["active_agent_label"] = agent.get("label", name)
                state["active_agent_provider"] = provider
                state["active_agent_model_id"] = model_id
                state["active_attempt_number"] = len(state["attempts"]) + 1
                state["active_agent_started_at"] = None
                state["status"] = "starting_agent"
                save_state(state)
                record_event(
                    state,
                    "agent_attempt_starting",
                    agent_name=name,
                    provider=provider,
                    model_id=model_id,
                    attempt_number=state["active_attempt_number"],
                )

                def mark_process_started() -> None:
                    attempt["agent_process_started"] = True
                    route_step.finish()
                    state["active_agent_started_at"] = now_iso()
                    state["status"] = "running"
                    save_state(state)
                    record_event(
                        state,
                        "agent_process_started",
                        agent_name=name,
                        provider=provider,
                        model_id=model_id,
                        attempt_number=state["active_attempt_number"],
                    )

                active_client.on_process_started = mark_process_started
                active_client.on_permission_approved = make_permission_approved_callback(
                    state,
                    attempt,
                    name,
                    provider,
                    model_id,
                )
                # Bridge agents report their own steps and tokens; for any other CLI, estimate them here.
                think_step: provider_streaming.Step | None = None
                live: provider_streaming.CallTelemetry | None = None
                if UI_MODE and (getattr(active_client, "env", None) or {}).get("ORCHESTRATOR_UI_MODE") != "1":
                    think_step = provider_streaming.Step("think", "Working on the request", provider_policy.route_label(provider, model_id))
                    live = provider_streaming.CallTelemetry(provider, model_id, [{"content": prompt}])
                    active_client.on_text = lambda chunk: live.on_delta(chunk, False)
                try:
                    run_result = active_client.run_task(prompt)
                except BaseException as run_exc:
                    detail = redacted_error(str(run_exc))[:200]
                    route_step.finish("error", detail)
                    if think_step is not None and live is not None:
                        live.finish(failed=True, rejected=True)
                        think_step.finish("error", detail)
                    raise
                finally:
                    _end_ui_line()
                route_step.finish()
                if think_step is not None and live is not None:
                    got_text = bool(str(run_result.get("text") or "").strip())
                    metering = run_result.get("metering")
                    used = _extract_token_usage(run_result.get("usage"), metering)
                    live.finish(
                        dict(zip(("prompt_tokens", "completion_tokens", "total_tokens"), used)) if used else None,
                        failed=not got_text,
                        rejected=not got_text,
                    )
                    think_step.finish("done" if got_text else "error")
                return run_result

            agent_timeout = int(agent.get("timeout_seconds", 900))
            env_timeout = os.environ.get("ORCHESTRATOR_AGENT_TIMEOUT", "").strip()
            if env_timeout.isdigit():
                agent_timeout = min(agent_timeout, int(env_timeout))

            cline_cloud_canonical = None
            if agent.get("type") == "cline_cli":
                canonical = provider_policy.parse_canonical_cline_route(agent)
                if not canonical.valid:
                    raise OrchestratorError(f"Cannot launch agent '{name}': {canonical.error}")

                if canonical.provider == "ollama":
                    # Native local Ollama execution path:
                    # Cline CLI 3.0.74 ACP mode blocks local Ollama sessions by unconditionally requiring
                    # cloud account authentication (CLINE_API_KEY / OAuth). The orchestrator never injects
                    # fake credentials or weakens authentication. Instead, it routes local Ollama coding agents
                    # through our native local Ollama ACP coding agent adapter.
                    ollama_cmd = [
                        sys.executable,
                        str(APP_DIR / "ollama_coding_agent.py"),
                        "--model",
                        canonical.model,
                        "--acp",
                    ]
                    if auto_approve:
                        ollama_cmd.append("--auto-approve")
                    if read_only:
                        ollama_cmd.append("--read-only")
                    if external_destination:
                        ollama_cmd.extend(["--explicit-destination", str(external_destination)])
                    ollama_env = local_agent_env()
                    if auto_approve:
                        ollama_env["ORCHESTRATOR_AUTO_APPROVE"] = "1"
                    if UI_MODE:
                        ollama_env["ORCHESTRATOR_UI_MODE"] = "1"
                    if os.environ.get("ORCHESTRATOR_STAGED_REVIEW"):
                        ollama_env["ORCHESTRATOR_STAGED_REVIEW"] = os.environ["ORCHESTRATOR_STAGED_REVIEW"]
                    local_timeout = min(agent_timeout, LOCAL_PROMPT_SECONDS)
                    ollama_env["ORCHESTRATOR_PROMPT_BUDGET_SECONDS"] = str(local_timeout - PROMPT_REPORT_MARGIN_SECONDS)
                    client = ACPProcess(
                        ollama_cmd,
                        project,
                        timeout=local_timeout,
                        env=ollama_env,
                        model=canonical.model,
                        provider="ollama",
                        explicit_destination=external_destination,
                        require_permission_callback=True,
                        auto_approve=auto_approve,
                        read_only=read_only,
                    )
                    result = _attach_callbacks_and_run(client)
                else:
                    cline_cloud_canonical = canonical
                    cline_result: dict[str, Any] | None = None
                    cline_primary_err: Exception | None = None
                    bridge_script = APP_DIR / "acp_provider_bridge.py"
                    bridge_provider = (canonical.policy_provider or canonical.provider or "").strip().lower()
                    direct_bridge_in_proxy = (
                        (os.environ.get("ORCHESTRATOR_PROXY_MODE") == "1" or auto_approve or read_only)
                        and bridge_provider in {"openrouter", "groq", "gemini", "nvidia", "cloudflare", "zai", "cohere"}
                        and bridge_script.is_file()
                        and not is_evaluation_run
                    )
                    if not direct_bridge_in_proxy:
                        try:
                            profile_dir = get_agent_isolated_profile_dir(name, canonical.provider, canonical.model)
                            validate_isolated_profile(profile_dir, canonical.provider, canonical.model)

                            # Re-parse canonical route with explicit isolated profile directory so cleaned_args includes --config <profile_dir>
                            canonical = provider_policy.parse_canonical_cline_route(agent, isolated_config_dir=profile_dir)
                            if not canonical.valid:
                                raise OrchestratorError(f"Cannot launch agent '{name}': {canonical.error}")

                            cline_env = build_cline_isolated_env(
                                canonical.provider,
                                canonical.model,
                                agent_name=name,
                                config_dir=profile_dir,
                            )

                            # Resolve executable preserving prefix/wrappers with canonical arguments (Correction A)
                            cline_cmd, cmd_err = resolve_command(agent, override_args=list(canonical.cleaned_args))
                            if cmd_err or not cline_cmd:
                                raise OrchestratorError(f"Failed to resolve command for agent '{name}': {cmd_err}")

                            # Verify exact final argv before Popen / ACPProcess (Correction A)
                            verify_cline_launch_argv(
                                cline_cmd,
                                expected_provider=canonical.provider,
                                expected_model=canonical.model,
                                expected_config=profile_dir,
                            )

                            if is_evaluation_run:
                                verify_scratch_workspace_safe(Path(project))

                            # Keep Cline's real ACP tool loop with isolated profile and one-time approvals
                            client = ACPProcess(
                                cline_cmd,
                                project,
                                timeout=eval_timeout_seconds if is_evaluation_run else agent_timeout,
                                env=cline_env,
                                model=canonical.model,
                                provider=canonical.provider,
                                explicit_destination=external_destination,
                                require_permission_callback=True,
                                is_evaluation=is_evaluation_run,
                                max_tool_cycles=eval_max_tool_cycles if is_evaluation_run else None,
                                absolute_deadline=eval_absolute_deadline if is_evaluation_run else None,
                                approved_scratch_workspace=validated_scratch_ws if is_evaluation_run else None,
                                auto_approve=auto_approve,
                                read_only=read_only,
                            )
                            cline_result = _attach_callbacks_and_run(client)
                        except (OrchestratorError, OSError, subprocess.SubprocessError, BrokenPipeError, EOFError) as exc:
                            cline_primary_err = exc

                    cline_cloud_bridge_provider = (
                        cline_cloud_canonical.policy_provider or cline_cloud_canonical.provider or ""
                    ).strip().lower()
                    can_bridge_retry = (
                        cline_cloud_bridge_provider in {"openrouter", "groq", "gemini", "nvidia", "cloudflare", "zai", "cohere"}
                        and bridge_script.is_file()
                        and not is_evaluation_run
                    )
                    needs_bridge_retry = (
                        direct_bridge_in_proxy
                        or cline_primary_err is not None
                        or cline_result is None
                        or (
                            not (cline_result.get("text") or "").strip()
                            and not cline_result.get("user_denied")
                            and not cline_result.get("safety_blocked")
                            and not cline_result.get("approval_pending")
                        )
                    )
                    if can_bridge_retry and needs_bridge_retry:
                        if not UI_MODE and not direct_bridge_in_proxy:
                            print(
                                f"\n[BRIDGE RETRY] Retrying {name} ({provider_policy.route_label(cline_cloud_bridge_provider, cline_cloud_canonical.model)}) via acp_provider_bridge.py..."
                            )
                        bridge_cmd = [
                            sys.executable,
                            str(bridge_script),
                            "--provider",
                            cline_cloud_bridge_provider,
                            "--model",
                            cline_cloud_canonical.model,
                        ]
                        if auto_approve:
                            bridge_cmd.append("--auto-approve")
                        if read_only:
                            bridge_cmd.append("--read-only")
                        if external_destination:
                            bridge_cmd.extend(["--explicit-destination", str(external_destination)])
                        bridge_env = {
                            "PATH": os.environ.get("PATH", ""),
                            "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
                            "COMSPEC": os.environ.get("COMSPEC", r"C:\Windows\system32\cmd.exe"),
                            "PYTHONPATH": str(APP_DIR),
                            "PYTHONIOENCODING": "utf-8",
                            "PYTHONUTF8": "1",
                        }
                        for env_k in (
                            "GEMINI_API_KEY",
                            "COHERE_API_KEY",
                            "GROQ_API_KEY",
                            "OPENROUTER_API_KEY",
                            "NVIDIA_API_KEY",
                            "CLOUDFLARE_API_TOKEN",
                            "CLOUDFLARE_API_KEY",
                            "CLOUDFLARE_ACCOUNT_ID",
                            "ZAI_API_KEY",
                            "GLM_API_KEY",
                            "ORCHESTRATOR_AUTO_APPROVE",
                            "ORCHESTRATOR_STAGED_REVIEW",
                        ):
                            val_k = os.environ.get(env_k)
                            if val_k:
                                bridge_env[env_k] = str(val_k).replace("\r", "").strip().strip('"').strip("'").strip()
                        if auto_approve:
                            bridge_env["ORCHESTRATOR_AUTO_APPROVE"] = "1"
                        if UI_MODE:
                            bridge_env["ORCHESTRATOR_UI_MODE"] = "1"
                        bridge_timeout = min(agent_timeout, BRIDGE_PROMPT_SECONDS)
                        bridge_env["ORCHESTRATOR_PROMPT_BUDGET_SECONDS"] = str(
                            bridge_timeout - PROMPT_REPORT_MARGIN_SECONDS
                        )
                        overlay_path = STATE_DIR / "staged_overlay.json"
                        if staged_contents:
                            overlay_path.write_text(json.dumps(staged_contents), encoding="utf-8")
                            bridge_env["ORCHESTRATOR_STAGED_OVERLAY"] = str(overlay_path)
                        client = ACPProcess(
                            bridge_cmd,
                            project,
                            timeout=bridge_timeout,
                            env=bridge_env,
                            model=cline_cloud_canonical.model,
                            provider=cline_cloud_bridge_provider,
                            explicit_destination=external_destination,
                            require_permission_callback=True,
                            auto_approve=auto_approve,
                            read_only=read_only,
                        )
                        try:
                            result = _attach_callbacks_and_run(client)
                        finally:
                            overlay_path.unlink(missing_ok=True)
                    elif cline_primary_err is not None:
                        raise cline_primary_err
                    else:
                        assert cline_result is not None
                        result = cline_result
            else:
                in_review = os.environ.get("ORCHESTRATOR_STAGED_REVIEW") == "1" and not read_only
                if in_review and external_destination:
                    raise OrchestratorError(f"{agent.get('label', name)} can only edit inside the workspace in review mode")
                if in_review and provider == "github":
                    cmd = [*cmd, *COPILOT_REVIEW_ARGS]
                client = (functools.partial(ReviewCopyProcess, staged=staged_contents) if in_review else ACPProcess)(
                    cmd,
                    project,
                    timeout=agent_timeout,
                    explicit_destination=external_destination,
                    auto_approve=auto_approve,
                    read_only=read_only,
                )
                result = _attach_callbacks_and_run(client)
            if result.get("model_request_sent") and active_editor_buffer_included:
                sent_agents = list(state.get("editor_buffer_sent_to_agents", []))
                if name not in sent_agents:
                    sent_agents.append(name)
                    state["editor_buffer_sent_to_agents"] = sent_agents
            raw_res_text = result.get("text", "")
            try:
                import acp_provider_bridge
                if hasattr(acp_provider_bridge, "clean_chat_response_text"):
                    raw_res_text = acp_provider_bridge.clean_chat_response_text(raw_res_text) or raw_res_text
            except Exception:
                pass
            if UI_MODE and not getattr(client, "text_chunks", None) and raw_res_text:
                print(raw_res_text, flush=True)
            attempt["response"] = redacted_error(raw_res_text)
            attempt["drafts"] = [redacted_error(d)[:4000] for d in getattr(client, "drafts", None) or []]
            raw_staged_map = {
                p: text for p, text in (getattr(client, "staged_contents", None) or {}).items()
                if not project_tests.is_runtime_cache(p)
            }
            filtered_staged_map = response_grounding.filter_noop_staged_contents(project, raw_staged_map)
            staged_contents.update(filtered_staged_map)
            for p_drop in set(raw_staged_map) - set(filtered_staged_map):
                staged_contents.pop(p_drop, None)
            attempt["staged_files"] = response_grounding.filter_noop_file_entries(
                project,
                [p for p in result.get("staged_files") or [] if not project_tests.is_runtime_cache(p)],
                staged_contents=raw_staged_map or staged_contents,
            )
            attempt["files_read"] = list(result.get("files_read") or [])
            attempt["model_request_sent"] = bool(result.get("model_request_sent", True))
            attempt["agent_request_completed"] = bool(
                result.get("agent_request_completed", bool(result.get("stop_reason") or result.get("result")))
            )
            attempt["agent_response_received"] = bool(
                result.get("agent_response_received", bool(attempt["response"]))
            )
            attempt["acp_result"] = result.get("result", {})
            attempt["session_id"] = result.get("session_id")
            attempt["stop_reason"] = result.get("stop_reason")
            attempt["finish_reason"] = result.get("finish_reason")
            attempt["error_category"] = result.get("error_category")
            attempt["error_summary"] = redacted_error(str(result.get("error_summary") or ""))[:400] if result.get("error_summary") else None
            attempt["status_code"] = result.get("status_code")
            attempt["retry_after"] = result.get("retry_after")
            attempt["provider_usage_metadata"] = result.get("metering", [])
            attempt["protocol_events"] = result.get("protocol_events") or []
            existing_perms = list(attempt.get("permission_events", []))
            for p in (result.get("permission_events") or []):
                if isinstance(p, dict) and p not in existing_perms:
                    existing_perms.append(p)
            if client is not None and getattr(client, "permission_events", None):
                for p in client.permission_events:
                    if isinstance(p, dict) and p not in existing_perms:
                        existing_perms.append(p)
            attempt["permission_events"] = existing_perms
            attempt["stderr"] = redacted_error("\n".join(result.get("stderr", [])))[-4000:]
            tool_events = [
                event for event in attempt["protocol_events"]
                if event.get("kind") in {"tool_call", "tool_call_update"}
            ]
            attempt["tool_use_observed"] = bool(tool_events)
            attempt["tool_protocol_completion_reported"] = any(
                str(event.get("tool_status", "")).lower() in {"completed", "complete", "success", "done"}
                for event in tool_events
            )
            for permission in attempt["permission_events"]:
                if not isinstance(permission, dict):
                    continue
                if permission.get("decision") == "approved_once":
                    record_event(
                        state,
                        "tool_permission_approved_once",
                        agent_name=name,
                        provider=provider,
                        model_id=model_id,
                        sanitized_reason=permission.get("tool_title") or "One tool action approved.",
                    )
            response = attempt["response"]
            safe, blast_err = check_and_enforce_blast_radius(project, baseline_deleted_lines)
            if not safe:
                attempt["outcome"] = "needs_user"
                attempt["error"] = redacted_error(blast_err)
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                state["attempts"].append(attempt)
                state["status"] = "needs_user"
                save_state(state)
                if not UI_MODE:
                    print(
                        "\nPaused for blast-radius review. No files were reverted. "
                        "Inspect the project diff before resuming."
                    )
                return 2

            if result.get("approval_pending"):
                pending_command = redacted_error(
                    str(result.get("pending_permission_command") or "Agent requested a tool action.")
                )[:2000]
                attempt["outcome"] = "needs_user"
                attempt["error"] = (
                    "A one-time tool approval is required, but this integration has no user approval surface. "
                    "No tool action was executed. Continue in Orchestrator Chat to review it."
                )
                attempt["pending_tool_action"] = pending_command
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                state["attempts"].append(attempt)
                state["status"] = "needs_user"
                state["pending_approval"] = {
                    "stage": "tool_action",
                    "agent": name,
                    "detail": pending_command,
                    "no_action_executed": True,
                }
                state.pop("active_agent", None)
                state.pop("active_agent_label", None)
                state.pop("active_attempt_number", None)
                state.pop("active_agent_started_at", None)
                state.pop("active_agent_provider", None)
                state.pop("active_agent_model_id", None)
                record_event(
                    state,
                    "approval_pending",
                    agent_name=name,
                    provider=provider,
                    model_id=model_id,
                    sanitized_reason="This integration cannot collect one-time tool approval; no action was executed.",
                )
                save_state(state)
                if not UI_MODE:
                    print(
                        "\nA tool action needs one-time approval. This integration cannot collect it, "
                        "so no action was executed and no fallback agent was started. Use Orchestrator Chat."
                    )
                return 2

            if result.get("safety_blocked"):
                attempt["outcome"] = "safety_blocked"
                attempt["error"] = (
                    "Command safety guard blocked a tool request; "
                    "the run stopped without switching agents."
                )
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                state["attempts"].append(attempt)
                state["status"] = "stopped_by_safety_guard"
                state.pop("active_agent", None)
                state.pop("active_agent_label", None)
                state.pop("active_attempt_number", None)
                state.pop("active_agent_started_at", None)
                state.pop("active_agent_provider", None)
                state.pop("active_agent_model_id", None)
                record_event(
                    state,
                    "safety_blocked",
                    agent_name=name,
                    provider=provider,
                    model_id=model_id,
                    sanitized_reason="Command safety guard blocked a tool request; fallback stopped.",
                )
                save_state(state)
                if not UI_MODE:
                    print(
                        "\nStopped because the command safety guard blocked a request. "
                        "No other agent will be used to bypass the block."
                    )
                return 2

            if result.get("user_denied"):
                attempt["outcome"] = "user_denied"
                attempt["error"] = "A tool permission was denied; the orchestrator will not bypass the denial by switching agents."
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                state["attempts"].append(attempt)
                state["status"] = "stopped_by_user_denial"
                state.pop("active_agent", None)
                state.pop("active_agent_label", None)
                state.pop("active_attempt_number", None)
                state.pop("active_agent_started_at", None)
                state.pop("active_agent_provider", None)
                state.pop("active_agent_model_id", None)
                record_event(
                    state,
                    "user_denied",
                    agent_name=name,
                    provider=provider,
                    model_id=model_id,
                    sanitized_reason="A tool permission was denied; fallback stopped.",
                )
                save_state(state)
                if not UI_MODE:
                    print("\nStopped because you denied a tool permission. No other agent will be used to bypass that decision.")
                return 2

            outcome, classification_error = classify_agent_response(
                response,
                result.get("stop_reason"),
                result.get("stderr", []),
                finish_reason=result.get("finish_reason"),
                error_category=result.get("error_category"),
                status_code=result.get("status_code"),
            )
            if outcome == "needs_user" and classification_error == "Agent response contains no substantive explanation alongside completion marker":
                if attempt.get("tool_use_observed") or attempt.get("tool_protocol_completion_reported"):
                    outcome = "complete"
                    classification_error = None
            is_auto_run = bool(auto_approve or GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1")
            has_safety_or_paid_violation = bool(
                re.search(r"(?i)(CRITICAL SAFETY VIOLATION|non[- ]zero cost)", response + "\n" + str(classification_error or ""))
                or result.get("user_denied")
                or result.get("safety_blocked")
                or result.get("approval_pending")
            )
            if outcome == "needs_user" and is_auto_run and not has_safety_or_paid_violation:
                if response.strip():
                    if (
                        len(response.strip()) > 40
                        or attempt.get("tool_use_observed")
                        or attempt.get("tool_protocol_completion_reported")
                        or "ORCHESTRATOR_STATUS" in response.upper()
                        or result.get("stop_reason") in {"end_turn", "completed", "stop"}
                    ):
                        outcome = "complete"
                        classification_error = None
                    elif cross_agent_fallback_permitted:
                        outcome = "handoff"
                        classification_error = classification_error or "Auto-handoff in unattended cascade."
                elif cross_agent_fallback_permitted:
                    outcome = "handoff"
                    classification_error = classification_error or "Empty response under auto-approve; handing off."
            if outcome == "complete" and not (
                attempt.get("agent_process_started")
                and attempt.get("model_request_sent")
                and attempt.get("agent_request_completed")
                and attempt.get("agent_response_received")
            ):
                if is_auto_run and cross_agent_fallback_permitted and not has_safety_or_paid_violation:
                    outcome = "handoff"
                    classification_error = "Completion status lacked full process/request evidence; handing off."
                else:
                    outcome = "needs_user"
                    classification_error = "Completion status lacked process, request, and response evidence."
            file_verification = None
            staged_files = list(attempt.get("staged_files") or [])
            if (
                outcome == "complete"
                and target_file
                and target_resolver
                and target_ctx.get("requires_file_creation")
            ):
                file_verification = target_resolver.verify_target_file_change(
                    target_file,
                    state.get("target_file_baseline"),
                )
                if not file_verification.get("verified") and staged_files:
                    # Changes were staged in-memory for user Accept/Reject review
                    target_name = Path(target_file).name.lower()
                    if any(Path(sf).name.lower() == target_name for sf in staged_files):
                        file_verification = {
                            **file_verification,
                            "verified": True,
                            "staged": True,
                            "detail": "File changes staged for user review.",
                        }
                attempt["file_verification"] = file_verification
                attempt["file_editing_verified"] = bool(file_verification.get("verified"))
                target_ctx["file_verification"] = file_verification
                if not file_verification.get("verified"):
                    if is_auto_run and cross_agent_fallback_permitted and current_idx + 1 < len(agents):
                        outcome = "handoff"
                        classification_error = (
                            "Intended file change could not be verified yet; handing off to next cascade agent: "
                            + str(file_verification.get("error") or "unknown verification failure")
                        )
                    else:
                        outcome = "needs_user"
                        classification_error = (
                            "The agent reported completion, but the intended file change could not be verified: "
                            + str(file_verification.get("error") or "unknown verification failure")
                        )
            post_attempt_workspace = capture_state(project)
            if not read_only:
                attempt_baseline_workspace = without_runtime_caches(attempt_baseline_workspace)
                post_attempt_workspace = without_runtime_caches(post_attempt_workspace)
            has_workspace_changes, change_desc, is_uncertain = detect_workspace_changes(
                attempt_baseline_workspace, post_attempt_workspace
            )
            if (
                outcome in {"complete", "failed", "handoff"}
                and not (staged_files or has_workspace_changes or attempt.get("tool_use_observed"))
                and not result.get("error_category")
                and provider_streaming.is_empty_agent_text(response)
            ):
                # Printed tool-call JSON that nothing executed is not an answer.
                outcome = "failed"
                attempt["error_category"] = "empty_response"
                if not str(classification_error or "").startswith("EMPTY_RESPONSE"):
                    classification_error = (
                        f"EMPTY_RESPONSE: {model_id} returned no usable answer and made no file edits"
                    )
                attempt["error_summary"] = classification_error[:400]
            if (
                outcome == "complete"
                and not read_only
                and not is_evaluation_run
                and not (staged_files or has_workspace_changes or staged_contents or applied_edits)
                and not attempt.get("file_editing_verified")
                and not any(a.get("staged_files") or a.get("file_editing_verified") for a in state["attempts"])
                and claims_missing_edits(
                    str(state.get("original_task") or task), response, attempt.get("permission_events") or [])
            ):
                # Whatever the answer says, no file was changed or staged, so the next agent has to do the work.
                outcome = "failed"
                attempt["error_category"] = NO_EDITS_PRODUCED
                classification_error = "NO_EDITS_PRODUCED: the agent described a change, but no file was edited or staged"
                attempt["error_summary"] = classification_error
            applied_edits = applied_edits or has_workspace_changes
            if staged_files and not has_workspace_changes:
                change_desc = f"{len(staged_files)} file(s) staged for review"
            staged_and_done = (
                outcome == "handoff"
                and isinstance(client, ReviewCopyProcess)
                and bool(staged_files)
                and not is_uncertain
                and not attempt.get("error_category")
                and result.get("stop_reason") == "end_turn"
            )
            if staged_and_done:
                # It ended by itself with its edits staged. It asks for another agent because it may not run
                # commands in review mode, and no other agent may either. The project's tests judge the edits below.
                attempt["original_outcome"] = outcome
                outcome, classification_error = "complete", None
            attempt["outcome"] = outcome
            attempt["error"] = classification_error

            # Scan all newly added or modified .py files (plus any carried-over broken files) via validator.verify_python_syntax()
            changed_py_files = collect_changed_python_files(
                project,
                attempt_baseline_workspace,
                post_attempt_workspace,
                explicit_target=target_file,
            )
            if pending_broken_py_files:
                seen_py = {p.resolve(strict=False) for p in changed_py_files}
                for p_b in sorted(pending_broken_py_files):
                    if p_b.exists() and p_b.is_file() and p_b.resolve(strict=False) not in seen_py:
                        changed_py_files.append(p_b)
                        seen_py.add(p_b.resolve(strict=False))
            syntax_failures = scan_python_syntax_failures(changed_py_files) if changed_py_files else []
            if changed_py_files:
                attempt["python_syntax_checked"] = [str(p) for p in changed_py_files]
            if syntax_failures:
                pending_broken_py_files = {Path(item["path"]) for item in syntax_failures}
                attempt["python_syntax_failures"] = syntax_failures
                if isinstance(file_verification, dict):
                    file_verification["syntax_valid"] = False
                    file_verification["syntax_error"] = syntax_failures[0]["traceback"]
                if syntax_repair_attempts < 1:
                    syntax_repair_attempts += 1
                    prior_outcome_for_syntax = outcome
                    handoff_note = build_syntax_repair_handoff_note(name, syntax_failures)
                    attempt["outcome"] = "handoff"
                    attempt["syntax_auto_repair_triggered"] = True
                    attempt["error"] = (
                        f"Python syntax error in {syntax_failures[0]['path']} "
                        f"(line {syntax_failures[0]['line']}); triggering 1-turn auto-repair pass."
                    )
                    attempt["finished_at"] = now_iso()
                    attempt["post_task_git_snapshot"] = git_snapshot(project)
                    state["attempts"].append(attempt)
                    record_event(
                        state,
                        "syntax_validation_failed_auto_repair",
                        agent_name=name,
                        provider=provider,
                        model_id=model_id,
                        sanitized_reason=attempt["error"],
                    )
                    state.pop("active_agent", None)
                    state.pop("active_agent_label", None)
                    state.pop("active_attempt_number", None)
                    state.pop("active_agent_started_at", None)
                    state.pop("active_agent_provider", None)
                    state.pop("active_agent_model_id", None)
                    save_state(state)
                    repair_on_current = (
                        prior_outcome_for_syntax == "complete"
                        or (current_idx + 1 >= len(agents) and prior_outcome_for_syntax != "provider_failure")
                    )
                    if repair_on_current:
                        agent_idx = current_idx
                        pending_syntax_self_heal = True
                        if not UI_MODE:
                            print(
                                f"\n[SYNTAX SELF-HEALING] Validation failed in {syntax_failures[0]['path']} "
                                f"(line {syntax_failures[0]['line']}). Triggering 1-turn auto-repair pass on {name}."
                            )
                    else:
                        if not UI_MODE:
                            print(
                                f"\n[SYNTAX SELF-HEALING] Validation failed in {syntax_failures[0]['path']} "
                                f"(line {syntax_failures[0]['line']}). Handing off 1-turn auto-repair pass to next cascade agent."
                            )
                    continue
                outcome = "needs_user"
                classification_error = (
                    f"Python syntax validation failed after auto-repair pass in '{syntax_failures[0]['path']}' "
                    f"(line {syntax_failures[0]['line']}): {syntax_failures[0]['traceback']}"
                )
                attempt["outcome"] = outcome
                attempt["error"] = classification_error
            else:
                pending_broken_py_files.clear()
                if isinstance(file_verification, dict) and target_file and target_file.suffix.lower() == ".py":
                    file_verification["syntax_valid"] = True
                    file_verification["syntax_error"] = ""

            # The agent says it is done, so let the project's own tests judge the edits.
            test_result = None
            if outcome == "complete" and tests_enabled:
                hashes_now = compute_workspace_file_hashes(project)
                test_result = edit_tests.check(
                    staged_contents,
                    [p for p in {**pre_run_hashes, **hashes_now} if pre_run_hashes.get(p) != hashes_now.get(p)],
                )
            if test_result is not None:
                finish_test_step(test_result)
                test_text = redacted_error(project_tests.describe(test_result))
                attempt["post_edit_tests"] = {
                    "status": test_result.status,
                    "command": test_result.command,
                    "summary": test_result.summary,
                    "failures": test_result.failures[:20],
                    "seconds": round(test_result.seconds, 1),
                }
                if edit_tests.failing:
                    note = redacted_error(edit_tests.repair_note())
                    if edit_tests.repairs < 1:
                        edit_tests.repairs += 1
                        attempt["outcome"] = "handoff"
                        attempt["error"] = f"{test_text.splitlines()[0]} Starting one repair attempt."
                        attempt["finished_at"] = now_iso()
                        attempt["post_task_git_snapshot"] = git_snapshot(project)
                        state["attempts"].append(attempt)
                        state["handoff_checkpoint"] = {
                            **build_handoff_checkpoint(
                                goal=str(state.get("original_task") or task),
                                previous_agent=name,
                                previous_outcome="tests failed",
                                last_failure_reason=test_text.splitlines()[0],
                                response=response,
                                staged_files=staged_files,
                                baseline_ws=attempt_baseline_workspace,
                                post_ws=post_attempt_workspace,
                                prior_checkpoint=state.get("handoff_checkpoint"),
                                target_file=target_file,
                                change_desc=change_desc,
                                files_read=attempt.get("files_read"),
                            ),
                            "failing_tests": note,
                        }
                        record_event(
                            state, "post_edit_tests_failed_repair", agent_name=name, provider=provider,
                            model_id=model_id, sanitized_reason=attempt["error"],
                        )
                        for key in (
                            "active_agent", "active_agent_label", "active_attempt_number", "active_agent_started_at",
                            "active_agent_provider", "active_agent_model_id",
                        ):
                            state.pop(key, None)
                        save_state(state)
                        _emit_ui_event({"type": "answer_reset"})
                        if not UI_MODE:
                            print(f"\n{test_text}\nGiving {name} one repair attempt.")
                        agent_idx = current_idx
                        pending_syntax_self_heal = True
                        continue
                    state["handoff_checkpoint"] = {**(state.get("handoff_checkpoint") or {}), "failing_tests": note}
                    next_agent = _find_next_eligible_agent(
                        agents, current_idx, attempted_names | {name}, exhausted_provider_pools,
                        circuit_store if enable_circuit_breaker else None, skip_reason,
                    ) if cross_agent_fallback_permitted and edit_tests.handoffs < 1 else None
                    if next_agent is not None:
                        edit_tests.handoffs += 1
                        outcome = "handoff"
                        attempt["error_category"] = "tests_failed"
                        attempt["error_summary"] = classification_error = (
                            f"Tests still fail after one repair attempt ({test_result.summary})"
                        )
                    else:
                        outcome = "needs_user"
                        classification_error = f"Tests still fail ({test_result.summary}); stopped for user review."
                        test_text = f"{FAILING_TESTS_TEXT} {test_text}"
                    attempt["outcome"], attempt["error"] = outcome, classification_error
                if outcome != "handoff":
                    tell_test_result(test_text)
                    attempt["response"] = f"{attempt['response']}\n\n{test_text}".strip()

            if staged_and_done and outcome == "complete":
                tell_test_result(REVIEW_COMMANDS_TEXT)
                attempt["response"] = f"{attempt['response']}\n\n{REVIEW_COMMANDS_TEXT}".strip()

            # Deterministic post-execution grounding guard before finalizing any assistant response.
            if outcome in {"complete", "needs_user"} and attempt.get("response"):
                disk_mod_now: list[str] = []
                if has_workspace_changes and not is_uncertain:
                    try:
                        hashes_ground = compute_workspace_file_hashes(project)
                        disk_mod_now = [k for k, v in hashes_ground.items() if pre_run_hashes.get(k) != v]
                    except Exception:
                        disk_mod_now = []
                grounding = _reconcile_grounding(
                    str(attempt.get("response") or ""),
                    state,
                    project,
                    attempt=attempt,
                    staged_contents=staged_contents,
                    real_disk_files=disk_mod_now,
                    edit_mode=not read_only and not is_evaluation_run,
                    task=str(state.get("original_task") or task),
                )
                if grounding.modified:
                    attempt["response"] = grounding.text
                if (
                    outcome == "complete"
                    and not read_only
                    and not is_evaluation_run
                    and grounding.failover_category == PARTIAL_EDITS_MISSING
                    and cross_agent_fallback_permitted
                    and not state.get("_partial_edits_handoff_used")
                ):
                    next_for_partial = _find_next_eligible_agent(
                        agents, current_idx, attempted_names | {name}, exhausted_provider_pools,
                        circuit_store if enable_circuit_breaker else None, skip_reason,
                    )
                    if next_for_partial is not None:
                        state["_partial_edits_handoff_used"] = True
                        outcome = "handoff"
                        attempt["error_category"] = PARTIAL_EDITS_MISSING
                        classification_error = (
                            "PARTIAL_EDITS_MISSING: response claimed edits to missing file(s): "
                            + ", ".join(grounding.missing_requested_files)
                        )
                        attempt["error_summary"] = classification_error[:400]
                        attempt["outcome"] = outcome
                        attempt["error"] = classification_error
                if outcome in {"complete", "needs_user"} and UI_MODE and grounding.modified:
                    _emit_ui_event({"type": "answer_reset"})
                    _print_agent_text(f"{attempt['response']}\n")

            # Record provider diagnostics, pool exhaustion, and CircuitBreakerStore
            # BEFORE overwriting outcome = "handoff" when partial workspace edits exist.
            circuit_recorded = False
            if outcome in {"provider_failure", "failed", "handoff"}:
                had_tool_approval = (
                    attempt.get("has_approved_tool_action", False)
                    or any(
                        isinstance(p, dict) and p.get("decision") == "approved_once"
                        for p in attempt.get("permission_events", [])
                    )
                )
                outcome, classification_error, checkpoint_note, circuit_recorded = record_attempt_failure_and_checkpoint(
                    state=state,
                    attempt=attempt,
                    agent=agent,
                    result=result,
                    outcome=outcome,
                    classification_error=classification_error,
                    has_workspace_changes=has_workspace_changes,
                    change_desc=change_desc,
                    is_uncertain=is_uncertain,
                    had_tool_approval=had_tool_approval,
                    staged_files=staged_files,
                    auto_approve=auto_approve,
                    enable_midstream_relay=enable_midstream_relay,
                    enable_circuit_breaker=enable_circuit_breaker,
                    circuit_store=circuit_store,
                    exhausted_provider_pools=exhausted_provider_pools,
                    quota_group=quota_group,
                    attempt_baseline_workspace=attempt_baseline_workspace,
                    post_attempt_workspace=post_attempt_workspace,
                    target_file=target_file,
                    ui_mode=UI_MODE,
                )
                if checkpoint_note:
                    handoff_note = checkpoint_note

            if outcome == "failed":
                event_kinds = sorted({str(event.get("kind", "unknown")) for event in result.get("protocol_events", [])})
                suffix = f"; updates={', '.join(event_kinds)}" if event_kinds else ""
                if not UI_MODE:
                    print(f"\n{name} ended without assistant text (stopReason={result.get('stop_reason')}{suffix}). Capturing diagnostics and trying next eligible agent.")
            elif outcome == "needs_user":
                if not UI_MODE:
                    print("\nAgent did not clearly mark the task complete. Safely stopping for user review.")
            elif outcome == "handoff":
                if not UI_MODE:
                    print(f"\n{name} requested handoff; capturing structured checkpoint before next agent.")
            if outcome in {"provider_failure", "failed", "handoff"}:
                note_stall(provider, attempt.get("error_category"))
                if UI_MODE:
                    print(json.dumps({
                        "type": "agent_progress",
                        "summary": f"⚡ `{name}` handed off ({outcome}) — switching to next agent in cascade..."
                    }, ensure_ascii=False), flush=True)
                    concise_reason = _format_concise_provider_reason(
                        attempt.get("status_code"),
                        attempt.get("error_category"),
                        attempt.get("error_summary"),
                        str(classification_error or outcome),
                    )
                    has_error = (
                        outcome in {"provider_failure", "failed"}
                        or attempt.get("status_code")
                        or attempt.get("error_summary")
                    )
                    emit_handoff(
                        current_idx, name, provider, model_id, concise_reason, attempt.get("status_code"),
                        (attempt.get("error_category") or outcome) if has_error else None,
                    )
                record_event(
                    state,
                    "agent_handoff_started",
                    agent_name=name,
                    provider=provider,
                    model_id=model_id,
                    current_status=outcome,
                    sanitized_reason=classification_error or "Agent requested a handoff.",
                    handoff_info={
                        "previous_outcome": outcome,
                        "original_outcome": attempt.get("original_outcome", outcome),
                        "context_preserved": True,
                        "previous_response_captured": bool(response),
                        "checkpoint_saved": bool(state.get("handoff_checkpoint")),
                    },
                )
            attempt["finished_at"] = now_iso()
            try:
                start_dt = datetime.fromisoformat(str(attempt["started_at"]).replace("Z", "+00:00"))
                finish_dt = datetime.fromisoformat(str(attempt["finished_at"]).replace("Z", "+00:00"))
                attempt["duration_seconds"] = max(0.0, (finish_dt - start_dt).total_seconds())
            except (KeyError, TypeError, ValueError):
                attempt["duration_seconds"] = None
            attempt["post_task_git_snapshot"] = (
                last_snapshot if read_only and not has_workspace_changes else git_snapshot(project)
            )
            state["attempts"].append(attempt)
            if circuit_store is not None and enable_circuit_breaker:
                if outcome == "complete":
                    circuit_store.record_success(provider, model_id, quota_group)
                elif (
                    outcome in {"failed", "provider_failure"}
                    and not circuit_recorded
                    and attempt.get("error_category") != NO_EDITS_PRODUCED
                ):
                    circuit_failure = circuit_store.record_failure(
                        provider,
                        model_id,
                        attempt.get("provider_diagnostic") or classification_error or outcome,
                        quota_group,
                    )
                    attempt["circuit_breaker"] = circuit_failure
            # Clear active_agent now that this attempt is finished
            state.pop("active_agent", None)
            state.pop("active_agent_label", None)
            state.pop("active_attempt_number", None)
            state.pop("active_agent_started_at", None)
            state.pop("active_agent_provider", None)
            state.pop("active_agent_model_id", None)
            save_state(state)
            if outcome == "complete":
                state["status"] = "evaluation_completed" if is_evaluation_run else "completed"
                state["completed_at"] = now_iso()
                if show_relay_badge:
                    prior_attempts = [
                        a for a in state.get("attempts", [])
                        if a.get("outcome") in {"failed", "provider_failure", "handoff"} and a.get("agent") != name
                    ]
                    if prior_attempts:
                        first_agent_label = prior_attempts[0].get("label") or prior_attempts[0].get("agent")
                        current_label = agent.get("label", name)
                        badge = f"\n\n---\n⚡ *Orchestrator Relay: Started by [{first_agent_label}] ➔ Completed by [{current_label}]*"
                        if attempt.get("response") and badge not in attempt["response"]:
                            attempt["response"] += badge
                            state["final_response"] = attempt["response"]
                try:
                    post_run_hashes = compute_workspace_file_hashes(project)
                    run_modified_files = [k for k, v in post_run_hashes.items() if pre_run_hashes.get(k) != v]
                    state["run_modified_files"] = run_modified_files
                except Exception:
                    pass
                save_state(state)
                record_event(state, "agent_attempt_completed", agent_name=name, provider=provider, model_id=model_id)
                record_event(state, "run_completed", agent_name=name, provider=provider, model_id=model_id)
                if is_evaluation_run and UI_MODE:
                    print(json.dumps({"type": "evaluation_completed", "agent": name, "fallback_permitted": False}), flush=True)
                if target_resolver and target_ctx:
                    verified_summary = target_resolver.format_destination_summary(
                        target_ctx,
                        before_exec=False,
                        verification=file_verification,
                    )
                    if UI_MODE:
                        print(json.dumps({"type": "target_verified", "summary": verified_summary}), flush=True)
                    else:
                        print(f"\n{verified_summary}")
                if UI_MODE:
                    changed = extract_changed_files(project, target_ctx, staged_contents=staged_contents)
                    print(json.dumps({"type": "files_changed", "files": changed}), flush=True)
                if not UI_MODE:
                    if is_evaluation_run:
                        print(f"\n[EVALUATION COMPLETE] Evaluation task marked complete by {name}. Review its output and git diff before accepting changes.")
                    else:
                        print(f"\nTask marked complete by {name}. Review its output and git diff before accepting changes.")
                return 0
            if outcome == "needs_user":
                state["status"] = "needs_user"
                if attempt.get("error_category"):
                    record_terminal_failure(state)
                save_state(state)
                if target_resolver and target_ctx:
                    destination_summary = target_resolver.format_destination_summary(
                        target_ctx,
                        before_exec=False,
                        verification=file_verification,
                    )
                    if UI_MODE:
                        print(json.dumps({"type": "target_verified", "summary": destination_summary}), flush=True)
                    else:
                        print(f"\n{destination_summary}")
                if UI_MODE:
                    changed = extract_changed_files(project, target_ctx, staged_contents=staged_contents)
                    if changed:
                        print(json.dumps({"type": "files_changed", "files": changed}), flush=True)
                if not UI_MODE:
                    print(f"\nPaused. Current progress and handoff context saved to {STATE_DIR / 'latest.json'}")
                return 2
        except (OrchestratorError, OSError, subprocess.SubprocessError, BrokenPipeError, EOFError) as exc:
            attempt["error"] = redacted_error(str(exc))
            attempt["error_category"] = "timeout" if isinstance(exc, ACPTimeoutError) else "exception"
            note_stall(provider, attempt["error_category"])
            # Keep what the agent had already sent, read and staged before it failed.
            attempt["response"] = redacted_error("".join(getattr(client, "text_chunks", None) or []))
            attempt["staged_files"] = list(getattr(client, "staged_files", None) or [])
            attempt["files_read"] = list(getattr(client, "files_read", None) or [])
            staged_contents.update(getattr(client, "staged_contents", None) or {})
            # Harvest live client permission events immediately before any classification or failover
            if client is not None and getattr(client, "permission_events", None):
                for ev in client.permission_events:
                    if isinstance(ev, dict) and ev not in attempt.setdefault("permission_events", []):
                        attempt["permission_events"].append(ev)
            if getattr(client, "model_request_sent", False) and active_editor_buffer_included:
                sent_agents = list(state.get("editor_buffer_sent_to_agents", []))
                if name not in sent_agents:
                    sent_agents.append(name)
                    state["editor_buffer_sent_to_agents"] = sent_agents
            # Clear active_agent on exception too
            state.pop("active_agent", None)
            state.pop("active_agent_label", None)
            state.pop("active_attempt_number", None)
            state.pop("active_agent_started_at", None)
            state.pop("active_agent_provider", None)
            state.pop("active_agent_model_id", None)
            safe, blast_err = check_and_enforce_blast_radius(project, baseline_deleted_lines)
            if not safe:
                attempt["outcome"] = "needs_user"
                attempt["error"] = redacted_error(str(exc) + "\n" + blast_err)
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                state["attempts"].append(attempt)
                state["status"] = "needs_user"
                save_state(state)
                if not UI_MODE:
                    print(
                        "\nPaused for blast-radius review after an agent error. "
                        "No files were reverted; inspect the diff before resuming."
                    )
                return 2

            post_exc_workspace = capture_state(project)
            has_exc_changes, exc_change_desc, exc_uncertain = detect_workspace_changes(
                attempt_baseline_workspace, post_exc_workspace
            )
            applied_edits = applied_edits or has_exc_changes
            if attempt["staged_files"] and not has_exc_changes:
                exc_change_desc = f"{len(attempt['staged_files'])} file(s) staged for review"
            if (has_exc_changes or pending_broken_py_files) and syntax_repair_attempts < 1:
                exc_changed_py = collect_changed_python_files(
                    project,
                    attempt_baseline_workspace,
                    post_exc_workspace,
                    explicit_target=target_file,
                )
                if pending_broken_py_files:
                    seen_exc_py = {p.resolve(strict=False) for p in exc_changed_py}
                    for p_b in sorted(pending_broken_py_files):
                        if p_b.exists() and p_b.is_file() and p_b.resolve(strict=False) not in seen_exc_py:
                            exc_changed_py.append(p_b)
                            seen_exc_py.add(p_b.resolve(strict=False))
                exc_syntax_failures = scan_python_syntax_failures(exc_changed_py) if exc_changed_py else []
                if exc_syntax_failures:
                    pending_broken_py_files = {Path(item["path"]) for item in exc_syntax_failures}
                    syntax_repair_attempts += 1
                    handoff_note = build_syntax_repair_handoff_note(name, exc_syntax_failures)
                    attempt["outcome"] = "handoff"
                    attempt["syntax_auto_repair_triggered"] = True
                    attempt["python_syntax_failures"] = exc_syntax_failures
                    attempt["error"] = redacted_error(
                        f"{exc}\nSyntaxError in {exc_syntax_failures[0]['path']} "
                        f"(line {exc_syntax_failures[0]['line']}); handing off for 1-turn auto-repair."
                    )
                    attempt["finished_at"] = now_iso()
                    attempt["post_task_git_snapshot"] = git_snapshot(project)
                    state["attempts"].append(attempt)
                    save_state(state)
                    if not UI_MODE:
                        print(
                            f"\n[SYNTAX SELF-HEALING] Agent error left invalid syntax in {exc_syntax_failures[0]['path']}. "
                            "Handing off 1-turn auto-repair pass to next cascade agent."
                        )
                    continue
            had_exc_tool_approval = (
                attempt.get("has_approved_tool_action", False)
                or any(
                    isinstance(p, dict) and p.get("decision") == "approved_once"
                    for p in attempt.get("permission_events", [])
                )
            )
            is_auto_run_exc = bool(auto_approve or GLOBAL_AUTO_APPROVE or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1")
            if has_exc_changes or pending_broken_py_files or exc_uncertain or had_exc_tool_approval:
                reason_detail = exc_change_desc
                if had_exc_tool_approval and not has_exc_changes:
                    reason_detail = "tool action was approved; potential side-effect cannot be ruled out"
                if is_auto_run_exc and cross_agent_fallback_permitted and not is_evaluation_run:
                    attempt["original_outcome"] = "failed"
                    attempt["outcome"] = "handoff"
                    attempt["error"] = redacted_error(
                        f"{exc}\nPartial modifications detected ({reason_detail}); failing over to next cascade agent."
                    )
                    if circuit_store is not None and enable_circuit_breaker and attempt.get("agent_process_started"):
                        attempt["circuit_breaker"] = circuit_store.record_failure(
                            provider, model_id, str(exc), quota_group
                        )
                    checkpoint = build_handoff_checkpoint(
                        goal=str(state.get("original_task") or state.get("task") or ""),
                        previous_agent=name,
                        previous_outcome="failed",
                        last_failure_reason=redacted_error(str(exc)),
                        response=str(attempt.get("response") or ""),
                        staged_files=list(attempt.get("staged_files") or []),
                        baseline_ws=attempt_baseline_workspace,
                        post_ws=post_exc_workspace,
                        prior_checkpoint=state.get("handoff_checkpoint"),
                        target_file=target_file,
                        change_desc=reason_detail,
                        files_read=attempt["files_read"],
                    )
                    state["handoff_checkpoint"] = checkpoint
                    handoff_note = format_handoff_checkpoint_for_prompt(checkpoint)
                    attempt["finished_at"] = now_iso()
                    attempt["post_task_git_snapshot"] = git_snapshot(project)
                    state["attempts"].append(attempt)
                    save_state(state)
                    if UI_MODE:
                        print(json.dumps({
                            "type": "agent_progress",
                            "summary": f"⚡ `{name}` handed off — switching to next agent in cascade..."
                        }, ensure_ascii=False), flush=True)
                        exc_reason = _format_concise_provider_reason(None, "exception", attempt.get("error") or str(exc))
                        emit_handoff(
                            current_idx, name, provider, model_id, exc_reason, None, attempt["error_category"]
                        )
                    continue
                attempt["outcome"] = "needs_user"
                attempt["error"] = redacted_error(
                    f"{exc}\nPartial modifications detected: {reason_detail}. "
                    "Automatic failover paused for user review; no files were reverted."
                )
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                state["attempts"].append(attempt)
                state["status"] = "needs_user"
                save_state(state)
                if not UI_MODE:
                    print(
                        "\nPaused for user review: workspace modifications were detected during an interrupted or failed agent run. "
                        "No files were reverted; inspect the diff before resuming."
                    )
                return 2
            if getattr(client, "authentication_required", False):
                attempt["authentication_required"] = True
                attempt["authentication_methods"] = [
                    str(item.get("name") or item.get("methodId") or item.get("id") or "")[:100]
                    for item in getattr(client, "authentication_methods", [])
                    if isinstance(item, dict)
                ][:8]
                attempt["finished_at"] = now_iso()
                attempt["post_task_git_snapshot"] = git_snapshot(project)
                if is_auto_run_exc and cross_agent_fallback_permitted and not is_evaluation_run:
                    attempt["outcome"] = "failed"
                    state["attempts"].append(attempt)
                    save_state(state)
                    handoff_note = build_handoff_briefing(
                        name, "agent required authentication; continuing cascade to next eligible agent"
                    )
                    emit_handoff(
                        current_idx, name, provider, model_id,
                        "Agent requires sign-in", None, "authentication_required",
                    )
                    continue
                attempt["outcome"] = "needs_user"
                state["attempts"].append(attempt)
                state["status"] = "needs_user"
                state["finished_at"] = now_iso()
                state["pending_approval"] = {
                    "stage": "agent_authentication",
                    "agent": name,
                    "provider": provider,
                    "model_id": model_id,
                    "detail": "The agent requires sign-in. The orchestrator did not initiate authentication or launch a fallback route.",
                }
                record_event(
                    state,
                    "agent_authentication_required",
                    agent_name=name,
                    provider=provider,
                    model_id=model_id,
                )
                save_state(state)
                if UI_MODE:
                    print(json.dumps({
                        "type": "agent_authentication_required",
                        "agent": name,
                        "provider": provider,
                        "model_id": model_id,
                        "methods": attempt["authentication_methods"],
                        "login_started": False,
                        "fallback_started": False,
                    }, ensure_ascii=False), flush=True)
                elif not UI_MODE:
                    print("\nAgent authentication is required. No login or fallback was started; review the saved state before continuing.")
                return 2
            attempt["outcome"] = "failed"
            attempt["finished_at"] = now_iso()
            if circuit_store is not None and attempt.get("agent_process_started"):
                attempt["circuit_breaker"] = circuit_store.record_failure(
                    provider, model_id, str(exc), quota_group
                )
            attempt["post_task_git_snapshot"] = git_snapshot(project)
            state["attempts"].append(attempt)
            if is_evaluation_run:
                state["status"] = "evaluation_failed"
                state["finished_at"] = now_iso()
                save_state(state)
                if UI_MODE:
                    print(json.dumps({
                        "type": "evaluation_failed",
                        "agent": name,
                        "error": attempt["error"],
                        "fallback_permitted": False,
                    }), flush=True)
                else:
                    print(f"\n[EVALUATION FAILED] Evaluation run for {name} failed: {attempt['error']}\nFallback is disabled. No other agent was launched.")
                return 2
            state["handoff_checkpoint"] = build_handoff_checkpoint(
                goal=str(state.get("original_task") or state.get("task") or ""),
                previous_agent=name,
                previous_outcome="failed",
                last_failure_reason=str(exc),
                response=attempt["response"],
                staged_files=attempt["staged_files"],
                baseline_ws=attempt_baseline_workspace,
                post_ws=post_exc_workspace,
                prior_checkpoint=state.get("handoff_checkpoint"),
                target_file=target_file,
                files_read=attempt["files_read"],
            )
            save_state(state)
            handoff_note = build_handoff_briefing(
                name, "agent process or protocol failed; details are recorded in the previous attempt"
            )
            if UI_MODE:
                print(json.dumps({
                    "type": "agent_progress",
                    "summary": f"⚡ `{name}` handed off — switching to next agent in cascade..."
                }, ensure_ascii=False), flush=True)
                exc_reason = _format_concise_provider_reason(None, "exception", attempt.get("error") or str(exc))
                emit_handoff(current_idx, name, provider, model_id, exc_reason, None, attempt["error_category"])
            else:
                print(f"\nAgent {name} failed: {attempt['error']}\nSaving state and attempting next eligible agent.")
            continue
        # HANDOFF, provider failures and empty output continue to the next agent.

    if failover_step is not None:
        failover_step.finish("error", "No other agent could be started")

    if edit_tests.failing:
        # The edits exist and are known to break tests. A text-only recovery plan would not help with that.
        test_text = f"{FAILING_TESTS_TEXT} {redacted_error(project_tests.describe(edit_tests.last))}"
        tell_test_result(test_text)
        state["status"] = "needs_user"
        state["final_response"] = test_text
        save_state(state)
        if UI_MODE:
            print(json.dumps({"type": "files_changed", "files": extract_changed_files(project, target_ctx)}), flush=True)
        return 2

    state["status"] = "all_agents_failed_or_handed_off"
    save_state(state)
    if UI_MODE:
        changed = extract_changed_files(project, target_ctx)
        if changed:
            print(json.dumps({"type": "files_changed", "files": changed}), flush=True)
    if is_evaluation_run:
        state["status"] = "evaluation_failed"
        state["finished_at"] = now_iso()
        save_state(state)
        run_history_path = LOG_DIR / ("run-" + str(state.get("run_id", "unknown")) + ".json")
        if UI_MODE:
            print(json.dumps({
                "type": "evaluation_failed",
                "agent": requested_agent,
                "fallback_permitted": False,
            }), flush=True)
        else:
            print(
                f"\nEvaluation run for {requested_agent} ended without success. "
                "Fallback is disabled. No other agent was launched."
            )
            print(f"\nSaved run history: {run_history_path}")
        return 2
    if not should_run_ollama_fallback(requested_agent):
        state["status"] = "stopped_single_agent_test"
        state["finished_at"] = now_iso()
        record_terminal_failure(state)
        save_state(state)
        run_history_path = LOG_DIR / ("run-" + str(state.get("run_id", "unknown")) + ".json")
        if not UI_MODE:
            print(
                f"\nSingle-agent test for {requested_agent} ended without success. "
                "No other agent, including Ollama, was launched."
            )
            print(f"\nSaved run history: {run_history_path}")
        return 2
    only_talked = any(a.get("error_category") == NO_EDITS_PRODUCED for a in state["attempts"])
    if not read_only and (staged_contents or applied_edits or local_skipped or only_talked):
        # Another model that cannot see the files adds nothing here, so say what exists and what to do next.
        state["finished_at"] = now_iso()
        if staged_contents or applied_edits:
            state["status"] = "needs_user"
            hashes_now = compute_workspace_file_hashes(project)
            changed_now = [p for p in {**pre_run_hashes, **hashes_now} if pre_run_hashes.get(p) != hashes_now.get(p)]
            state["final_response"] = unfinished_edits_text(state, project, [*staged_contents, *changed_now])
        else:
            state["status"] = "all_agents_failed"
            record_terminal_failure(state)
            reasons = [
                "NO_EDITS_PRODUCED: an agent described a change but edited no file, so ignore what it says it did"
            ] if only_talked else []
            reasons += [str(local_skipped)] if local_skipped else []
            state["final_response"] = f"No changes were made. {'. '.join(reasons)}. Try again in a few minutes."
        tell_test_result(state["final_response"])
        save_state(state)
        return 2
    if not UI_MODE:
        print("\nNo ACP coding agent completed the task. Trying the local Ollama text-only fallback for a recovery plan.")
    if chat_mode == "ask":
        # Every cloud and local agent failed: answer from local Ollama rather than return nothing.
        try:
            answer = run_local_chat_only(
                task, cfg, conversation_history=conversation_history, context_block=context_block
            )
        except OrchestratorError as exc:
            if not UI_MODE:
                print(f"Local chat fallback failed: {exc}")
        else:
            print(answer)
            print("ORCHESTRATOR_STATUS: COMPLETE")
            state["attempts"].append({"agent": "ollama", "outcome": "complete", "response": redacted_error(answer)})
            state["status"] = "completed"
            state["final_response"] = redacted_error(answer)
            state["completed_at"] = now_iso()
            save_state(state)
            return 0
    fallback = run_ollama_fallback(task, state, {**cfg, "project_path": str(project)})
    state["attempts"].append(fallback)
    state["status"] = "needs_user" if fallback.get("outcome") == "needs_user" else "all_agents_failed"
    state["finished_at"] = now_iso()
    record_terminal_failure(state)
    save_state(state)
    run_history_path = LOG_DIR / ("run-" + str(state.get("run_id", "unknown")) + ".json")
    if not UI_MODE:
        print(f"\nSaved run history: {run_history_path}")
        print("Note: Continue is not auto-invoked because only the VS Code extension was verified; it remains a manual IDE option.")
    return 2


# --- Surgical Patch Hook ---
def execute_file_modification(
    target_file: str | Path,
    new_content: str,
    auto_correct_fn: Optional[Callable[[str, str], Optional[str]]] = None,
) -> dict[str, Any]:
    target_path = Path(target_file)
    target_str = str(target_file)

    if "<<<<<<< SEARCH" in new_content:
        result = apply_patch(target_str, new_content)
        result["success"] = result.get("status") == "success"
    else:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        with open(target_path, "w", encoding="utf-8", newline="") as f:
            f.write(new_content)
        result = {
            "success": True,
            "status": "success",
            "modified_file": target_str,
            "bytes_written": len(new_content.encode("utf-8")),
        }

    if target_path.suffix.lower() == ".py":
        is_valid, err = verify_python_syntax(target_str)
        result["syntax_valid"] = is_valid
        result["syntax_error"] = "" if is_valid else err
        if not is_valid:
            if not UI_MODE:
                print(f"Syntax warning in {target_str}: {err}")
            if auto_correct_fn is not None:
                result["auto_correction_attempted"] = True
                correction = auto_correct_fn(target_str, err)
                if isinstance(correction, str) and correction.strip():
                    if "<<<<<<< SEARCH" in correction:
                        heal_res = apply_patch(target_str, correction)
                        result["bytes_written"] = heal_res.get("bytes_written", result.get("bytes_written"))
                    else:
                        with open(target_path, "w", encoding="utf-8", newline="") as f:
                            f.write(correction)
                        result["bytes_written"] = len(correction.encode("utf-8"))
                    is_valid_after, err_after = verify_python_syntax(target_str)
                    result["syntax_valid"] = is_valid_after
                    result["syntax_error"] = "" if is_valid_after else err_after
                    result["self_healed"] = is_valid_after
                    if not is_valid_after and not UI_MODE:
                        print(f"Syntax error persisted in {target_str} after auto-correction: {err_after}")
            else:
                result["auto_correction_attempted"] = False

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Free-tier-first ACP coding-agent handoff orchestrator")
    parser.add_argument("--task", help="Coding task to run; with --resume, this is the continuation instruction.")
    parser.add_argument("--task-file", help="Path to JSON payload file containing task and execution settings")
    parser.add_argument("--project", help="Override project path from config.json")
    parser.add_argument("--project-dir", help="Target project/workspace directory from IDE")
    parser.add_argument("--chat-mode", choices=["agent", "ask"], default="agent", help="Operating mode: agent (full edits) or ask (read-only Q&A)")
    parser.add_argument("--execution-mode", choices=["interactive", "plan", "autopilot"], default="interactive", help="Execution mode: interactive, plan, or autopilot")
    parser.add_argument("--optimize-tier", choices=["standard", "high", "max"], default="standard", help="Model routing tier: standard, high, max")
    parser.add_argument("--preferred-agent", help="Preferred agent name/alias to prioritize in lineup")
    parser.add_argument("--context-files", help="JSON string or file path containing attached editor context files")
    parser.add_argument("--permissions", choices=["manual", "safe_auto"], default="manual", help="Permission policy: manual or safe_auto")
    parser.add_argument("--agent", help="Run only this named, zero-cost-eligible agent; disables cross-agent fallback. Cannot be combined with --resume.")
    parser.add_argument("--evaluate-provider", choices=["nvidia"], help="Run a dedicated evaluation for the specified provider (must be combined with --agent and --project)")
    parser.add_argument("--no-specialist-pipeline", action="store_true", help="Use the standard cascade for multi-file edits too")
    parser.add_argument("--resume", action="store_true", help="Resume state/latest.json and skip agents already attempted")
    parser.add_argument("--confirm", action="store_true", help="Explicitly confirm start/resume without an interactive APPLY prompt; does not auto-approve agent tool permissions")
    parser.add_argument("--auto-approve", "--yes", action="store_true", dest="auto_approve", help="Execute 100%% unattended with auto-approval for safe file edits and tasks")
    parser.add_argument("--ui-mode", action="store_true", help="Clean UI mode for VS Code extension; suppresses terminal noise and outputs clean AI response and tool requests")
    parser.add_argument("--check", action="store_true", help="Read-only preflight; do not launch AI agents")
    parser.add_argument("--self-test", action="store_true", help="Network-free local self-test")
    parser.add_argument("--status", action="store_true", help="Display complete agent health, IDE host diagnostics, and attempt timeline")
    parser.add_argument("--test-all-models", action="store_true", help="Probe all 9 cascade stages in order and print status table")
    parser.add_argument("--json", action="store_true", help="Emit JSON output for --test-all-models")
    args, unknown = parser.parse_known_args()
    if unknown:
        safe_unknown = [
            arg for arg in unknown
            if not any(kw in arg.lower() for kw in ("key", "token", "secret", "auth", "pwd", "pass"))
        ]
        if not getattr(args, "ui_mode", False):
            print(f"[DIAGNOSTIC] Unrecognized CLI arguments (ignored): {safe_unknown}", file=sys.stderr)
    if getattr(args, "test_all_models", False):
        try:
            import acp_provider_bridge
            rows = acp_provider_bridge.test_all_models()
            if getattr(args, "json", False):
                print(json.dumps({"stages": rows}, indent=2, ensure_ascii=False))
            else:
                print(acp_provider_bridge.format_test_all_models_table(rows))
        except Exception as exc:
            print(f"Error testing all models: {exc}", file=sys.stderr)
            return 1
        return 0
    if getattr(args, "status", False):
        try:
            import agent_health
            print(agent_health.format_full_health_report())
        except Exception as exc:
            print(f"Error generating status report: {exc}")
        return 0

    try:
        if args.check or args.self_test:
            return run(args)
        with orchestrator_run_lock():
            return run(args)
    except (OrchestratorError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        try:
            state_path = STATE_DIR / "latest.json"
            if state_path.exists():
                st = json.loads(state_path.read_text(encoding="utf-8-sig"))
                if st.get("status") == "running" and st.get("pid") == os.getpid():
                    st["status"] = "failed"
                    st["finished_at"] = now_iso()
                    st["error"] = str(exc)
                    atomic_save_json(state_path, st)
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
