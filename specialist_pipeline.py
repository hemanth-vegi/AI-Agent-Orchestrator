"""Edits as an assembly line: Scout -> Architect -> Editor (one file per call) -> Verifier.

Each phase goes to the free route that suits it, and each model sees only what its phase needs. Nothing here
writes to the workspace: finished files are handed to ``Hooks.stage`` and wait for the user's review.

orchestrator.py decides when to start a run and supplies everything that touches its state through ``Hooks``.
"""
from __future__ import annotations

import ast
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import project_tests
import provider_policy
import provider_streaming
import repo_context
import response_grounding
import workspace_guard

DEFAULTS: Dict[str, Any] = {
    "max_files": 8,
    "max_brief_tokens": 3000,
    "max_parallel_editors": 2,
    "max_file_chars": 60_000,
    "max_seconds": 600,
    "scout_seconds": 30,
    "architect_seconds": 60,
    "editor_seconds": 100,
    "copilot_seconds": 240,
}
DEFAULT_ROLES: Dict[str, List[str]] = {
    "scout": ["cline-gemini-flash", "cline-free-router"],
    "architect": ["cline-groq-llama3", "cline-nvidia-evaluation", "cline-gemini-flash", "copilot"],
    "editor": ["cline-cohere-direct", "cline-cloudflare-glm47-flash", "cline-gemini-flash", "copilot"],
    "diagnosis": ["cline-nvidia-evaluation", "cline-groq-llama3"],
    # Repairs only. The agent that wrote the failing file always comes last.
    "repair": ["cline-gemini-flash", "cline-cohere-direct", "cline-groq-llama3", "copilot", "cline-cloudflare-glm47-flash"],
}
# Code has about three characters per token. The project's usual estimate of four would let a brief grow too large.
CHARS_PER_TOKEN = 3
SCOUT_MAX_FILES = 12
# After one of these a provider is not asked again in this run. Other failures are about one answer only.
UNAVAILABLE = frozenset({
    "timeout", "network_error", "auth_error", "invalid_key", "quota_exhausted", "shared_quota", "rate_limit",
    "cooldown_active", "missing_key", "model_not_found", "transient_server_error", "exception", "blocked",
})


# ---------------------------------------------------------------- when to start


_EXTENSIONS = frozenset(
    "py pyi ipynb js jsx ts tsx mjs cjs vue svelte css scss less html htm json jsonc yaml yml toml cfg ini conf env "
    "md rst txt sql sh bash ps1 bat cmd java kt go rs c h cpp hpp cs rb php swift scala lua r tf hcl proto graphql "
    "xml svg csv lock gradle properties dockerfile example sample template".split()
)
_PLAIN_NAMES = frozenset({
    "dockerfile", "makefile", "procfile", "license", "gemfile", "rakefile", "jenkinsfile", ".gitignore",
    ".dockerignore", ".gitattributes", ".editorconfig", ".prettierrc", ".eslintrc",
})
_PRODUCTS = frozenset({
    "node.js", "next.js", "vue.js", "react.js", "express.js", "three.js", "d3.js", "nuxt.js", "chart.js", "nest.js",
})
_NOT_SOURCE_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "site-packages", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox",
})
_PATH = r"(?<![\w@/\\.:~-])\.?[\\/]?((?:[\w.-]+[\\/])*[\w.-]*\w)"
_COMMANDS = r"(?:python3?|py|pytest|ruff|mypy|npm|npx|node|git|pip|uv|docker|make|\.{0,2}[\\/]?[\w.\\/-]+\.exe)"
# Parts of a request that name files without asking to change them.
_CONTEXT_ONLY = (
    re.compile(rf"`{_COMMANDS}\s[^`\n]*`"),
    re.compile(rf"(?<![\w.-]){_COMMANDS}(?:\s+(?:-[\w=.-]+|[\w./\\-]+\.\w+|run|test|check|install|build))+"),
    re.compile(r"\b\w+\s*=\s*[\w.]+\.\w+"),
    re.compile(
        r"(?i)\b(?:do not|don't|never|without)\s+(?:touch|chang|modif|edit|updat|alter|remov|delet)\w*"
        r"(?:(?![.;]\s)[^\n;])*"
    ),
    re.compile(r"(?i)\b(?:like|similar to|same as|as in|see|based on|according to)\s+(?:the\s+)?[`\"']?[\w.\\/-]+\.\w+"),
    re.compile(r"(?i)[\w.\\/-]+\.\w+[`\"']?\s+(?:pass(?:es)?|fails?|is failing|succeeds?)\b"),
)
_WRITE_RE = re.compile(
    r"(?i)\b(?:add|build|change|convert|create|edit|extract|fix|generate|implement|integrate|make|migrate|modify|"
    r"move|patch|refactor|rename|replace|rewrite|save|scaffold|set up|split|update|write)\b"
)
_QUESTION_RE = re.compile(r"(?i)^\s*(?:what|why|how|where|which|who|when|explain|describe|summari[sz]e|is|are|does|do i)\b")
_NO_WRITE_RE = re.compile(r"(?i)\b(?:do not|don't)\s+(?:edit|change|modify|write|touch)\s+(?:any|the)?\s*(?:files?|code|anything)\b")
_MULTI_RE = re.compile(
    r"(?i)\bmulti[- ]?files?\b|\b(?:multiple|several|many|two|three|four|five|six|seven|eight|[2-9])\s+"
    r"(?:[\w-]+\s+){0,2}files\b"
    r"|\bscaffold\s+(?:(?:a|an|the|new|full|small)\s+)*(?:[\w-]+\s+){0,3}(?:project|package|app|application|service|api|module)\b"
    r"|\b(?:refactor|rename|migrate|change|replace|update)\b[^.\n]{0,80}\b(?:across|throughout)\s+(?:the\s+)?"
    r"(?:whole\s+|entire\s+)?(?:project|codebase|code base|repo(?:sitory)?|workspace|package|files|modules)\b"
)
_OPT_OUT_RE = re.compile(r"(?i)\b(?:no|skip|without|don't use|do not use)\s+(?:the\s+)?specialist[- ]pipeline\b")


def _looks_like_file(name: str) -> bool:
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base in _PLAIN_NAMES or base.startswith("dockerfile."):
        return True
    stem, dot, extension = base.rpartition(".")
    return bool(dot and stem and extension in _EXTENSIONS)


def requested_files(task: str, project: Path) -> List[str]:
    """Files, existing or not, that the request asks to create or change, as relative paths in order."""
    text = task
    for pattern in _CONTEXT_ONLY:
        text = pattern.sub(" ", text)
    found: Dict[str, str] = {}
    for match in re.finditer(_PATH, text):
        name = match.group(1).replace("\\", "/")
        if not _looks_like_file(name) or _NOT_SOURCE_DIRS.intersection(name.lower().split("/")):
            continue
        if name.lower() in _PRODUCTS and not (project / name).is_file():
            continue
        found.setdefault(name.lower(), name)
    # "update src/app.py ... in app.py" is one file.
    names = list(found.values())
    return [n for n in names if "/" in n or not any(other.lower().endswith("/" + n.lower()) for other in names)]


# Files that the request protects, or gives only as an example. They need no mention when they stay unchanged.
_HANDS_OFF_RE = re.compile(
    r"(?i)\b(?:do not|don't|never|without)\s+(?:edit|chang|modify|touch|alter)\w*[^\n]*?(?=[.;](?:\s|$)|\n|$)"
    r"|\((?:e\.g\.|for example|such as)[^)\n]*\)"
)


def is_multi_file_edit(task: str, project: Path) -> bool:
    """True for a request to change two or more files. Everything else stays on the standard path."""
    if not _WRITE_RE.search(task) or _QUESTION_RE.match(task) or _NO_WRITE_RE.search(task):
        return False
    return len(requested_files(task, project)) >= 2 or bool(_MULTI_RE.search(task))


