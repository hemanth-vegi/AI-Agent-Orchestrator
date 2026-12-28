"""Deterministic post-execution grounding guard and `+0 -0` no-op diff filter.

Ensures that:
1. Untouched files (including trailing-newline / CRLF-only drift with 0 net diff lines)
   are excluded from ``staged_files`` and ``Files Changed``.
2. Assistant prose is checked deterministically against ground-truth ``RunTelemetry``
   (``real_modified_files``, ``executed_commands``, ``verifier_results``) so phantom
   file-edit claims and fabricated command/test execution claims are caught, annotated,
   or routed to failover.
"""
from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import project_tests

NO_EDITS_PRODUCED = "no_edits_produced"
PARTIAL_EDITS_MISSING = "partial_edits_missing"
NOT_MODIFIED_TAG = "[Not modified]"
UNVERIFIED_CMD_TAG = "[Unverified: no command was executed in this run]"

_EXTENSIONS = frozenset(
    "py pyi ipynb js jsx ts tsx mjs cjs vue svelte css scss less html htm json jsonc yaml yml toml cfg ini conf "
    "md rst txt sql sh bash ps1 bat cmd java kt go rs c h cpp hpp cs rb php swift scala lua r tf hcl proto graphql "
    "xml svg csv lock gradle properties dockerfile example sample template".split()
)
_PLAIN_NAMES = frozenset({
    "dockerfile", "makefile", "procfile", "license", "gemfile", "rakefile", "jenkinsfile",
    ".gitignore", ".dockerignore", ".gitattributes", ".editorconfig", ".prettierrc", ".eslintrc",
})
_PRODUCT_NAMES = frozenset({
    "node.js", "next.js", "vue.js", "react.js", "express.js", "three.js", "d3.js", "nuxt.js", "chart.js", "nest.js",
})


# ---------------------------------------------------------------- +0 -0 no-op diff filtering


def _split_normalized_lines(text: str) -> List[str]:
    if not text:
        return []
    return text.replace("\r\n", "\n").splitlines()


def diff_line_counts(original: Optional[str], proposed: str) -> Tuple[int, int]:
    """Return ``(additions, deletions)`` matching the UI's line-level diff semantics.

    When ``original is None`` (newly created file), returns ``(len(proposed_lines), 0)``.
    When ``original`` and ``proposed`` differ only by CRLF vs LF or a single trailing
    newline, returns ``(0, 0)``.
    """
    new_lines = _split_normalized_lines(proposed)
    if original is None:
        return len(new_lines), 0
    old_lines = _split_normalized_lines(original)
    if old_lines == new_lines:
        return 0, 0

    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    additions = 0
    deletions = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace":
            deletions += i2 - i1
            additions += j2 - j1
        elif tag == "delete":
            deletions += i2 - i1
        elif tag == "insert":
            additions += j2 - j1
    return additions, deletions


def has_real_diff(original: Optional[str], proposed: str) -> bool:
    """True when ``proposed`` creates a new file or changes at least one line vs ``original``."""
    if original is None:
        return True
    additions, deletions = diff_line_counts(original, proposed)
    return (additions + deletions) > 0


def _read_disk_text(path: Path) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            return None
        return data.decode("utf-8", errors="replace")
    except OSError:
        return None


def _lookup_original(
    raw_path: str | Path,
    project: Optional[Path] = None,
    originals: Optional[Mapping[str, Optional[str]]] = None,
) -> Tuple[bool, Optional[str]]:
    """Return ``(found_in_originals_or_disk, original_text_or_None)``."""
    p = Path(raw_path)
    if not p.is_absolute() and project is not None:
        p = project / p
    resolved = p.resolve(strict=False)

    if originals is not None:
        for key in (str(raw_path), str(p), str(resolved)):
            if key in originals:
                return True, originals[key]
        target_norm = os.path.normcase(str(resolved))
        for k, v in originals.items():
            if os.path.normcase(str(Path(k).resolve(strict=False))) == target_norm:
                return True, v
            if project is not None:
                try:
                    rel = resolved.relative_to(project.resolve(strict=False)).as_posix().lower()
                    k_rel = str(k).replace("\\", "/")
                    while k_rel.startswith("./"):
                        k_rel = k_rel[2:]
                    if k_rel.lower() == rel:
                        return True, v
                except ValueError:
                    pass

    if not resolved.exists():
        return True, None
    if not resolved.is_file():
        return False, None
    return True, _read_disk_text(resolved)


