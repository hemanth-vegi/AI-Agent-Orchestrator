"""Concurrent multi-file reader and zero-dependency AST/signature repo map.

Provides:
- ``read_files``: thread-pooled batch file reader with strict workspace-boundary,
  secret-file, binary-file, and per-file/total character budget enforcement.
- ``extract_file_signatures`` / ``build_repo_map``: compact public-interface
  summaries using Python ``ast`` for ``.py``/``.pyi`` files and lightweight
  regex extraction for ``.js``/``.jsx``/``.ts``/``.tsx``/``.mjs``/``.cjs`` files.
"""
from __future__ import annotations

import ast
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import workspace_guard

DEFAULT_PER_FILE_CHARS = 20_000
DEFAULT_TOTAL_CHARS = 60_000
DEFAULT_MAX_WORKERS = 8
MAX_READ_BYTES = 2 * 1024 * 1024  # 2 MB hard safety cap per file read

_NOT_SOURCE_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "site-packages", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
})
_PY_SUFFIXES = frozenset({".py", ".pyi"})
_JS_TS_SUFFIXES = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"})
_SIGNATURE_SUFFIXES = _PY_SUFFIXES | _JS_TS_SUFFIXES


@dataclass
class FileReadResult:
    """Outcome of reading one file inside a ``read_files`` batch."""

    requested: str
    relative_path: str
    resolved_path: Optional[Path]
    ok: bool
    content: str = ""
    truncated: bool = False
    error: str = ""
    lines: int = 0
    from_staged: bool = False


def _normalize_rel(raw: str) -> str:
    cleaned = str(raw or "").strip().strip("\"'`").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _staged_lookup(
    staged: Optional[Mapping[str, str]],
    resolved: Path,
    rel_path: str,
) -> Optional[str]:
    if not staged:
        return None
    direct = staged.get(str(resolved))
    if direct is not None:
        return direct
    target_norm = os.path.normcase(str(resolved))
    rel_norm = rel_path.lower()
    for key, value in staged.items():
        if os.path.normcase(str(key)) == target_norm:
            return value
        if _normalize_rel(str(key)).lower() == rel_norm:
            return value
    return None


def _resolve_safe_read_path(
    root: Path,
    raw_path: str,
    explicit_destination: Optional[Path] = None,
) -> Tuple[bool, str, Optional[Path], str]:
    """Validate and resolve a file path against workspace and secret guards."""
    cleaned = str(raw_path or "").strip().strip("\"'`")
    if not cleaned:
        return False, "Empty file path", None, ""
    if re.search(r'[\x00-\x1f]', cleaned):
        return False, "Invalid control character in path", None, _normalize_rel(cleaned)

    # Check POSIX-style backslash traversal as well as native form
    rel_candidate = cleaned.replace("\\", "/")
    candidate = workspace_guard.normalized_path(rel_candidate, root)
    if candidate is None:
        return False, "SECURITY FAULT: Invalid or unresolved file path.", None, _normalize_rel(cleaned)

    if workspace_guard.is_sensitive(candidate) or workspace_guard.is_protected_repository(candidate):
        return (
            False,
            f"SECURITY FAULT: Sensitive or protected path access is blocked: {cleaned}",
            None,
            _normalize_rel(cleaned),
        )

    within = workspace_guard.is_within_workspace(candidate, root)
    if not within:
        allowed_ext = explicit_destination.resolve(strict=False) if explicit_destination else None
        ext_ok = False
        if allowed_ext is not None:
            if allowed_ext.is_dir() and workspace_guard.is_within_workspace(candidate, allowed_ext):
                ext_ok = True
            elif candidate == allowed_ext:
                ext_ok = True
        if not ext_ok:
            return False, workspace_guard.OUTSIDE_WORKSPACE_ERROR, None, _normalize_rel(cleaned)

    try:
        rel_posix = candidate.relative_to(root).as_posix() if within else candidate.name
    except ValueError:
        rel_posix = _normalize_rel(cleaned)

    parts_lower = {p.lower() for p in rel_posix.split("/") if p}
    if _NOT_SOURCE_DIRS.intersection(parts_lower):
        return False, f"Protected or non-source directory blocked: {rel_posix}", None, rel_posix

    # Also check raw path components before resolution in case a symlink hid a sensitive name
    raw_parts_lower = {p.lower() for p in rel_candidate.split("/") if p}
    if ".git" in raw_parts_lower:
        return False, f"Protected directory blocked: {rel_posix}", None, rel_posix

    return True, "", candidate, rel_posix