def settings_from(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """The config block with defaults filled in. Without the block, or with an unusable one, the pipeline is off."""
    raw = cfg.get("specialist_pipeline")
    raw = raw if isinstance(raw, dict) else {"enabled": False}
    settings: Dict[str, Any] = {"enabled": raw.get("enabled", True) is True}
    for key, default in DEFAULTS.items():
        value = raw.get(key, default)
        valid = isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        settings[key] = type(default)(value) if valid else default
    settings["max_brief_tokens"] = min(settings["max_brief_tokens"], DEFAULTS["max_brief_tokens"])
    roles = raw.get("roles") if isinstance(raw.get("roles"), dict) else {}
    settings["roles"] = {
        role: [str(n) for n in roles[role]] if isinstance(roles.get(role), list) else list(names)
        for role, names in DEFAULT_ROLES.items()
    }
    switch = os.environ.get("ORCHESTRATOR_SPECIALIST_PIPELINE", "").strip()
    if switch == "0":
        settings["enabled"] = False
    return settings


def should_start(task: str, project: Path, settings: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    if not settings["enabled"] or payload.get("specialistPipeline") is False or _OPT_OUT_RE.search(task):
        return False
    return is_multi_file_edit(task, project)


# ---------------------------------------------------------------- data


@dataclass
class Reply:
    """One model answer. ``edits`` is set only by an agent that edits files itself in a review copy."""

    text: str = ""
    error_category: str = ""
    error: str = ""
    status_code: Optional[int] = None
    usage: Dict[str, Any] = field(default_factory=dict)
    model: str = ""
    edits: Optional[Dict[str, str]] = None


@dataclass
class Hooks:
    """What the pipeline needs from the orchestrator."""

    identity: Callable[[Dict[str, Any]], Tuple[str, str]]
    blocked: Callable[[Dict[str, Any]], str]  # why this route may not be used now; asked before every call
    copilot: Callable[[Dict[str, Any], str, Mapping[str, str], float], Reply]  # agent, prompt, staged files, seconds
    start_attempt: Callable[[Dict[str, Any]], None]
    finish_attempt: Callable[[Dict[str, Any]], None]
    save: Callable[[], None]
    stage: Callable[[str, str], None]
    run_tests: Callable[[Mapping[str, str]], Optional[project_tests.TestResult]]
    redact: Callable[[str], str]
    now: Callable[[], str]


@dataclass
class PlanItem:
    file: str
    action: str
    goal: str
    verify_hint: str = ""
    depends_on: List[str] = field(default_factory=list)
    wave: int = 1
    content: Optional[str] = None  # staged for review
    draft: Optional[str] = None  # applied, but it did not pass the syntax check
    problem: str = ""
    editor: str = ""  # who first wrote it, for display
    repairer: str = ""
    author: str = ""  # the agent whose answer is in ``content`` or ``draft``
    failed: set = field(default_factory=set)  # agents that gave no usable answer for this file
    repaired: bool = False
    test_repaired: bool = False


@dataclass
class Outcome:
    """status: complete, incomplete or no_plan (use the standard cascade)."""

    status: str
    text: str = ""
    reason: str = ""


# ---------------------------------------------------------------- pure helpers


def read_text(path: Path) -> Optional[str]:
    """Exact text of a UTF-8 file with its line endings, or None when it cannot be edited as text."""
    try:
        data = path.read_bytes()
        return None if b"\0" in data[:8192] else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def workspace_files(project: Path, limit: int = 2000) -> List[str]:
    """Relative paths of source files, shallow ones first."""
    found = []
    for path in project_tests._files(project):
        if len(found) >= limit:
            break
        if not workspace_guard.is_sensitive(path):
            found.append(path.relative_to(project).as_posix())
    return sorted(found, key=lambda name: (name.count("/"), name.lower()))


def outline(name: str, text: str, room: int) -> str:
    """The whole file when it fits, otherwise its Python signatures or its first lines."""
    text = text.replace("\r\n", "\n").strip("\n")
    if len(text) <= room:
        return text
    if name.endswith((".py", ".pyi")):
        try:
            tree = ast.parse(text.lstrip("\ufeff"))
        except (SyntaxError, ValueError):
            tree = None
        if tree is not None:
            lines = text.split("\n")
            kept = [
                f"{node.lineno}: {lines[node.lineno - 1].rstrip()}"
                for node in sorted(
                    (n for n in ast.walk(tree) if isinstance(n, (
                        ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))),
                    key=lambda n: n.lineno,
                )
            ]
            text = "(outline: line number and first line of each import, class and function)\n" + "\n".join(kept)
    if len(text) <= room:
        return text
    return text[:max(0, room - 20)].rsplit("\n", 1)[0] + "\n... (shortened)"


def build_brief(project: Path, files: Sequence[str], all_files: Sequence[str], extra: str, max_tokens: int) -> str:
    """Workspace structure, compact AST signatures, and relevant files, never longer than ``max_tokens``."""
    room = max_tokens * CHARS_PER_TOKEN
    listing, used = [], 0
    for name in all_files:
        if used + len(name) + 1 > room // 5:
            listing.append(f"... and {len(all_files) - len(listing)} more files")
            break
        listing.append(name)
        used += len(name) + 1
    parts = ["WORKSPACE FILES:\n" + ("\n".join(listing) or "(empty workspace)")]
    if extra.strip():
        parts.append("CONTEXT FROM THE CHAT:\n" + extra.strip()[:room // 5])

    # Concurrent batch read with workspace-boundary and secret-file guards.
    batch = repo_context.read_files(
        project,
        files,
        per_file_chars=max(room, 60_000),
        total_chars=max(room * 4, 240_000),
    )
    texts = [(item.relative_path, item.content) for item in batch if item.ok]

    # Compact AST / signature map capped tightly so Groq stays safely under 8K TPM.
    sig_room = min(room // 6, 1200)
    if sig_room >= 80 and texts:
        sig_parts: List[str] = []
        sig_used = 0
        for name, text in texts:
            left_sig = sig_room - sig_used - (2 if sig_parts else 0)
            if left_sig < 40:
                break
            sig = repo_context.extract_file_signatures(name, text, max_chars=min(400, left_sig))
            if sig:
                sig_parts.append(sig)
                sig_used += len(sig) + (2 if len(sig_parts) > 1 else 0)
        if sig_parts:
            parts.append("REPO SIGNATURES:\n" + "\n\n".join(sig_parts)[:sig_room])

    left = room - sum(len(p) + 2 for p in parts)
    # Small files first, so that the room they do not use goes to the larger ones.
    waiting = sorted(texts, key=lambda item: len(item[1]))
    for index, (name, text) in enumerate(waiting):
        header = f"--- {name} ({text.count(chr(10)) + 1} lines) ---\n"
        share = left // (len(waiting) - index) - len(header) - 2
        if share < 80:
            continue
        section = header + outline(name, text, share)
        parts.append(section)
        left -= len(section) + 2
    return "\n\n".join(parts)[:room]


def parse_json(text: str) -> Any:
    """The JSON value in an answer that may have a fence or a sentence around it. Raises ValueError."""
    text = text.strip().lstrip("\ufeff")
    fenced = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL | re.IGNORECASE)
    for candidate in ([fenced.group(1)] if fenced else []) + [text]:
        try:
            return json.loads(candidate)
        except ValueError:
            pass
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) or (isinstance(value, list) and (not value or isinstance(value[0], (dict, str)))):
            return value
    raise ValueError("the answer is not valid JSON")


def plan_path(project: Path, raw: Any) -> str:
    """A clean path relative to the workspace. Raises ValueError for anything outside it or protected."""
    name = str(raw or "").strip().strip("\"'`").replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    if not name or name.endswith("/"):
        raise ValueError(f"{raw!r} is not a file path")
    if re.match(r"[A-Za-z]:|[/~]", name) or ".." in name.split("/"):
        raise ValueError(f"{raw!r} is outside the workspace; use a path relative to its root")
    if re.search(r'[<>:"|?*\x00-\x1f]', name):
        raise ValueError(f"{raw!r} is not a valid file name")
    path = project / name
    if not workspace_guard.is_within_workspace(path, project):
        raise ValueError(f"{raw!r} is outside the workspace; use a path relative to its root")
    if workspace_guard.is_sensitive(path.resolve(strict=False)) or _NOT_SOURCE_DIRS.intersection(name.lower().split("/")):
        raise ValueError(f"{raw!r} is a protected file or folder")
    if path.is_dir():
        raise ValueError(f"{raw!r} is a folder")
    return name


def _parse_depends_on(raw: Any, project: Path, self_name: str) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw_list = [raw] if raw.strip() else []
    elif isinstance(raw, list):
        raw_list = raw
    else:
        raise ValueError("'depends_on' must be a list of relative file paths")
    deps: List[str] = []
    seen = {self_name.lower()}
    for entry in raw_list:
        if not isinstance(entry, str) or not entry.strip():
            continue
        dep = plan_path(project, entry)
        key = dep.lower()
        if key not in seen:
            seen.add(key)
            deps.append(dep)
    return deps


def parse_plan(text: str, project: Path) -> List[PlanItem]:
    """The Architect's checklist. Raises ValueError that says what is wrong, for the repair request."""
    data = parse_json(text)
    if isinstance(data, dict):
        data = next((data[k] for k in ("plan", "files", "checklist") if isinstance(data.get(k), list)), data)
    if not isinstance(data, list):
        raise ValueError("the top level must be a JSON array")
    items: Dict[str, PlanItem] = {}
    for number, entry in enumerate(data, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"item {number} must be an object")
        for key in ("file", "action", "goal"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ValueError(f"item {number} needs a non-empty string {key!r}")
        action = entry["action"].strip().lower()
        if action not in {"create", "edit"}:
            raise ValueError(f"item {number} has action {action!r}; only 'create' and 'edit' are allowed")
        name = plan_path(project, entry["file"])
        goal, hint = entry["goal"].strip(), str(entry.get("verify_hint") or "").strip()
        deps = _parse_depends_on(entry.get("depends_on"), project, name)
        same = items.get(name.lower())
        if same is not None:
            same.goal += "\n" + goal
            for dep in deps:
                if dep.lower() not in {d.lower() for d in same.depends_on} and dep.lower() != same.file.lower():
                    same.depends_on.append(dep)
            continue
        # The disk decides, not the model.
        items[name.lower()] = PlanItem(
            name, "edit" if (project / name).is_file() else "create", goal, hint, depends_on=deps
        )
    return list(items.values())


def compute_waves(items: Sequence[PlanItem]) -> Tuple[List[List[PlanItem]], bool]:
    """Group plan items into topological dependency waves.

    Returns ``(waves, has_cycle)``. Dependencies referencing files not in ``items``
    are treated as already satisfied (on disk). If a dependency cycle is detected,
    falls back cleanly to sequential single-file waves in the original plan order.
    """
    if not items:
        return [], False
    by_key = {item.file.lower(): item for item in items}
    remaining = list(items)
    completed: set[str] = set()
    waves: List[List[PlanItem]] = []

    while remaining:
        ready = [
            item for item in remaining
            if all(
                (dep.lower() not in by_key) or (dep.lower() in completed)
                for dep in item.depends_on
            )
        ]
        if not ready:
            # Cycle detected: fall back deterministically to sequential order.
            seq_waves = [[item] for item in items]
            for idx, item in enumerate(items, 1):
                item.wave = idx
            return seq_waves, True
        wave_num = len(waves) + 1
        for item in ready:
            item.wave = wave_num
            completed.add(item.file.lower())
        waves.append(ready)
        ready_keys = {item.file.lower() for item in ready}
        remaining = [item for item in remaining if item.file.lower() not in ready_keys]

    return waves, False


def _fenced_blocks(text: str) -> List[str]:
    blocks, current = [], None
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            if current is None:
                current = []
            else:
                blocks.append("\n".join(current))
                current = None
        elif current is not None:
            current.append(line)
    return blocks


def apply_answer(answer: str, item: PlanItem, base: Optional[str]) -> str:
    """The file's new content. Any path in the answer is ignored: the plan alone decides what is written.

    ``base`` is the current content, or None for a new file. Raises ValueError when nothing usable was sent.
    """
    import acp_provider_bridge as bridge

    text = bridge._join_split_blocks(answer.replace("\r\n", "\n"))
    patches = [m.group(0) for m in bridge._SEARCH_BLOCK_RE.finditer(text)]
    if patches and base:
        content = bridge.patch_text(base, "\n".join(patches) + "\n")
    elif patches:
        raise ValueError("SEARCH/REPLACE blocks were sent for a new file; the full content is needed")
    else:
        if item.file.lower().endswith((".md", ".rst")):
            # The file's own code blocks are inside the outer fence.
            whole = re.search(r"(?ms)^[ \t]*```[^\n]*\n(.*)\n[ \t]*```[ \t]*$", text)
            blocks = [whole.group(1)] if whole else []
        else:
            blocks = _fenced_blocks(text)
        if len(blocks) != 1:
            raise ValueError(f"expected one code block with the file, found {len(blocks)}")
        content = blocks[0].lstrip("\ufeff").rstrip() + "\n"
        if not content.strip():
            raise ValueError("the code block is empty")
        if re.search(r"(?m)^(?:@@ |--- a/|\+\+\+ b/)", content) and not item.file.endswith((".diff", ".patch")):
            raise ValueError("a unified diff was sent, which cannot be applied")
        # A new file has nothing on disk that a short answer could lose, only an earlier draft.
        if base and item.action == "edit" and not re.search(r"(?i)\brewrite\b|\b(?:whole|entire|full)\b|from scratch", item.goal):
            old = [line.strip() for line in base.splitlines() if line.strip()]
            new = {line.strip() for line in content.splitlines()}
            if old and sum(line in new for line in old) * 2 < len(old):
                raise ValueError("only a part of the file was sent, and it would replace all of it")
        if base and "\r\n" in base:
            content = content.replace("\n", "\r\n")
    if base is not None and not response_grounding.has_real_diff(base, content):
        raise ValueError("the answer changes nothing in the file")
    return content


def syntax_problem(name: str, new: str, old: str = "") -> str:
    """Why this file cannot be parsed, or an empty string. Costs no tokens."""
    lower, base = name.lower(), name.lower().rsplit("/", 1)[-1]
    if lower.endswith((".py", ".pyi")):
        import acp_provider_bridge as bridge

        return bridge.python_problem(new, old) if lower.endswith(".py") else ""
    text = new.lstrip("\ufeff")
    try:
        if lower.endswith(".json") and not base.startswith(("tsconfig", "jsconfig", "devcontainer")) and ".vscode/" not in lower:
            json.loads(text)
        elif lower.endswith(".toml"):
            import tomllib

            tomllib.loads(text.replace("\r\n", "\n"))
        elif lower.endswith((".yaml", ".yml")) and "{{" not in text and "{%" not in text:
            import yaml

            for _ in yaml.parse(text):  # grammar only, so custom tags are fine
                pass
    except ImportError:
        return ""  # this Python has no parser for the format
    except Exception as exc:
        return re.sub(r"\s+", " ", f"{type(exc).__name__}: {exc}")[:400]
    return ""


def is_test_file(name: str) -> bool:
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return bool(re.match(r"test_.*\.py$|.*_test\.py$|.*\.(?:test|spec)\.[cm]?[jt]sx?$", base))


# The place of a traceback line, unless it is outside the project: an absolute path, or one that starts with "..".
_PROJECT_FRAME = r"""(?:\s*File ")?((?![A-Za-z]:[\\/]|/|<|\.\.[\\/])[^\s:"]+\.\w+)(?::\d+:|", line \d+)"""


def failure_origins(output: str) -> List[Tuple[str, str]]:
    """For each failure in pytest or unittest output: the last project file in its traceback, and the error type.

    Files outside the project do not count.
    """
    found = []
    for _, part in _failure_parts(output):
        frames = re.findall(rf"(?m)^{_PROJECT_FRAME}", part)
        errors = re.findall(r"(?m)^(?:E\s+)?((?:\w+\.)*\w*(?:Error|Exception|Exit|Interrupt))\b", part)
        if frames:
            name = frames[-1].replace("\\", "/")
            # A plain `assert` in pytest shows only its own text.
            found.append((name[2:] if name.startswith("./") else name, errors[-1] if errors else "AssertionError"))
    return found


def _failure_parts(output: str) -> List[Tuple[str, str]]:
    """Title and text of each failure in pytest or unittest output, without the summary at the end."""
    pieces = re.split(r"(?m)^(?:_{3,} (.+?) _{3,}|((?:FAIL|ERROR): .+))$", output)
    parts = [(pieces[i] or pieces[i + 1], pieces[i + 2]) for i in range(1, len(pieces), 3)] or [("", output)]
    return [(title, re.split(r"(?m)^=+ (?:short test summary|warnings summary)", text)[0]) for title, text in parts]


_ERROR_LINE = r"(?:\w+\.)*\w*(?:Error|Exception|Exit|Interrupt)\b"


def failure_report(output: str, room: int = 2400) -> str:
    """Only what explains each failure: the project's own lines in the traceback, and the error."""
    parts = _failure_parts(output)
    blocks = []
    for title, text in parts:
        lines, errors, follow = [], [], 0
        for line in text.splitlines():
            line = line.rstrip()[:200]
            if re.match(_PROJECT_FRAME, line):
                follow = 3  # the statement at that place, which may take more than one line
                lines.append(line.strip())
            elif re.match(r"E\s", line) or re.match(_ERROR_LINE, line):
                follow = 0
                errors.append(line)
            elif line.startswith(">"):
                lines.append(line)
            elif follow and re.match(r"\s+\S", line) and not re.match(r'\s*(?:[\^~]+$|File ")', line):
                follow -= 1
                lines.append(line)
            else:
                follow = 0
        if not errors:
            continue
        # The first error lines hold the message. The rest is often a long diff.
        share = max(200, room // len(parts) - len(title) - 8)
        end = "\n".join(dict.fromkeys(errors[:8]))[:share]
        start = "\n".join(lines)
        left = share - len(end) - 1
        blocks.append("\n".join(filter(None, [f"[{title}]" if title else "", start[-left:] if left > 0 else "", end])))
    return "\n\n".join(blocks)[:room] or output.strip()[-room:]


def contract(name: str, text: str, used_in: str = "", room: int = 1500) -> str:
    """Signature and return values of each public Python function, or only of those that ``used_in`` mentions."""
    if not name.endswith(".py"):
        return ""
    try:
        tree = ast.parse(text.lstrip("\ufeff"))
    except (SyntaxError, ValueError):
        return ""
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    found = [("", n) for n in tree.body if isinstance(n, functions)]
    found += [(f"{c.name}.", n) for c in tree.body if isinstance(c, ast.ClassDef) for n in c.body if isinstance(n, functions)]
    blocks = []
    for owner, node in found:
        if node.name.startswith("_") and node.name != "__init__":
            continue
        word = owner[:-1] if node.name == "__init__" else node.name
        if used_in and not re.search(rf"\b{re.escape(word)}\b", used_in):
            continue
        returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        lines = [f"{owner}{node.name}({ast.unparse(node.args)}){returns}"]
        inner = _own_nodes(node)
        for item in inner:
            if not isinstance(item, ast.Return) or item.value is None:
                continue
            value = item.value
            if isinstance(value, ast.Name):  # show what was put into the variable that is returned
                for step in inner:
                    if isinstance(step, ast.Assign) and any(
                        re.match(rf"{re.escape(value.id)}(?:\[|$)", ast.unparse(target)) for target in step.targets
                    ):
                        lines.append("  " + ast.unparse(step)[:500])
            lines.append("  return " + ast.unparse(value)[:500])
        blocks.append("\n".join(dict.fromkeys(lines)))
    listing = "\n".join(blocks)
    return f"--- {name} ---\n{listing[:room]}" if listing else ""


def _own_nodes(function: ast.AST) -> List[ast.AST]:
    """The function's statements and expressions in source order, without those of functions inside it."""
    found: List[ast.AST] = []
    for child in ast.iter_child_nodes(function):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            found += [child, *_own_nodes(child)]
    return found


def staged_summary(items: Iterable[PlanItem]) -> str:
    """One or two lines about the files that are already done, so that later ones match them."""
    parts = []
    for item in items:
        if item.content is None:
            continue
        names = re.findall(r"(?m)^(?:async def|def|class) (\w+)", item.content) if item.file.endswith(".py") else []
        about = "defines " + ", ".join(names[:8]) if names else re.sub(r"\s+", " ", item.goal)[:90]
        parts.append(f"{item.file} ({about})")
    return "; ".join(parts)[:600]


# ---------------------------------------------------------------- prompts


SCOUT_RULES = (
    "You find the files that matter for a coding request. Answer with only a JSON array of at most 8 relative paths, "
    "taken exactly from the file list, most important first. No other text."
)
ARCHITECT_RULES = """You are the architect of a coding pipeline. Turn the request into a checklist of file changes.
Answer with only a JSON array, no other text:
[{"file": "relative/path", "action": "create" or "edit", "goal": "exact scoped change", "depends_on": ["core/file.py"], "verify_hint": "how to check it"}]
Rules:
- One item per file, and at most %d items, in the order they should be written: files that others depend on come first.
- Optional "depends_on": list of relative paths from this plan that must be edited first (default []). Put core modules in Wave 1 with "depends_on": [], and dependent files (CLI, callers, tests) with "depends_on" pointing to those core modules so they can be edited in parallel with refreshed signatures.
- Include every file the request asks to create or change. Leave out files it names only for context.
- Each file is written by another model that sees only that file and its goal, not the request. So put every exact name, value, version, signature and import that the file needs into its goal, in one to five sentences.
- Paths are relative to the workspace root. Never use absolute paths or "..".
- Only creating and editing files is possible. Do not plan commands, deletions or renames.
- If the request does not need file changes, answer []."""
CREATE_RULES = (
    "You write exactly one new file. Answer with only its complete content in one fenced code block. No explanation, "
    "no other files, no placeholders."
)
EDIT_FILE_RULES = """You edit exactly one existing file. Make only the change in the goal and keep everything else as it is.
Answer with only SEARCH/REPLACE blocks for this file, no explanation:
<<<<<<< SEARCH
exact current lines, copied character for character
=======
the new lines
>>>>>>> REPLACE
- SEARCH holds only the lines that change plus one or two lines around them, at most 25 lines, and must match one place.
- To insert, SEARCH for the line it goes after and repeat that line in REPLACE.
- Use several blocks for several places. Do not use unified diffs."""
DIAGNOSIS_RULES = """Tests fail after an edit. Name the one edited file that has to change and the smallest fix. Answer with only this JSON object:
{"file": "one of the edited files", "fix": "exact change in one to three sentences"}
- The REQUEST decides who is right, not the test. A test file can be the wrong one: it may expect a file name, path, pattern, key or value that neither the request nor the code uses. Then name the test file, and give the right values.
- Name the code only when it does not do what the request says. Never change correct code to satisfy a wrong test.
- Never suggest removing, skipping or weakening a test.
- If no edited file is at fault, use an empty string for "file"."""
KEEP_TESTS = (
    "Keep every test and what it checks. Correct only the setup, calls and expected values that do not match the code. "
    "Take file names and paths from what the code returns instead of guessing them."
)


# ---------------------------------------------------------------- the run


class Pipeline:
    def __init__(
        self, project: Path, task: str, settings: Mapping[str, Any], agents: Sequence[Dict[str, Any]],
        state: Dict[str, Any], hooks: Hooks, extra_context: str = "",
    ):
        self.project = Path(project).resolve()
        self.task, self.settings, self.state, self.hooks = task, settings, state, hooks
        self.extra_context = extra_context
        self.agents = {str(a.get("name")): a for a in agents}
        self.items: List[PlanItem] = []
        self.dropped: List[str] = []
        self.unavailable: Dict[str, str] = {}
        self.stopped = False  # the user refused an action, so nothing more may be started
        self.test_result: Optional[project_tests.TestResult] = None
        self.deadline = time.monotonic() + settings["max_seconds"]
        self.info: Dict[str, Any] = {"status": "running", "phases": {}, "plan": [], "waves": []}
        state["specialist_pipeline"] = self.info
        self._env: Optional[Dict[str, str]] = None
        self._lock = threading.RLock()
        self._tls = threading.local()
        self._next_attempt_number = len(state.get("attempts") or [])

    # ---- routes

    def routes(self, role: str) -> List[Dict[str, Any]]:
        """This role's agents that are in the zero-cost lineup. A local model is never one of them."""
        found = [self.agents[name] for name in self.settings["roles"][role] if name in self.agents]
        return [a for a in found if self.hooks.identity(a)[0].lower() != "ollama" and not a.get("local_only")]

    def ready(self) -> bool:
        return bool(self.routes("architect") and self.routes("editor"))

    def _seconds_left(self) -> float:
        return self.deadline - time.monotonic()

    def _call(self, agent: Dict[str, Any], phase: str, messages: List[Dict[str, str]], seconds: float,
              file: str = "", staged: Optional[Mapping[str, str]] = None) -> Optional[Reply]:
        """One recorded model call, or None when the route may not or cannot be used now."""
        provider, model = self.hooks.identity(agent)
        name, label = str(agent.get("name")), str(agent.get("label") or agent.get("name"))
        with self._lock:
            if self.stopped or provider in self.unavailable or self._seconds_left() < 5:
                return None
            self._next_attempt_number = max(self._next_attempt_number, len(self.state["attempts"])) + 1
            attempt: Dict[str, Any] = {
                "attempt_number": self._next_attempt_number, "agent": name, "label": label, "provider": provider,
                "model_id": model, "phase": phase, "file": file or None, "started_at": self.hooks.now(), "response": "",
            }
            why = self.hooks.blocked(agent) or self._too_large(provider, messages)
            if why:
                # A route that is too small for one prompt may still take the next one.
                if not why.startswith("Needs"):
                    self.unavailable[provider] = why
                attempt.update(outcome="skipped_not_suitable", error=self.hooks.redact(why), finished_at=self.hooks.now())
                self.state["attempts"].append(attempt)
                self._tls.last_attempt = attempt
                self.hooks.save()
                return None
            self._tls.last_attempt = attempt
            self.hooks.start_attempt(attempt)
        started = time.monotonic()
        seconds = min(self.settings["copilot_seconds"] if provider == "github" else seconds, self._seconds_left())
        try:
            if provider == "github":
                prompt = "\n\n".join(m["content"] for m in messages)
                reply = self.hooks.copilot(agent, prompt, staged or {}, seconds)
            else:
                reply = self._ask_provider(provider, model, messages, seconds)
        except Exception as exc:  # any adapter failure only means that the next route is tried
            category = "missing_key" if isinstance(exc, ValueError) else "exception"
            if type(exc).__name__ == "ProviderCooldownError":
                category = "cooldown_active"
            reply = Reply(error_category=category, error=str(exc))
        if not reply.error_category and not reply.text.strip() and not reply.edits:
            reply.error_category, reply.error = "empty_response", f"{label} returned no answer"
        used = provider_streaming.normalize_usage(reply.usage)
        chars = sum(len(m["content"]) for m in messages)
        guess = (provider_streaming.estimate_tokens(chars), provider_streaming.estimate_tokens(len(reply.text)))
        inp, out, total = used or (*guess, sum(guess))
        with self._lock:
            attempt.update(
                outcome="failed" if reply.error_category else "complete",
                model_id=reply.model or model,
                response=self.hooks.redact(reply.text)[:4000],
                error=self.hooks.redact(reply.error)[:400] or None,
                error_category=reply.error_category or None,
                error_summary=self.hooks.redact(reply.error)[:400] or None,
                status_code=reply.status_code,
                finished_at=self.hooks.now(),
                duration_seconds=round(time.monotonic() - started, 3),
                tokens={"input": inp, "output": out, "total": total, "estimated": used is None},
                provider_usage_metadata=[{"kind": "usage", **reply.usage}] if used else [],
                model_request_sent=True, agent_response_received=bool(reply.text.strip()), staged_files=[],
            )
            if reply.error_category == "user_denied":
                self.stopped = True
            if reply.error_category in UNAVAILABLE or (reply.status_code or 0) in {401, 402, 403, 404, 429}:
                self.unavailable[provider] = reply.error or reply.error_category
            phase_info = self.info["phases"].setdefault(
                phase, {"calls": 0, "seconds": 0.0, "input_tokens": 0, "output_tokens": 0, "routes": []})
            phase_info["calls"] += 1
            phase_info["seconds"] = round(phase_info["seconds"] + attempt["duration_seconds"], 3)
            phase_info["input_tokens"] += inp
            phase_info["output_tokens"] += out
            route = provider_policy.route_label(provider, attempt["model_id"])
            if route not in phase_info["routes"]:
                phase_info["routes"].append(route)
            self.hooks.finish_attempt(attempt)
        return reply

    def _too_large(self, provider: str, messages: List[Dict[str, str]]) -> str:
        limit = provider_policy.TOKENS_PER_MINUTE.get(provider)
        if not limit:
            return ""
        import acp_provider_bridge as bridge

        need = provider_streaming.estimate_tokens(sum(len(m["content"]) for m in messages)) + bridge.REPLY_RESERVE_TOKENS
        return f"Needs about {need} tokens and {provider.title()} allows {limit} a minute" if need > limit else ""

    def _ask_provider(self, provider: str, model: str, messages: List[Dict[str, str]], seconds: float) -> Reply:
        import acp_provider_bridge as bridge

        with self._lock:
            if self._env is None:
                self._env = bridge.load_env()
            env = self._env
        with provider_streaming.stream_limits(seconds), provider_streaming.hidden_text():
            raw = bridge.call_provider_messages(provider, model, messages, env, timeout=max(3, int(seconds)))
        result = bridge._coerce_provider_result(raw, provider, model)
        category, error = result.error_category or "", result.error_summary or ""
        if not category and bridge._is_token_depleted(result.finish_reason):
            category, error = "token_depleted", "The answer was cut off at the output limit"
        return Reply(result.text or "", category, error, result.status_code, result.usage or {}, result.model or model)

    def _fail_last(self, reason: str) -> None:
        """The last call worked, but its answer could not be used."""
        with self._lock:
            attempt = getattr(self._tls, "last_attempt", None)
            if attempt is None and self.state["attempts"]:
                attempt = self.state["attempts"][-1]
            if attempt is not None:
                attempt.update(
                    outcome="failed", error_category="unusable_answer", error=self.hooks.redact(reason)[:400],
                    error_summary=self.hooks.redact(reason)[:400],
                )
            self.hooks.save()

    @staticmethod
    def _step(label: str, detail: str = "") -> provider_streaming.Step:
        return provider_streaming.Step("pipeline", label, detail)

    def _who(self, agent: Dict[str, Any]) -> str:
        provider = self.hooks.identity(agent)[0]
        return {"github": "Copilot", "nvidia": "NVIDIA", "openrouter": "OpenRouter"}.get(provider, provider.title())

    # ---- phase 1

    def scout(self) -> str:
        every = workspace_files(self.project)
        by_name = {name.lower(): name for name in every}
        named = requested_files(self.task, self.project)
        started = time.monotonic()
        if len(named) >= 2:
            step = self._step("Scout: reading the named files", ", ".join(named))
            files, how = [by_name[n.lower()] for n in named if n.lower() in by_name], "local"
        else:
            step = self._step("Scout: finding the relevant files")
            files, how = self._ask_scout(every, by_name)
        brief = build_brief(self.project, files[:SCOUT_MAX_FILES], every, self.extra_context, self.settings["max_brief_tokens"])
        self.info["scout"] = {
            "source": how, "files": files, "brief_tokens": len(brief) // CHARS_PER_TOKEN,
            "seconds": round(time.monotonic() - started, 3),
        }
        self.hooks.save()
        step.finish("done", f"{len(files)} files read, brief of about {len(brief) // CHARS_PER_TOKEN} tokens ({how})")
        return brief

    def _ask_scout(self, every: List[str], by_name: Dict[str, str]) -> Tuple[List[str], str]:
        listing = "\n".join(every)[:self.settings["max_brief_tokens"] * CHARS_PER_TOKEN]
        messages = [
            {"role": "system", "content": SCOUT_RULES},
            {"role": "user", "content": f"REQUEST:\n{self.task[:6000]}\n\nFILE LIST:\n{listing or '(empty workspace)'}"},
        ]
        for agent in self.routes("scout") if every else []:
            reply = self._call(agent, "scout", messages, self.settings["scout_seconds"])
            if reply is None or reply.error_category:
                continue
            try:
                names = parse_json(reply.text)
                if isinstance(names, dict):
                    names = next(v for v in names.values() if isinstance(v, list))
                picked = [by_name[n] for n in (str(x).replace("\\", "/").lower() for x in names) if n in by_name]
            except (ValueError, StopIteration, TypeError):
                picked = []
            if picked:
                return list(dict.fromkeys(picked)), self._who(agent)
            self._fail_last("The answer named no file of this workspace")
        # Without a model: files whose name or folder is mentioned, then the project's own description.
        words = {w for w in re.findall(r"[a-z][a-z0-9]{2,}", self.task.lower())}
        likely = [n for n in every if words.intersection(re.findall(r"[a-z][a-z0-9]{2,}", n.lower().rsplit(".", 1)[0]))]
        basics = [n for n in every if n.lower() in {"readme.md", "pyproject.toml", "package.json", "main.py", "app.py"}]
        return list(dict.fromkeys([*likely[:8], *basics])), "local"

    # ---- phase 2

    def architect(self, brief: str) -> str:
        """Fill ``self.items``. Returns why there is no plan, or an empty string."""
        limit = self.settings["max_files"]
        rules = ARCHITECT_RULES % limit
        messages = [
            {"role": "system", "content": rules},
            {"role": "user", "content": f"REQUEST:\n{self.task}\n\n{brief}"},
        ]
        step = self._step("Architect: planning the files")
        why = "no architect is available"
        for agent in self.routes("architect"):
            ask = messages
            for _ in range(2):  # the answer, and one repair of it
                reply = self._call(agent, "architect", ask, self.settings["architect_seconds"])
                if reply is None:
                    break
                if reply.error_category:
                    why = reply.error or reply.error_category
                    break
                try:
                    plan = parse_plan(reply.text, self.project)
                except ValueError as exc:
                    why = str(exc)
                    self._fail_last(f"Plan rejected: {why}")
                    # Without the brief, so that both requests fit in Groq's limit for one minute.
                    ask = [
                        {"role": "system", "content": rules},
                        {"role": "user", "content": (
                            f"REQUEST:\n{self.task[:6000]}\n\nYour last answer was rejected: {why}\n\nLAST ANSWER:\n"
                            f"{reply.text[:4000]}\n\nSend the corrected JSON array only.")},
                    ]
                    continue
                self.items, self.dropped = plan[:limit], [i.file for i in plan[limit:]]
                self.info["architect"] = provider_policy.route_label(*self.hooks.identity(agent))
                self._save_plan()
                step.label = f"Architect: {len(self.items)} file{'s' if len(self.items) != 1 else ''} planned"
                step.finish("done", f"{', '.join(i.file for i in self.items)} ({self._who(agent)})")
                return ""
        step.finish("error", self.hooks.redact(why)[:200])
        return why

    def _save_plan(self) -> None:
        with self._lock:
            self.info["plan"] = [
                {"file": i.file, "action": i.action, "goal": self.hooks.redact(i.goal)[:1000],
                 "depends_on": list(i.depends_on), "wave": i.wave, "verify_hint": i.verify_hint[:300],
                 "status": "staged" if i.content is not None else "open", "editor": i.editor or None,
                 "problem": self.hooks.redact(i.problem)[:300] or None, "repaired": i.repaired,
                 "repaired_by": i.repairer or None}
                for i in self.items
            ]
            self.hooks.save()

    # ---- phase 3

    def _path(self, item: PlanItem) -> str:
        return str(self.project / item.file)

    def staged(self) -> Dict[str, str]:
        with self._lock:
            raw = {self._path(i): i.content for i in self.items if i.content is not None}
        return response_grounding.filter_noop_staged_contents(self.project, raw)

    def _original(self, item: PlanItem) -> Optional[str]:
        return read_text(self.project / item.file) if (self.project / item.file).is_file() else None

    def _reference(self, item: Optional[PlanItem], room: int = 9000) -> str:
        """Code that ``item`` has to match: other files of this run, named in the request, or imported by its tests."""
        with self._lock:
            staged = {i.file: i.content for i in self.items if i.content is not None}
        texts = [staged.get(item.file) or self._original(item) or ""] if item else list(staged.values())
        modules = {
            word for text in texts
            for line in re.findall(r"(?m)^\s*(?:from|import)\s+(.+)$", text) for word in re.findall(r"\w+", line)
        }
        every = workspace_files(self.project)
        named = [n for n in every if re.search(rf"(?<![\w-]){re.escape(n.rsplit('/', 1)[-1])}(?![\w-])", self.task)]
        imported = [n for n in every if n.endswith(".py") and n.rsplit("/", 1)[-1][:-3] in modules]
        names = [n for n in dict.fromkeys([*staged, *named, *imported]) if item is None or n.lower() != item.file.lower()]
        to_read = [n for n in names if n not in staged]
        batch_map = {
            r.relative_path: r.content
            for r in repo_context.read_files(self.project, to_read, per_file_chars=room, total_chars=room * 3)
            if r.ok
        } if to_read else {}
        parts: List[str] = []
        for index, name in enumerate(names):
            text = staged.get(name) or batch_map.get(name)
            share = room // (len(names) - index) - len(name) - 12
            if text and share > 80:
                parts.append(f"--- {name} ---\n{outline(name, text, share)}")
                room -= len(parts[-1]) + 2
        return "\n\n".join(parts)

    def edit(self, item: PlanItem, routes: Sequence[Dict[str, Any]], phase: str, title: str, problem: str = "",
             reference: str = "", contract_map: str = "") -> bool:
        """Get one usable answer for one file. True when it is staged; a broken one is kept as a draft."""
        original = self._original(item)
        if original is None and (self.project / item.file).is_file():
            item.problem = "it is not a UTF-8 text file"
            return False
        base = item.content if item.content is not None else item.draft if item.draft is not None else original
        messages = self._edit_messages(item, base, problem, reference, contract_map)
        for agent in routes:
            name, provider = str(agent.get("name")), self.hooks.identity(agent)[0]
            if provider != "github" and len(base or "") > self.settings["max_file_chars"]:
                item.problem = item.problem or "it is too large to send to a model"
                continue
            step = self._step(f"{title} {item.file}", self._who(agent))
            others = self.staged()
            if base is not None and base != original:
                others[self._path(item)] = base
            reply = self._call(agent, phase, messages, self.settings["editor_seconds"], item.file, others)
            if reply is None:
                step.finish("warning", f"{self._who(agent)} is not available")
                continue
            attempt = getattr(self._tls, "last_attempt", None)
            try:
                if reply.error_category:
                    raise ValueError(reply.error or reply.error_category)
                content = self._copilot_edit(reply.edits, item) if reply.edits is not None else apply_answer(
                    reply.text, item, base)
                if original is not None and not response_grounding.has_real_diff(original, content):
                    raise ValueError("the answer changes nothing in the file")
            except ValueError as exc:
                item.failed.add(name)
                item.problem = self.hooks.redact(str(exc))
                if not reply.error_category:
                    self._fail_last(str(exc))
                step.finish("error", f"{self._who(agent)}: {item.problem}"[:200])
                continue
            broken = syntax_problem(item.file, content, original or "")
            if broken:
                with self._lock:
                    if item.content is None:
                        item.draft, item.author = content, name
                        item.editor = item.editor or self._who(agent)
                    item.problem = broken
                    if attempt is not None:
                        attempt["syntax_error"] = self.hooks.redact(broken)[:400]
                step.finish("warning", f"{self._who(agent)}: the result has a syntax error")
                self._save_plan()
                return False
            with self._lock:
                item.content, item.draft, item.problem, item.author = content, None, "", name
                if phase == "repair" and item.editor:
                    item.repairer = self._who(agent)
                else:
                    item.editor = self._who(agent)
                if attempt is not None:
                    attempt["staged_files"], attempt["file_editing_verified"] = [self._path(item)], True
                self.hooks.stage(self._path(item), content)
            self._save_plan()
            step.finish("done", self._who(agent))
            return True
        self._save_plan()
        return False

    def _copilot_edit(self, edits: Mapping[str, str], item: PlanItem) -> str:
        """Only the planned file counts; anything else it changed in its copy is left there."""
        wanted = os.path.normcase(self._path(item))
        content = next((text for path, text in edits.items() if os.path.normcase(path) == wanted), None)
        if content is None:
            raise ValueError("Copilot made no change to this file")
        return content

    def _edit_messages(self, item: PlanItem, base: Optional[str], problem: str, reference: str,
                       contract_map: str = "") -> List[Dict[str, str]]:
        parts = [f"FILE: {item.file}", f"GOAL:\n{item.goal}"]
        with self._lock:
            done = staged_summary(i for i in self.items if i is not item)
        if done:
            parts.append(f"ALREADY DONE IN THIS RUN: {done}")
        if contract_map:
            parts.append(
                "LIVE SIGNATURES OF STAGED DEPENDENCY FILES "
                "(match these exact names, parameter defaults, and return keys; do not edit them):\n"
                + contract_map
            )
        if problem:
            parts.append(f"PROBLEM TO FIX NOW:\n{problem}")
        if reference:
            parts.append(f"REFERENCE, other files that this one must match. Do not edit them:\n{reference}")
        if base:
            parts.append(f"CURRENT CONTENT OF {item.file}:\n" + base.replace("\r\n", "\n"))
        return [
            {"role": "system", "content": EDIT_FILE_RULES if base else CREATE_RULES},
            {"role": "user", "content": "\n\n".join(parts)},
        ]

    def _wave_contract_map(self, item: PlanItem, staged_sigs: Mapping[str, str], max_chars: int = 2400) -> str:
        """Compact AST signature map for ``item`` from prior waves, prioritizing its ``depends_on`` files."""
        if not staged_sigs:
            return ""
        by_lower = {k.lower(): (k, v) for k, v in staged_sigs.items() if v}
        ordered_keys: List[str] = []
        for dep in item.depends_on:
            hit = by_lower.get(dep.lower())
            if hit and hit[0] not in ordered_keys:
                ordered_keys.append(hit[0])
        for k in staged_sigs:
            if k not in ordered_keys and k.lower() != item.file.lower():
                ordered_keys.append(k)
        sections: List[str] = []
        used = 0
        for key in ordered_keys:
            sig = staged_sigs.get(key) or ""
            if not sig:
                continue
            extra = len(sig) + (2 if sections else 0)
            if used + extra > max_chars:
                left = max_chars - used - (2 if sections else 0)
                if left >= 80:
                    sections.append(sig[:left])
                break
            sections.append(sig)
            used += extra
        return "\n\n".join(sections)

    def edit_all(self) -> None:
        waves, has_cycle = compute_waves(self.items)
        self.info["dependency_cycle_fallback"] = has_cycle
        self.info["waves"] = []
        # With one file there are no earlier ones to stay consistent with, so it gets the code around it instead.
        single_ref = self._reference(self.items[0], 6000) if len(self.items) == 1 else ""
        index_by_file = {item.file.lower(): idx for idx, item in enumerate(self.items, 1)}
        total = len(self.items)
        max_workers = max(1, int(self.settings.get("max_parallel_editors", 2)))
        staged_sigs: Dict[str, str] = {}

        for wave_idx, wave_items in enumerate(waves, 1):
            wave_started = time.monotonic()
            run_parallel = wave_idx >= 2 and len(wave_items) > 1 and max_workers > 1 and not has_cycle
            if run_parallel:
                def _run_one(target_item: PlanItem) -> None:
                    num = index_by_file[target_item.file.lower()]
                    if self.stopped or self._seconds_left() < 5:
                        target_item.problem = (
                            "you stopped the run" if self.stopped else "the time limit for this run was reached"
                        )
                        return
                    cmap = self._wave_contract_map(target_item, staged_sigs)
                    try:
                        self.edit(
                            target_item, self.routes("editor"), "editor",
                            f"Editor [{num}/{total}]", contract_map=cmap,
                        )
                    except Exception as exc:
                        target_item.problem = self.hooks.redact(f"parallel editor error: {exc}")

                workers = min(max_workers, len(wave_items))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_run_one, item) for item in wave_items]
                    for fut in as_completed(futures):
                        try:
                            fut.result()
                        except Exception:
                            pass
            else:
                for item in wave_items:
                    num = index_by_file[item.file.lower()]
                    if self.stopped or self._seconds_left() < 5:
                        item.problem = "you stopped the run" if self.stopped else "the time limit for this run was reached"
                        continue
                    cmap = self._wave_contract_map(item, staged_sigs) if wave_idx >= 2 else ""
                    self.edit(
                        item, self.routes("editor"), "editor", f"Editor [{num}/{total}]",
                        reference=single_ref, contract_map=cmap,
                    )

            # Re-extract live AST signatures from files staged in this wave for downstream waves.
            for item in wave_items:
                if item.content is not None:
                    sig = repo_context.extract_file_signatures(item.file, item.content, max_chars=900)
                    if sig:
                        staged_sigs[item.file] = sig

            self.info["waves"].append({
                "wave": wave_idx,
                "files": [i.file for i in wave_items],
                "parallel": run_parallel,
                "seconds": round(time.monotonic() - wave_started, 3),
            })
            self._save_plan()

    # ---- phase 4

    def _repair_routes(self, item: PlanItem) -> List[Dict[str, Any]]:
        """For a file with a mistake: another model than its author. For a missing one: the Editor again, or Copilot
        first when the primary editor already failed on it."""
        if item.author:
            # The author stays as the last resort, for when no other free route can be used.
            return sorted(self.routes("repair"), key=lambda a: (
                str(a.get("name")) == item.author, str(a.get("name")) in item.failed))
        routes = self.routes("editor")
        if routes and str(routes[0].get("name")) in item.failed:
            routes.sort(key=lambda a: (self.hooks.identity(a)[0] != "github", str(a.get("name")) in item.failed))
        return routes

    def _repair(self, item: PlanItem, problem: str, reference: str = "", *, for_tests: bool = False) -> bool:
        if for_tests:
            if item.test_repaired or self._seconds_left() < 5:
                return False
            item.test_repaired = True
            item.repaired = True
        else:
            if item.repaired or self._seconds_left() < 5:
                return False
            item.repaired = True
        return self.edit(item, self._repair_routes(item), "repair", "Repair:", problem, reference)

    def verify(self) -> None:
        step = self._step("Verifier: checking the files")
        missing = [i for i in self.items if i.content is None and i.draft is None]
        broken = [i for i in self.items if i.draft is not None]
        self.info["verifier"] = {
            "missing": [i.file for i in missing], "syntax_errors": [i.file for i in broken],
        }
        found = [f"{i.file}: not edited" for i in missing] + [f"{i.file}: syntax error" for i in broken]
        step.finish("warning" if found else "done", "; ".join(found) or "All planned files are staged and parse")
        for item in missing + broken:
            what = "The last answer had a syntax error" if item.draft is not None else "The last answer could not be used"
            self._repair(item, f"{what}: {item.problem}")

        self._run_tests()
        for _ in range(2):  # the code and its test may both need their one repair
            if self.test_result is None or self.test_result.status != "failed":
                break
            item, fix = self._diagnose(self.test_result)
            if item is None or not self._repair(item, fix, self._reference(item), for_tests=True):
                break
            self._run_tests()
        self._save_plan()

    def _run_tests(self) -> None:
        staged = self.staged()
        if not staged:
            return
        self.test_result = self.hooks.run_tests(staged)
        result = self.test_result
        if result is not None:
            self.info["verifier"]["tests"] = {
                "status": result.status, "command": result.command, "summary": result.summary,
                "seconds": round(result.seconds, 1),
            }

    def _contracts(self, item: PlanItem) -> str:
        """What the code under test takes and returns: for a test file, the functions it uses."""
        if not is_test_file(item.file):
            return contract(item.file, item.content or "")
        text = item.content or ""
        staged = {i.file: i.content for i in self.items if i.content is not None}
        modules = {w for line in re.findall(r"(?m)^\s*(?:from|import)\s+(.+)$", text) for w in re.findall(r"\w+", line)}
        names = [n for n in dict.fromkeys([*staged, *workspace_files(self.project)])
                 if n.endswith(".py") and not is_test_file(n) and n.rsplit("/", 1)[-1][:-3] in modules]
        found = (contract(n, staged.get(n) or read_text(self.project / n) or "", text) for n in names[:4])
        return "\n".join(filter(None, found))[:3000]

    def _diagnose(self, result: project_tests.TestResult) -> Tuple[Optional[PlanItem], str]:
        """The one staged file to repair for these failures, and what to tell its editor."""
        done = {i.file.lower(): i for i in self.items if i.content is not None and not i.test_repaired}
        if not done:
            return None, ""
        output = self.hooks.redact(result.output)
        origins = failure_origins(result.full_output or result.output)
        report = failure_report(self.hooks.redact(result.full_output or result.output))

        def note(item: PlanItem, fix: str = "") -> str:
            text = f"The project's tests fail with this change: {result.summary}\n{report}"
            contracts = self._contracts(item)
            text += f"\n\nSIGNATURES AND RETURN VALUES OF THE CODE NOW:\n{contracts}" if contracts else ""
            text += f"\n\nSUGGESTED FIX: {fix[:1000]}" if fix else ""
            return f"{text}\n\n{KEEP_TESTS}" if is_test_file(item.file) else text

        # An error other than a failed assertion, raised by a test's own line, is most likely the test's mistake.
        own_errors = {
            name.lower() for name, error in origins
            if is_test_file(name) and name.lower() in done and "Assert" not in error
        }
        suspect = done[own_errors.pop()] if len(own_errors) == 1 else None
        where = "\n".join(dict.fromkeys(f"- {error} raised in {name}" for name, error in origins)) or "- unknown"
        messages = [
            {"role": "system", "content": DIAGNOSIS_RULES},
            {"role": "user", "content": (
                f"REQUEST:\n{self.task[:4000]}\n\nEDITED FILES:\n" + "\n".join(f"- {i.file}" for i in done.values())
                + f"\n\nFILE CONTENTS:\n{self._reference(None)}\n\nWHERE THE FAILURES HAPPEN:\n{where}"
                + f"\n\nTEST FAILURES:\n{report}\n\nEND OF THE TEST OUTPUT:\n{output[-1500:]}")},
        ]
        for agent in self.routes("diagnosis"):
            reply = self._call(agent, "diagnosis", messages, self.settings["architect_seconds"])
            if reply is None or reply.error_category:
                continue
            try:
                found = parse_json(reply.text)
                name = str(found["file"]).replace("\\", "/").strip().lower()
                fix = str(found.get("fix") or "")
            except (ValueError, KeyError, TypeError, AttributeError):
                self._fail_last("The diagnosis was not valid JSON")
                continue
            if name in done:
                return done[name], note(done[name], fix)
            if not name:
                break
            self._fail_last("The diagnosis named a file that was not edited")
        else:
            # Without a diagnosis, repair only when the output leaves no doubt about the file.
            text = (result.full_output or result.output).replace("\\", "/")
            blamed = [i for i in done.values() if i.file in text] or list(done.values())
            if suspect is None and len(blamed) == 1:
                suspect = blamed[0]
        return (suspect, note(suspect)) if suspect is not None else (None, "")

    # ---- all phases

    def run(self) -> Outcome:
        started = time.monotonic()
        outcome = self._run()
        self.info["status"], self.info["seconds"] = outcome.status, round(time.monotonic() - started, 1)
        self.hooks.save()
        return outcome

    def _run(self) -> Outcome:
        why = self.architect(self.scout())
        if self.stopped:
            return Outcome("incomplete", "Stopped because you did not approve an action. Nothing was changed.")
        if why or not self.items:
            return Outcome("no_plan", reason=why or "the plan is empty")
        self.edit_all()
        self.verify()
        real_staged = self.staged()
        done = [i for i in self.items if i.content is not None and self._path(i) in real_staged]
        tests_fail = self.test_result is not None and self.test_result.status == "failed"
        complete = len(done) == len(self.items) and not self.dropped and not tests_fail
        return Outcome("complete" if complete else "incomplete", self.hooks.redact(self._summary(done)))

    def _summary(self, done: List[PlanItem]) -> str:
        total = len(self.items) + len(self.dropped)
        lines = [f"Staged {len(done)} of {total} file{'s' if total != 1 else ''} for your review.", ""]
        for i in done:
            adds, dels = response_grounding.diff_line_counts(self._original(i), i.content or "")
            repaired_note = f", then repaired once by {i.repairer}" if i.repairer else ""
            lines.append(
                f"- `{i.file}`: {'created' if i.action == 'create' else 'edited'} by {i.editor}{repaired_note} "
                f"(+{adds} -{dels})"
            )
        done_keys = {i.file.lower() for i in done}
        open_items = [i for i in self.items if i.file.lower() not in done_keys]
        if open_items or self.dropped:
            lines += ["", "Not done:"]
            lines += [f"- `{i.file}`: {i.problem.splitlines()[0][:200] if i.problem else 'no editor was available'}"
                      for i in open_items]
            lines += [f"- `{name}`: over the limit of {len(self.items)} files in one run" for name in self.dropped]
        planned = {i.file.lower() for i in self.items} | {name.lower() for name in self.dropped}
        asked = _HANDS_OFF_RE.sub(" ", self.task)
        unplanned = [n for n in requested_files(asked, self.project)
                     if not any(p == n.lower() or p.endswith("/" + n.lower()) for p in planned)]
        if unplanned:
            lines += ["", "Also named in the request, but left unchanged: " + ", ".join(f"`{n}`" for n in unplanned) + "."]
        if self.test_result is not None:
            lines += ["", project_tests.describe(self.test_result)]
        if open_items or self.dropped:
            lines += ["", "Next: review the staged files, then ask only for what is still missing." if done
                      else "Nothing was changed. Try again in a few minutes."]
        return "\n".join(lines)