def is_noop_staged_file(
    path: str | Path,
    proposed: str,
    *,
    project: Optional[Path] = None,
    originals: Optional[Mapping[str, Optional[str]]] = None,
) -> bool:
    """True when staging ``proposed`` for ``path`` would produce a ``+0 -0`` no-op diff."""
    found, original = _lookup_original(path, project=project, originals=originals)
    if not found or original is None:
        return False
    return not has_real_diff(original, proposed)


def filter_noop_staged_contents(
    project: Path,
    staged_contents: Mapping[str, str],
    originals: Optional[Mapping[str, Optional[str]]] = None,
) -> Dict[str, str]:
    """Return only staged entries that are not runtime caches and have a non-empty diff."""
    kept: Dict[str, str] = {}
    for raw_path, content in staged_contents.items():
        if project_tests.is_runtime_cache(raw_path):
            continue
        if is_noop_staged_file(raw_path, content, project=project, originals=originals):
            continue
        kept[raw_path] = content
    return kept


def _staged_for_path(
    raw_path: str,
    project: Path,
    staged_contents: Optional[Mapping[str, str]],
) -> Optional[str]:
    if not staged_contents:
        return None
    if raw_path in staged_contents:
        return staged_contents[raw_path]
    p = Path(raw_path)
    if not p.is_absolute():
        p = project / p
    norm = os.path.normcase(str(p.resolve(strict=False)))
    for k, v in staged_contents.items():
        kp = Path(k)
        if not kp.is_absolute():
            kp = project / kp
        if os.path.normcase(str(kp.resolve(strict=False))) == norm:
            return v
    return None


def filter_noop_file_entries(
    project: Path,
    entries: Sequence[Any],
    *,
    staged_contents: Optional[Mapping[str, str]] = None,
    originals: Optional[Mapping[str, Optional[str]]] = None,
) -> List[Any]:
    """Filter ``staged_files`` (strings) or ``Files Changed`` (dicts) to drop ``+0 -0`` no-ops."""
    kept: List[Any] = []
    for entry in entries:
        raw_path = str(entry.get("path") or "") if isinstance(entry, dict) else str(entry or "")
        if not raw_path or project_tests.is_runtime_cache(raw_path):
            continue
        staged_text = _staged_for_path(raw_path, project, staged_contents)
        if staged_text is not None:
            if is_noop_staged_file(raw_path, staged_text, project=project, originals=originals):
                continue
            kept.append(entry)
            continue
        # If no staged content, check disk vs explicit pre-run originals when supplied
        if originals is not None:
            found, orig = _lookup_original(raw_path, project=project, originals=originals)
            if found and orig is not None:
                p = Path(raw_path)
                if not p.is_absolute():
                    p = project / p
                disk_now = _read_disk_text(p)
                if disk_now is not None and not has_real_diff(orig, disk_now):
                    continue
        kept.append(entry)
    return kept


# ---------------------------------------------------------------- grounding guard


@dataclass
class RunTelemetry:
    """Ground-truth execution telemetry used to verify assistant prose claims."""

    real_modified_files: List[str] = field(default_factory=list)
    executed_commands: List[str] = field(default_factory=list)
    verifier_results: Optional[Dict[str, Any]] = None
    requested_files: List[str] = field(default_factory=list)
    edit_mode: bool = True
    project: Optional[Path] = None


@dataclass
class GroundingReport:
    """Result of deterministic grounding reconciliation."""

    text: str
    phantom_files: List[str] = field(default_factory=list)
    missing_requested_files: List[str] = field(default_factory=list)
    unverified_command_claims: List[str] = field(default_factory=list)
    failover_category: Optional[str] = None
    modified: bool = False


def _looks_like_source_file(token: str) -> bool:
    cleaned = token.strip().strip("\"'`()[]{}.,:;").replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.endswith("/") or "://" in cleaned:
        return False
    base = cleaned.rsplit("/", 1)[-1].lower()
    if base in _PRODUCT_NAMES:
        return False
    if base in _PLAIN_NAMES or base.startswith("dockerfile."):
        return True
    stem, dot, ext = base.rpartition(".")
    return bool(dot and stem and ext in _EXTENSIONS)


