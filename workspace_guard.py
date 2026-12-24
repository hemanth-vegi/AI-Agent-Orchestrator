"""Path boundary helpers shared by ACP tool approval and destination checks."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any


PATH_KEYS = {
    "path", "filepath", "filepathname", "file", "filename", "target",
    "targetfile", "destination", "uri", "fileuri", "workingdirectory",
}
SENSITIVE_NAMES = {".ssh", ".aws", ".azure", ".gnupg", ".kube", ".cline", ".continue"}
SENSITIVE_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".keystore"}
SAFE_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}


def _load_protected_repositories() -> tuple[str, ...]:
    env = os.environ.get("ORCHESTRATOR_PROTECTED_REPOS", "").strip()
    if not env:
        return ()
    parts = re.split(r"[;,]", env)
    return tuple(p.strip() for p in parts if p.strip())


PROTECTED_REPOSITORIES: tuple[str, ...] = _load_protected_repositories()
OUTSIDE_WORKSPACE_ERROR = "SECURITY FAULT: Access denied. Path outside authorized workspace."


def _same_or_child(path: str, root: str) -> bool:
    path_norm = os.path.normcase(os.path.normpath(path))
    root_norm = os.path.normcase(os.path.normpath(root))
    try:
        return os.path.commonpath((path_norm, root_norm)) == root_norm
    except ValueError:
        return False


def is_protected_repository(path: str | Path) -> bool:
    """Block the protected repository lexically and through symlink aliases."""
    repos = PROTECTED_REPOSITORIES or _load_protected_repositories()
    if not repos:
        return False
    raw_path = os.path.expandvars(os.path.expanduser(str(path)))
    if any(_same_or_child(raw_path, root) for root in repos):
        return True
    try:
        resolved = str(Path(raw_path).resolve(strict=False))
    except (OSError, RuntimeError):
        return False
    return any(_same_or_child(resolved, root) for root in repos)


def get_desktop_roots() -> tuple[Path, ...]:
    """Return resolved user Desktop directories (e.g. OneDrive Desktop and standard Desktop)."""
    candidates: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                reg_val, _ = winreg.QueryValueEx(key, "Desktop")
                if reg_val:
                    candidates.append(Path(os.path.expandvars(str(reg_val))).expanduser())
        except Exception:
            pass
    for env_key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        od_root = os.environ.get(env_key, "").strip()
        if od_root:
            candidates.append(Path(od_root).expanduser() / "Desktop")
    home = Path.home()
    candidates.append(home / "OneDrive" / "Desktop")
    candidates.append(home / "Desktop")

    seen: set[str] = set()
    roots: list[Path] = []
    for cand in candidates:
        try:
            resolved = cand.resolve(strict=False)
            key = os.path.normcase(str(resolved))
            if key not in seen and resolved.exists() and resolved.is_dir():
                seen.add(key)
                roots.append(resolved)
        except (OSError, RuntimeError):
            continue
    return tuple(roots)


def is_allowed_desktop_path(candidate: str | Path) -> bool:
    """Allow non-sensitive read/write/run targets under the resolved Windows Desktop."""
    try:
        cand = Path(candidate).resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    if is_sensitive(cand):
        return False
    return any(cand == root or is_within_workspace(cand, root) for root in get_desktop_roots())


def _shell_folder_roots(value_names: tuple[str, ...]) -> tuple[Path, ...]:
    """Read raw expandable paths from HKCU Explorer User Shell Folders."""
    candidates: list[Path] = []
    if sys.platform == "win32":
        try:
            import winreg  # type: ignore
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                for name in value_names:
                    try:
                        reg_val, _ = winreg.QueryValueEx(key, name)
                    except OSError:
                        continue
                    if reg_val:
                        candidates.append(Path(os.path.expandvars(str(reg_val))).expanduser())
        except Exception:
            pass
    return tuple(candidates)


def get_downloads_roots() -> tuple[Path, ...]:
    """Return resolved user Downloads directories (Shell Folders first, then ~/Downloads)."""
    candidates: list[Path] = list(
        _shell_folder_roots(("{374DE290-123F-4565-9164-39C4925E467B}", "Downloads"))
    )
    candidates.append(Path.home() / "Downloads")

    seen: set[str] = set()
    roots: list[Path] = []
    for cand in candidates:
        try:
            resolved = cand.resolve(strict=False)
            key = os.path.normcase(str(resolved))
            if key not in seen and resolved.exists() and resolved.is_dir():
                seen.add(key)
                roots.append(resolved)
        except (OSError, RuntimeError):
            continue
    return tuple(roots)


def is_allowed_downloads_path(candidate: str | Path) -> bool:
    """Allow non-sensitive read/write/run targets under the resolved Windows Downloads folder."""
    try:
        cand = Path(candidate).resolve(strict=False)
    except (OSError, RuntimeError):
        return False
    if is_sensitive(cand):
        return False
    return any(cand == root or is_within_workspace(cand, root) for root in get_downloads_roots())


def is_within_workspace(candidate: str | Path, workspace: str | Path) -> bool:
    """Compare canonical paths so sibling prefixes and symlink escapes cannot pass."""
    try:
        resolved_candidate = Path(candidate).resolve(strict=False)
        resolved_root = Path(workspace).resolve(strict=False)
        resolved_candidate.relative_to(resolved_root)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def normalized_path(value: str, root: Path) -> Path | None:
    value = str(value).strip().strip("\"'")
    if not value or value.startswith(("http://", "https://", "mailto:", "terminal:")):
        return None
    if value.startswith("file://"):
        value = value[7:]
    drive_absolute = bool(re.match(r"^[A-Za-z]:[\\/]", value))
    unc_absolute = value.startswith("\\\\") or value.startswith("//")
    posix_absolute = value.startswith("/")
    if not (drive_absolute or unc_absolute or posix_absolute):
        # A path-valued ACP field may contain a bare filename (for example,
        # "result.txt") or a relative directory. Treat it as workspace-relative
        # so the boundary check cannot silently skip it. Rooted-current-drive
        # and drive-relative forms are ambiguous and therefore fail closed.
        if value.startswith(("\\", "/")) or re.match(r"^[A-Za-z]:", value):
            return None
        candidate = root / Path(value).expanduser()
    else:
        candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError):
        return None


def is_sensitive(path: Path) -> bool:
    normalized = str(path).replace("/", "\\").lower()
    name = path.name.lower()
    system_roots = (
        "c:\\windows",
        "c:\\program files",
        "c:\\program files (x86)",
    )
    return (
        is_protected_repository(path)
        or any(part.lower() in SENSITIVE_NAMES for part in path.parts)
        or (name.startswith(".env") and name not in SAFE_ENV_TEMPLATES)
        or name in {"credentials", "credentials.json", ".npmrc", ".pypirc", ".netrc"}
        or name.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
        or any(word in name for word in ("private_key", "private-key", "credential", "secret", "access_token"))
        or path.suffix.lower() in SENSITIVE_SUFFIXES
        or any(normalized == root or normalized.startswith(root + "\\") for root in system_roots)
    )


def is_allowed_workspace_root(workspace: str | Path) -> bool:
    try:
        root = Path(workspace).resolve(strict=True)
        if not root.is_dir() or len(root.parts) <= 1 or is_sensitive(root):
            return False
        if root == Path.home().resolve(strict=False):
            return False

        app_data = Path.home() / "AppData"
        temp_path = os.environ.get("TEMP")
        if _same_or_child(str(root), str(app_data)):
            if not temp_path or not _same_or_child(str(root), temp_path):
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _collect_paths(value: Any, key: str = "") -> list[tuple[str, str]]:
    results: list[tuple[str, str]] = []
    if isinstance(value, dict):
        for child_key, child in value.items():
            normalized_key = re.sub(r"[^a-z]", "", str(child_key).lower())
            if normalized_key in PATH_KEYS and isinstance(child, str):
                results.append((normalized_key, child))
            elif isinstance(child, (dict, list)):
                results.extend(_collect_paths(child, normalized_key))
    elif isinstance(value, list):
        for child in value:
            results.extend(_collect_paths(child, key))
    elif isinstance(value, str) and key in PATH_KEYS:
        results.append((key, value))
    return results


def _path_readings(raw_path: str) -> tuple[str, ...]:
    """The path as written and, on POSIX, also with backslashes as separators.

    Models send Windows-style paths on every system. POSIX reads `..\\outside.txt` as a plain file name, which
    would hide the escape. The written form is still checked, because a link may really have a backslash in its name.
    """
    if os.sep == "\\":
        return (raw_path,)
    return tuple(dict.fromkeys((raw_path, raw_path.replace("\\", "/"))))


def inspect_tool_paths(
    raw_input: Any,
    workspace: Path,
    *,
    explicit_destination: Path | None = None,
) -> tuple[bool, str | None, list[str]]:
    """Reject unsafe paths before presenting any tool approval to the user.

    Writes to an explicit external file are allowed to proceed to the normal
    one-time approval prompt for that exact path and operation. Other external
    access is refused.
    """
    try:
        root = workspace.resolve(strict=True)
    except (OSError, RuntimeError):
        return False, "SECURITY FAULT: Authorized workspace is invalid or unavailable.", []
    if not is_allowed_workspace_root(root):
        return False, "SECURITY FAULT: Authorized workspace is not an allowed directory.", []
    allowed_external = explicit_destination.resolve(strict=False) if explicit_destination else None
    observed: list[str] = []
    for raw_path in (reading for _, raw in _collect_paths(raw_input) for reading in _path_readings(raw)):
        candidate = normalized_path(raw_path, root)
        if candidate is None:
            if raw_path.lower().startswith(("http://", "https://", "mailto:", "terminal:")):
                continue
            return False, "SECURITY FAULT: Invalid or unresolved file path.", observed
        observed.append(str(candidate))
        if is_sensitive(candidate):
            return False, f"Sensitive or protected path access is blocked: {candidate}", observed
        if is_within_workspace(candidate, root):
            continue
        if is_allowed_desktop_path(candidate):
            continue
        if is_allowed_downloads_path(candidate):
            continue
        if allowed_external is not None:
            if allowed_external.is_dir() and is_within_workspace(candidate, allowed_external):
                continue
            if candidate == allowed_external:
                continue
        return False, OUTSIDE_WORKSPACE_ERROR, observed
    return True, None, observed