def _read_one_unlocked(
    root: Path,
    raw_path: str,
    staged: Optional[Mapping[str, str]],
    explicit_destination: Optional[Path],
) -> FileReadResult:
    ok, err, resolved, rel_posix = _resolve_safe_read_path(root, raw_path, explicit_destination)
    if not ok or resolved is None:
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix or _normalize_rel(raw_path),
            resolved_path=None,
            ok=False,
            error=err,
        )

    staged_text = _staged_lookup(staged, resolved, rel_posix)
    if staged_text is not None:
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix,
            resolved_path=resolved,
            ok=True,
            content=staged_text,
            lines=staged_text.count("\n") + (1 if staged_text else 0),
            from_staged=True,
        )

    if not resolved.exists():
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix,
            resolved_path=resolved,
            ok=False,
            error=f"File not found: {rel_posix}",
        )
    if resolved.is_dir():
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix,
            resolved_path=resolved,
            ok=False,
            error=f"Path is a directory, not a file: {rel_posix}",
        )

    try:
        size = resolved.stat().st_size
        if size > MAX_READ_BYTES:
            with resolved.open("rb") as fh:
                raw_bytes = fh.read(MAX_READ_BYTES)
            if b"\0" in raw_bytes[:8192]:
                return FileReadResult(
                    requested=raw_path,
                    relative_path=rel_posix,
                    resolved_path=resolved,
                    ok=False,
                    error=f"Not a text file (binary): {rel_posix}",
                )
            # Trim up to 3 trailing bytes if the 2 MB cutoff split a multi-byte UTF-8 sequence.
            text = None
            for trim in range(4):
                slice_bytes = raw_bytes if trim == 0 else raw_bytes[:-trim]
                try:
                    text = slice_bytes.decode("utf-8")
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                return FileReadResult(
                    requested=raw_path,
                    relative_path=rel_posix,
                    resolved_path=resolved,
                    ok=False,
                    error=f"Not a valid UTF-8 text file: {rel_posix}",
                )
            return FileReadResult(
                requested=raw_path,
                relative_path=rel_posix,
                resolved_path=resolved,
                ok=True,
                content=text,
                truncated=True,
                lines=text.count("\n") + (1 if text else 0),
            )
        raw_bytes = resolved.read_bytes()
    except OSError as exc:
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix,
            resolved_path=resolved,
            ok=False,
            error=f"Could not read {rel_posix}: {exc}",
        )

    if b"\0" in raw_bytes[:8192]:
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix,
            resolved_path=resolved,
            ok=False,
            error=f"Not a text file (binary): {rel_posix}",
        )

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return FileReadResult(
            requested=raw_path,
            relative_path=rel_posix,
            resolved_path=resolved,
            ok=False,
            error=f"Not a valid UTF-8 text file: {rel_posix}",
        )

    return FileReadResult(
        requested=raw_path,
        relative_path=rel_posix,
        resolved_path=resolved,
        ok=True,
        content=text,
        lines=text.count("\n") + (1 if text else 0),
    )


def _truncate_text(text: str, limit: int) -> Tuple[str, bool]:
    """Truncate ``text`` cleanly to at most ``limit`` characters."""
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    marker = "\n... [truncated]"
    if limit <= len(marker) + 16:
        return text[:limit], True
    cut = text[: limit - len(marker)]
    if "\n" in cut:
        head = cut.rsplit("\n", 1)[0]
        if len(head) >= (limit - len(marker)) // 2:
            cut = head
    return cut + marker, True