def _normalize_file_ref(raw: str, project: Optional[Path] = None) -> str:
    cleaned = str(raw or "").strip().strip("\"'`()[]{}.,:;").replace("\\", "/")
    if project is not None:
        try:
            p = Path(cleaned)
            if p.is_absolute():
                cleaned = p.resolve(strict=False).relative_to(project.resolve(strict=False)).as_posix()
        except (ValueError, OSError):
            pass
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _build_modified_index(files: Iterable[str], project: Optional[Path]) -> Tuple[Set[str], Set[str]]:
    rel_paths: Set[str] = set()
    basenames: Set[str] = set()
    for raw in files:
        norm = _normalize_file_ref(raw, project).lower()
        if not norm:
            continue
        rel_paths.add(norm)
        basenames.add(norm.rsplit("/", 1)[-1])
    return rel_paths, basenames


def _is_file_in_modified(candidate: str, rel_paths: Set[str], basenames: Set[str], project: Optional[Path]) -> bool:
    norm = _normalize_file_ref(candidate, project).lower()
    if not norm:
        return False
    if norm in rel_paths:
        return True
    if "/" in norm:
        return any(r == norm or r.endswith("/" + norm) for r in rel_paths)
    return norm in basenames


def _split_fenced_segments(text: str) -> List[Tuple[bool, str]]:
    """Split text into ``(is_code_block, segment_text)`` preserving exact newlines."""
    if not text:
        return []
    lines = text.splitlines(keepends=True)
    segments: List[Tuple[bool, str]] = []
    buf: List[str] = []
    in_code = False
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if not in_code:
                if buf:
                    segments.append((False, "".join(buf)))
                    buf = []
                in_code = True
                buf.append(line)
            else:
                buf.append(line)
                segments.append((True, "".join(buf)))
                buf = []
                in_code = False
        else:
            buf.append(line)
    if buf:
        segments.append((in_code, "".join(buf)))
    return segments


_OWN_SYSTEM_LINE_RE = re.compile(
    r"^(?:"
    r"Tests (?:passed|failed|are failing|did not finish|were not run)\b"
    r"|No test suite was found\b"
    r"|The edits are staged for your review\b"
    r"|Staged \d+ of \d+ file"
    r"|Not done:"
    r"|Also named in the request, but left unchanged:"
    r"|Named in the task but not changed:"
    r"|Next:"
    r"|Warning: files in the workspace changed"
    r"|>\s*(?:📝|🛠️|❌)"
    r"|⚡\s*\*Orchestrator Relay:"
    r")",
    re.IGNORECASE,
)

_NEGATED_EDIT_RE = re.compile(
    r"(?i)\b(?:not modified|not edited|not changed|left unchanged|unchanged|untouched|"
    r"was not (?:modified|edited|changed|updated|created)|were not (?:modified|edited|changed|updated|created)|"
    r"did not (?:modify|edit|change|update|create)|didn't (?:modify|edit|change|update|create)|"
    r"unable to (?:modify|edit|update|create)|could not (?:modify|edit|update|create)|"
    r"failed to (?:modify|edit|update|create)|no changes were made|over the limit|skipped)\b"
    r"|\[not modified\]"
)

_FILE_TOKEN = r"""[`"']?((?:[\w.-]+[\\/])*[\w.-]+\.[A-Za-z][A-Za-z0-9]{0,12}|(?:[\w.-]+[\\/])*(?:Dockerfile|Makefile|Procfile))(?=[`"']?(?:[\s,.;:)\]]|$))"""

_ACTIVE_EDIT_CLAIM_RE = re.compile(
    rf"(?i)\b(?:I(?:'ve| have)?\s+)?(?:successfully\s+)?"
    rf"(?:updated|edited|modified|created|wrote|written|changed|fixed|refactored|rewrote|patched|staged|saved|"
    rf"added\s+(?:[\w`\"'()-]+\s+){{0,4}}(?:to|in)|implemented\s+(?:[\w`\"'()-]+\s+){{0,4}}(?:to|in))"
    rf"\s+(?:the\s+)?(?:files?\s+)?(?P<list>{_FILE_TOKEN}(?:\s*(?:,|and|&)\s*(?:the\s+)?{_FILE_TOKEN})*)"
)