def read_files(
    project: Path | str,
    paths: Sequence[str],
    *,
    per_file_chars: int = DEFAULT_PER_FILE_CHARS,
    total_chars: int = DEFAULT_TOTAL_CHARS,
    max_workers: int = DEFAULT_MAX_WORKERS,
    staged: Optional[Mapping[str, str]] = None,
    explicit_destination: Optional[Path] = None,
) -> List[FileReadResult]:
    """Concurrently read multiple workspace files with security and character-budget guards.

    Preserves request order (deduplicating identical normalized paths) and guarantees
    ``sum(len(r.content) for r in results) <= total_chars`` and
    ``len(r.content) <= per_file_chars`` for every item.
    """
    if not paths:
        return []

    root = Path(project).resolve(strict=False)
    unique_paths: List[str] = []
    seen_keys: Set[str] = set()
    for raw in paths:
        key = _normalize_rel(str(raw)).lower()
        if not key:
            unique_paths.append(str(raw))
            continue
        if key not in seen_keys:
            seen_keys.add(key)
            unique_paths.append(str(raw))

    workers = max(1, min(int(max_workers or 1), len(unique_paths)))
    if workers == 1 or len(unique_paths) == 1:
        raw_results = [
            _read_one_unlocked(root, p, staged, explicit_destination) for p in unique_paths
        ]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_read_one_unlocked, root, p, staged, explicit_destination)
                for p in unique_paths
            ]
            raw_results = [f.result() for f in futures]

    # Enforce per-file and total character budgets deterministically in order
    remaining = max(0, int(total_chars))
    per_cap = max(0, int(per_file_chars))
    bounded: List[FileReadResult] = []
    for item in raw_results:
        if not item.ok:
            bounded.append(item)
            continue
        if remaining <= 0:
            bounded.append(
                FileReadResult(
                    requested=item.requested,
                    relative_path=item.relative_path,
                    resolved_path=item.resolved_path,
                    ok=False,
                    content="",
                    truncated=True,
                    error="Total character budget exceeded",
                    lines=item.lines,
                    from_staged=item.from_staged,
                )
            )
            continue
        allowed = min(per_cap, remaining)
        trimmed, was_cut = _truncate_text(item.content, allowed)
        remaining -= len(trimmed)
        bounded.append(
            FileReadResult(
                requested=item.requested,
                relative_path=item.relative_path,
                resolved_path=item.resolved_path,
                ok=True,
                content=trimmed,
                truncated=item.truncated or was_cut,
                error=item.error,
                lines=item.lines,
                from_staged=item.from_staged,
            )
        )
    return bounded


# ---------------------------------------------------------------- AST / signature repo map


def _own_body_nodes(node: ast.AST) -> List[ast.AST]:
    """All AST nodes inside a function excluding nested functions, classes, and lambdas."""
    found: List[ast.AST] = []
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            found.append(child)
            found.extend(_own_body_nodes(child))
    return found