_PASSIVE_EDIT_CLAIM_RE = re.compile(
    rf"(?i){_FILE_TOKEN}[`\"']?\s+(?:has been|have been|was|were)\s+"
    rf"(?:successfully\s+)?(?:updated|edited|modified|created|written|changed|fixed|refactored|rewritten|patched|staged|saved)"
)

_BULLET_EDIT_CLAIM_RE = re.compile(
    rf"(?i)^\s*[-*•]\s*(?:\*\*)?{_FILE_TOKEN}[`\"']?(?:\*\*)?\s*[:—-]\s*"
    rf"(?:updated|edited|modified|created|added|fixed|refactored|rewrote|patched|staged|implemented|wrote)\b"
)

_NEGATED_CMD_RE = re.compile(
    r"(?i)\b(?:not run|has not been run|have not been run|was not run|were not run|"
    r"cannot run|can't run|could not run|couldn't run|unable to run|"
    r"did not run|didn't run|haven't run|hasn't run|wasn't run|weren't run|"
    r"not executed|was not executed|not tested|was not tested|not verified|"
    r"without running|skipped running|skipping)\b"
    r"|\[unverified"
)

_SUGGESTION_CMD_RE = re.compile(
    r"(?i)\b(?:you can|please|should|will|to verify|to test|to check|next:|run\s+[`\"']?[\w./-]+\s+to\b|"
    r"make sure|ensure(?:\s+that)?|so that|verify that|confirm that|expected to)\b"
)

_TEST_RUN_CLAIM_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:I(?:'ve| have)?\s+)?(?:successfully\s+)?(?:ran|executed)\s+(?:the\s+)?(?:unit\s+|full\s+|existing\s+|project'?s?\s+)?"
    r"(?:tests?|test suite|pytest|unittest|npm test|vitest|jest|go test|cargo test)\b"
    r"|\b(?:all\s+)?(?:\d+\s+)?(?:unit\s+)?tests?\s+(?:passed|pass|succeeded|are passing|have passed)\b"
    r"|\b(?:pytest|unittest|vitest|jest)\s+(?:passed|succeeded|reported\s+\d+\s+passed|exited\s+with\s+(?:code\s+)?0|is green|all green)\b"
    r"|\b\d+\s+passed(?:,\s*0\s+failed)?\b"
    r")"
)

_TOOL_CMD_CLAIM_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:I(?:'ve| have)?\s+)?(?:successfully\s+)?(?:ran|executed)\s+(?:the\s+)?[`\"']?"
    r"(?P<tool1>ruff|flake8|mypy|black|eslint|tsc|npm|npx|pip|uv|cargo|make|docker|git|python3?|py)\b"
    r"|\b[`\"']?(?P<tool2>ruff|flake8|mypy|black|eslint|tsc|npm\s+(?:test|run\s+build|install)|pip\s+install)[`\"']?\s+"
    r"(?:passed|succeeded|completed|reported\s+no\s+(?:errors|issues|warnings)|is\s+clean|exited\s+with\s+(?:code\s+)?0)\b"
    r")"
)


def _extract_files_from_span(span: str) -> List[str]:
    found: List[str] = []
    for m in re.finditer(_FILE_TOKEN, span):
        tok = m.group(1)
        if _looks_like_source_file(tok):
            cleaned = _normalize_file_ref(tok)
            if cleaned not in found:
                found.append(cleaned)
    return found


_CLAUSE_SPLIT_RE = re.compile(
    r"""(?i);\s*|(?<=[a-z0-9`"'\]\)])\.\s+(?=[A-Z])"""
    r"""|,\s+(?:while|whereas|but|however|though|although)\b"""
    r"""|,\s+and\s+(?=(?:[`"']?[\w./\\-]+[`"']?\s+(?:was|were|has|have|is|are|remained|stays?)\b|I\s+|we\s+|you\s+|please\s+|next:|no\s+|neither\s+|nothing\b))"""
)


def _split_clauses(line: str) -> List[str]:
    parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(line) if p and p.strip()]
    return parts or [line]