def _const_key(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _dict_keys_from_expr(expr: ast.AST) -> List[str]:
    if not isinstance(expr, ast.Dict):
        return []
    keys: List[str] = []
    for k in expr.keys:
        name = _const_key(k)
        if name is not None and name not in keys:
            keys.append(name)
    return keys


def _summarize_return_info(fn_node: ast.AST) -> str:
    """Compact summary of return dict keys / return kinds for a Python function."""
    nodes = _own_body_nodes(fn_node)
    # Track dict keys assigned to local variables: e.g. `res = {"a": 1}; res["b"] = 2`
    var_dict_keys: Dict[str, List[str]] = {}
    for step in nodes:
        if isinstance(step, ast.Assign):
            for target in step.targets:
                if isinstance(target, ast.Name):
                    keys = _dict_keys_from_expr(step.value)
                    if keys:
                        bucket = var_dict_keys.setdefault(target.id, [])
                        for k in keys:
                            if k not in bucket:
                                bucket.append(k)
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    sub_key = _const_key(target.slice)
                    if sub_key is not None:
                        bucket = var_dict_keys.setdefault(target.value.id, [])
                        if sub_key not in bucket:
                            bucket.append(sub_key)
        elif isinstance(step, ast.AnnAssign) and isinstance(step.target, ast.Name) and step.value is not None:
            keys = _dict_keys_from_expr(step.value)
            if keys:
                bucket = var_dict_keys.setdefault(step.target.id, [])
                for k in keys:
                    if k not in bucket:
                        bucket.append(k)
        elif (
            isinstance(step, ast.Call)
            and isinstance(step.func, ast.Attribute)
            and step.func.attr == "update"
            and isinstance(step.func.value, ast.Name)
            and step.args
        ):
            keys = _dict_keys_from_expr(step.args[0])
            if keys:
                bucket = var_dict_keys.setdefault(step.func.value.id, [])
                for k in keys:
                    if k not in bucket:
                        bucket.append(k)

    shapes: List[str] = []
    for step in nodes:
        if not isinstance(step, ast.Return):
            continue
        val = step.value
        if val is None or (isinstance(val, ast.Constant) and val.value is None):
            shape = "None"
        elif isinstance(val, ast.Dict):
            keys = _dict_keys_from_expr(val)
            shape = f"dict{{{', '.join(keys[:10])}}}" if keys else "dict"
        elif isinstance(val, ast.Name) and val.id in var_dict_keys:
            keys = var_dict_keys[val.id]
            shape = f"dict{{{', '.join(keys[:10])}}}"
        elif isinstance(val, ast.Constant):
            shape = type(val.value).__name__
        elif isinstance(val, ast.List):
            shape = "list"
        elif isinstance(val, ast.Tuple):
            shape = f"tuple[{len(val.elts)}]"
        elif isinstance(val, ast.Set):
            shape = "set"
        elif isinstance(val, ast.Call):
            try:
                callee = ast.unparse(val.func)
            except Exception:
                callee = ""
            shape = callee.split(".")[-1] if callee and callee[0:1].isupper() else ""
        else:
            shape = ""
        if shape and shape not in shapes:
            shapes.append(shape)

    # Only emit comment when we learned something useful (especially dict keys or multiple return kinds)
    if not shapes:
        return ""
    has_dict_keys = any("{" in s for s in shapes)
    if has_dict_keys:
        return f"  # returns {' | '.join(shapes[:4])}"
    if len(shapes) > 1 or shapes[0] in {"dict", "list", "set"} or shapes[0].startswith("tuple["):
        return f"  # returns {' | '.join(shapes[:4])}"
    return ""


def _format_py_function(node: ast.FunctionDef | ast.AsyncFunctionDef, indent: str = "") -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    try:
        args_str = ast.unparse(node.args)
    except Exception:
        args_str = "..."
    ret_str = ""
    if node.returns is not None:
        try:
            ret_str = f" -> {ast.unparse(node.returns)}"
        except Exception:
            ret_str = ""
    return_hint = _summarize_return_info(node)
    return f"{indent}{prefix}{node.name}({args_str}){ret_str}{return_hint}"


def _extract_python_signatures(rel_path: str, content: str, *, max_chars: int = 1200) -> str:
    try:
        tree = ast.parse(content.lstrip("\ufeff"))
    except (SyntaxError, ValueError):
        return ""

    lines: List[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("_"):
                continue
            lines.append(_format_py_function(node))
        elif isinstance(node, ast.ClassDef):
            if node.name.startswith("_"):
                continue
            bases = []
            for b in node.bases:
                try:
                    bases.append(ast.unparse(b))
                except Exception:
                    pass
            base_part = f"({', '.join(bases)})" if bases else ""
            lines.append(f"class {node.name}{base_part}:")
            # Compact annotated fields (e.g., dataclasses / TypedDict)
            fields: List[str] = []
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    fname = stmt.target.id
                    if not fname.startswith("_"):
                        try:
                            ann = ast.unparse(stmt.annotation)
                            default = f" = {ast.unparse(stmt.value)}" if stmt.value is not None else ""
                            fields.append(f"{fname}: {ann}{default}")
                        except Exception:
                            fields.append(fname)
            if fields:
                lines.append("  fields: " + ", ".join(fields[:12]))
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if stmt.name.startswith("_") and stmt.name != "__init__":
                        continue
                    lines.append(_format_py_function(stmt, indent="  "))

    if not lines:
        return ""
    header = f"[{rel_path}]\n"
    body, _ = _truncate_text("\n".join(lines), max(0, max_chars - len(header)))
    return header + body if body else ""


# Lightweight JS/TS signature patterns (zero-dependency)
_JS_EXPORT_FN_RE = re.compile(
    r"(?m)^[ \t]*export[ \t]+(?:default[ \t]+)?(?:async[ \t]+)?function[ \t]+([A-Za-z_$][\w$]*)[ \t]*"
    r"(<[^>\n]*>)?[ \t]*(\([^)\n]{0,200}\))(?:[ \t]*:[ \t]*([^{\n=;]{1,80}))?"
)
_JS_EXPORT_ARROW_RE = re.compile(
    r"(?m)^[ \t]*export[ \t]+(?:const|let|var)[ \t]+([A-Za-z_$][\w$]*)[ \t]*=[ \t]*(?:async[ \t]+)?"
    r"(<[^>\n]*>)?[ \t]*(\([^)\n]{0,200}\))(?:[ \t]*:[ \t]*([^=\n{;]{1,80}))?[ \t]*=>"
)
_JS_EXPORT_CLASS_RE = re.compile(
    r"(?m)^[ \t]*export[ \t]+(?:default[ \t]+)?(?:abstract[ \t]+)?class[ \t]+([A-Za-z_$][\w$]*)"
    r"(?:[ \t]+extends[ \t]+([A-Za-z_$][\w$.]*))?"
)
_JS_EXPORT_TYPE_RE = re.compile(
    r"(?m)^[ \t]*export[ \t]+(interface|type|enum)[ \t]+([A-Za-z_$][\w$]*)"
)
_JS_CJS_NAMED_RE = re.compile(
    r"(?m)^[ \t]*(?:module\.)?exports\.([A-Za-z_$][\w$]*)[ \t]*=[ \t]*(?:async[ \t]+)?(?:function[ \t]*\w*)?[ \t]*(\([^)\n]{0,160}\))?"
)
_JS_CJS_OBJ_RE = re.compile(r"(?s)module\.exports[ \t]*=[ \t]*\{([^}]{1,400})\}")
_JS_TOP_FN_RE = re.compile(
    r"(?m)^(?:async[ \t]+)?function[ \t]+([A-Za-z_$][\w$]*)[ \t]*(\([^)\n]{0,200}\))(?:[ \t]*:[ \t]*([^{\n=;]{1,80}))?"
)
_JS_TOP_CLASS_RE = re.compile(r"(?m)^class[ \t]+([A-Za-z_$][\w$]*)(?:[ \t]+extends[ \t]+([A-Za-z_$][\w$.]*))?")


def _clean_sig_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _extract_js_ts_signatures(rel_path: str, content: str, *, max_chars: int = 1200) -> str:
    text = content.replace("\r\n", "\n")
    found: List[Tuple[int, str]] = []

    for m in _JS_EXPORT_CLASS_RE.finditer(text):
        ext = f" extends {m.group(2)}" if m.group(2) else ""
        found.append((m.start(), f"export class {m.group(1)}{ext}"))

    for m in _JS_EXPORT_TYPE_RE.finditer(text):
        found.append((m.start(), f"export {m.group(1)} {m.group(2)}"))

    for m in _JS_EXPORT_FN_RE.finditer(text):
        ret = f": {_clean_sig_ws(m.group(4))}" if m.group(4) else ""
        found.append((m.start(), f"export function {m.group(1)}{_clean_sig_ws(m.group(3))}{ret}"))

    for m in _JS_EXPORT_ARROW_RE.finditer(text):
        ret = f": {_clean_sig_ws(m.group(4))}" if m.group(4) else ""
        found.append((m.start(), f"export const {m.group(1)} = {_clean_sig_ws(m.group(3))}{ret} =>"))

    for m in _JS_CJS_NAMED_RE.finditer(text):
        params = _clean_sig_ws(m.group(2)) if m.group(2) else ""
        found.append((m.start(), f"exports.{m.group(1)}{params}"))

    for m in _JS_CJS_OBJ_RE.finditer(text):
        body_clean = re.sub(r"//[^\n]*|/\*.*?\*/", "", m.group(1), flags=re.DOTALL)
        names: List[str] = []
        for entry in body_clean.split(","):
            item = entry.strip()
            if not item:
                continue
            key_part = item.split(":", 1)[0].strip()
            km = re.fullmatch(r"([A-Za-z_$][\w$]*)", key_part)
            if km and km.group(1) not in names:
                names.append(km.group(1))
        if names:
            found.append((m.start(), f"module.exports = {{{', '.join(names[:16])}}}"))

    if not found:
        for m in _JS_TOP_CLASS_RE.finditer(text):
            ext = f" extends {m.group(2)}" if m.group(2) else ""
            found.append((m.start(), f"class {m.group(1)}{ext}"))
        for m in _JS_TOP_FN_RE.finditer(text):
            ret = f": {_clean_sig_ws(m.group(3))}" if m.group(3) else ""
            found.append((m.start(), f"function {m.group(1)}{_clean_sig_ws(m.group(2))}{ret}"))

    if not found:
        return ""
    found.sort(key=lambda item: item[0])
    lines = list(dict.fromkeys(line for _, line in found))
    header = f"[{rel_path}]\n"
    body, _ = _truncate_text("\n".join(lines), max(0, max_chars - len(header)))
    return header + body if body else ""


def extract_file_signatures(rel_path: str, content: str, *, max_chars: int = 1200) -> str:
    """Return a compact public-contract signature summary for one source file."""
    if not content or not rel_path or max_chars <= 0:
        return ""
    suffix = Path(rel_path.replace("\\", "/")).suffix.lower()
    if suffix in _PY_SUFFIXES:
        return _extract_python_signatures(rel_path, content, max_chars=max_chars)
    if suffix in _JS_TS_SUFFIXES:
        return _extract_js_ts_signatures(rel_path, content, max_chars=max_chars)
    return ""


def build_repo_map(
    project: Path | str,
    files: Sequence[str],
    *,
    staged: Optional[Mapping[str, str]] = None,
    max_chars: int = 2400,
    per_file_chars: int = 600,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> str:
    """Build a compact AST/signature map across ``files`` within ``max_chars``.

    Reads files concurrently via ``read_files`` (honoring workspace/secret guards
    and optional ``staged`` overrides) and extracts public classes, function
    signatures with defaults, return dict keys/types, and JS/TS exports.
    """
    if not files or max_chars <= 0:
        return ""

    code_files = [
        f for f in files
        if Path(str(f).replace("\\", "/")).suffix.lower() in _SIGNATURE_SUFFIXES
    ]
    if not code_files:
        return ""

    read_results = read_files(
        project,
        code_files,
        per_file_chars=max(DEFAULT_PER_FILE_CHARS, per_file_chars * 10),
        total_chars=max(DEFAULT_TOTAL_CHARS, len(code_files) * DEFAULT_PER_FILE_CHARS),
        max_workers=max_workers,
        staged=staged,
    )

    sections: List[str] = []
    used = 0
    for item in read_results:
        if not item.ok or not item.content:
            continue
        remaining = max_chars - used - (2 if sections else 0)
        if remaining < 40:
            break
        sig = extract_file_signatures(
            item.relative_path,
            item.content,
            max_chars=min(per_file_chars, remaining),
        )
        if not sig:
            continue
        sections.append(sig)
        used += len(sig) + (2 if len(sections) > 1 else 0)
    return "\n\n".join(sections)[:max_chars]


def format_batch_read_results(results: Iterable[FileReadResult]) -> str:
    """Format ``read_files`` results into a compact prompt-friendly text block."""
    blocks: List[str] = []
    for item in results:
        if item.ok:
            suffix = " [truncated]" if item.truncated else ""
            blocks.append(f"[TOOL: read_file '{item.relative_path}']{suffix}:\n{item.content}")
        else:
            blocks.append(f"[TOOL: read_file '{item.requested}'] ERROR: {item.error}")
    return "\n\n".join(blocks)