def _extract_claimed_files_in_line(line: str) -> List[str]:
    claimed: List[str] = []
    clauses = _split_clauses(line)
    for idx, clause in enumerate(clauses):
        if _NEGATED_EDIT_RE.search(clause):
            continue
        for m in _ACTIVE_EDIT_CLAIM_RE.finditer(clause):
            for f in _extract_files_from_span(m.group("list")):
                if f not in claimed:
                    claimed.append(f)
        for m in _PASSIVE_EDIT_CLAIM_RE.finditer(clause):
            tok = m.group(1)
            if _looks_like_source_file(tok):
                cleaned = _normalize_file_ref(tok)
                if cleaned not in claimed:
                    claimed.append(cleaned)
        if idx == 0:
            m_bullet = _BULLET_EDIT_CLAIM_RE.match(clause)
            if m_bullet:
                tok = m_bullet.group(1)
                if _looks_like_source_file(tok):
                    cleaned = _normalize_file_ref(tok)
                    if cleaned not in claimed:
                        claimed.append(cleaned)
    return claimed


def _command_matches_tool(executed_cmds: Sequence[str], verifier_cmd: str, tool: str) -> bool:
    t = tool.strip().lower().split()[0]
    pool = [*executed_cmds, verifier_cmd]
    for cmd in pool:
        c = cmd.lower()
        if not c:
            continue
        if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", c):
            return True
    return False


def _has_real_test_execution(executed_cmds: Sequence[str], verifier_status: str) -> bool:
    if verifier_status in {"passed", "failed", "already_failing", "timeout"}:
        return True
    for cmd in executed_cmds:
        if re.search(r"(?i)\b(?:pytest|unittest|npm\s+test|vitest|jest|go\s+test|cargo\s+test)\b", cmd):
            return True
    return False


def reconcile_response(text: str, telemetry: RunTelemetry) -> GroundingReport:
    """Deterministically verify assistant prose against ground-truth ``RunTelemetry``.

    - Annotates phantom file-edit claims with ``[Not modified]``.
    - Annotates fabricated command/test execution claims with
      ``[Unverified: no command was executed in this run]`` (or actual verifier status).
    - Computes ``failover_category`` (``no_edits_produced`` / ``partial_edits_missing``)
      in edit mode when requested files were claimed or missing without real edits.
    """
    project = telemetry.project
    rel_paths, basenames = _build_modified_index(telemetry.real_modified_files, project)
    executed_cmds = [str(c).strip() for c in (telemetry.executed_commands or []) if str(c).strip()]
    verifier = telemetry.verifier_results if isinstance(telemetry.verifier_results, dict) else {}
    verifier_status = str(verifier.get("status") or "").strip().lower()
    verifier_cmd = str(verifier.get("command") or "").strip()
    real_test_ran = _has_real_test_execution(executed_cmds, verifier_status)

    phantom_files: List[str] = []
    unverified_claims: List[str] = []
    modified = False

    out_segments: List[str] = []
    for is_code, seg in _split_fenced_segments(text or ""):
        if is_code:
            out_segments.append(seg)
            continue
        rebuilt_lines: List[str] = []
        for raw_line in seg.splitlines(keepends=True):
            line_ending = "\r\n" if raw_line.endswith("\r\n") else ("\n" if raw_line.endswith("\n") else "")
            line = raw_line[:-len(line_ending)] if line_ending else raw_line
            stripped = line.strip()

            if not stripped or _OWN_SYSTEM_LINE_RE.match(stripped):
                rebuilt_lines.append(raw_line)
                continue

            annotations: List[str] = []

            # 1. Check phantom file-edit claims
            claimed = _extract_claimed_files_in_line(line)
            line_phantoms: List[str] = []
            for fname in claimed:
                if not _is_file_in_modified(fname, rel_paths, basenames, project):
                    if fname not in phantom_files:
                        phantom_files.append(fname)
                    if fname not in line_phantoms:
                        line_phantoms.append(fname)
            if line_phantoms and NOT_MODIFIED_TAG.lower() not in line.lower():
                annotations.append(NOT_MODIFIED_TAG)

            # 2. Check fake command/test execution claims (evaluated per clause so suggestions/negations in another clause don't mask claims)
            for clause in _split_clauses(line):
                if _NEGATED_CMD_RE.search(clause) or _SUGGESTION_CMD_RE.search(clause):
                    continue
                test_match = _TEST_RUN_CLAIM_RE.search(clause)
                tool_match = _TOOL_CMD_CLAIM_RE.search(clause)
                if test_match:
                    claims_pass = bool(re.search(r"(?i)\b(?:passed|pass|succeeded|passing|green|exited\s+with\s+(?:code\s+)?0)\b", test_match.group(0)))
                    if not real_test_ran:
                        unverified_claims.append(test_match.group(0).strip())
                        annotations.append(UNVERIFIED_CMD_TAG)
                    elif claims_pass and verifier_status in {"failed", "already_failing", "timeout"}:
                        unverified_claims.append(test_match.group(0).strip())
                        annotations.append(f"[Unverified: actual verifier status is {verifier_status}]")
                elif tool_match:
                    claimed_tool = (tool_match.group("tool1") or tool_match.group("tool2") or "").strip()
                    if claimed_tool and not _command_matches_tool(executed_cmds, verifier_cmd, claimed_tool):
                        unverified_claims.append(tool_match.group(0).strip())
                        annotations.append(UNVERIFIED_CMD_TAG)

            if annotations:
                modified = True
                line = line.rstrip() + " " + " ".join(dict.fromkeys(annotations))
            rebuilt_lines.append(line + line_ending)
        out_segments.append("".join(rebuilt_lines))

    missing_requested: List[str] = []
    for req in telemetry.requested_files or []:
        norm_req = _normalize_file_ref(req, project)
        if norm_req and not _is_file_in_modified(norm_req, rel_paths, basenames, project):
            if norm_req not in missing_requested:
                missing_requested.append(norm_req)

    failover_category: Optional[str] = None
    if telemetry.edit_mode:
        if not telemetry.real_modified_files and (phantom_files or missing_requested):
            failover_category = NO_EDITS_PRODUCED
        elif missing_requested and phantom_files:
            phantom_rels, phantom_bases = _build_modified_index(phantom_files, project)
            if any(_is_file_in_modified(req, phantom_rels, phantom_bases, project) for req in missing_requested):
                failover_category = PARTIAL_EDITS_MISSING

    return GroundingReport(
        text="".join(out_segments),
        phantom_files=phantom_files,
        missing_requested_files=missing_requested,
        unverified_command_claims=unverified_claims,
        failover_category=failover_category,
        modified=modified,
    )


def extract_executed_commands(state: Mapping[str, Any], attempt: Optional[Mapping[str, Any]] = None) -> List[str]:
    """Collect commands that were actually approved/executed or run by the Verifier."""
    commands: List[str] = []
    attempts = [attempt] if attempt is not None else list(state.get("attempts") or [])
    for att in attempts:
        if not isinstance(att, Mapping):
            continue
        for perm in att.get("permission_events") or []:
            if not isinstance(perm, Mapping):
                continue
            if perm.get("decision") == "approved_once":
                kind = str(perm.get("tool_kind") or "").lower()
                if kind not in {"read", "search", "think", "fetch"}:
                    cmd = str(perm.get("command") or perm.get("tool_title") or "").strip()
                    if cmd and cmd not in commands:
                        commands.append(cmd)
        pet = att.get("post_edit_tests")
        if isinstance(pet, Mapping) and str(pet.get("status") or "").lower() in {"passed", "failed", "already_failing", "timeout"}:
            cmd = str(pet.get("command") or "").strip()
            if cmd and cmd not in commands:
                commands.append(cmd)

    sp_info = state.get("specialist_pipeline")
    if isinstance(sp_info, Mapping):
        verifier = sp_info.get("verifier")
        if isinstance(verifier, Mapping):
            tests = verifier.get("tests")
            if isinstance(tests, Mapping) and str(tests.get("status") or "").lower() in {"passed", "failed", "already_failing", "timeout"}:
                cmd = str(tests.get("command") or "").strip()
                if cmd and cmd not in commands:
                    commands.append(cmd)
    return commands


def extract_verifier_results(state: Mapping[str, Any], attempt: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Extract the most recent real Verifier / post-edit test result dict, if any."""
    if isinstance(attempt, Mapping) and isinstance(attempt.get("post_edit_tests"), Mapping):
        return dict(attempt["post_edit_tests"])
    sp_info = state.get("specialist_pipeline")
    if isinstance(sp_info, Mapping):
        verifier = sp_info.get("verifier")
        if isinstance(verifier, Mapping) and isinstance(verifier.get("tests"), Mapping):
            return dict(verifier["tests"])
    for att in reversed(list(state.get("attempts") or [])):
        if isinstance(att, Mapping) and isinstance(att.get("post_edit_tests"), Mapping):
            return dict(att["post_edit_tests"])
    return None
