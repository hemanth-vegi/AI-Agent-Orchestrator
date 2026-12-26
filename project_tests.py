"""Runs a workspace's own tests against an edit, always in a temporary copy.

The copy holds the workspace plus the edits still waiting for review, so the user's files are never
changed by a test run. The real `.venv` and `node_modules` are used from where they are.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

from safety_guard import check_command_safety

TIMEOUT_SECONDS = 45.0
TAIL_LINES = 40
TAIL_CHARS = 3500
MAX_COPY_FILES = 8000
MAX_COPY_BYTES = 300 * 1024 * 1024
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_COPY_SECONDS = 20.0
MAX_SNAPSHOT_FILE_BYTES = 1024 * 1024
MAX_SNAPSHOT_BYTES = 40 * 1024 * 1024
COPY_PREFIX = "vega-tests-"
STALE_COPY_SECONDS = 3600

PYTHON_SUFFIXES = {".py", ".pyi", ".toml", ".cfg", ".ini", ".sql"}
NODE_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte", ".css", ".html"}
CODE_SUFFIXES = PYTHON_SUFFIXES | NODE_SUFFIXES | {".json", ".yml", ".yaml"}
_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".nox", ".idea", ".vscode",
}
# Written by running code, tests or linters. They are never an edit to the project.
RUNTIME_CACHE_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".hypothesis", ".pytype", ".ipynb_checkpoints",
})
_SECRET_NAME_RE = re.compile(r"(?i)KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH")
_FAILED_RE = re.compile(r"(?m)^(?:FAILED|ERROR) (.+?)(?: - (.*))?$")
_VARYING_RE = re.compile(r"0x[0-9a-fA-F]+|pytest-\d+|\d+\.\d+s\b")
_SUMMARY_RE = re.compile(r"\b\d+ (?:passed|failed|error|errors|skipped|deselected|xfailed|xpassed)\b")
_MISSING_MODULE_RE = re.compile(r"(?:ModuleNotFoundError|No module named|Cannot find module)")
_ABOUT_TESTS_RE = re.compile(r"(?i)\btests?\b|\bpytest\b|\bfailing\b")


class CopyError(RuntimeError):
    """The workspace could not be copied, so its tests cannot be run safely."""


@dataclass
class TestCommand:
    __test__ = False  # not a pytest class

    kind: str
    argv: List[str]
    label: str
    folder: str = "."


@dataclass
class TestResult:
    """status: passed, failed, already_failing, timeout, none, skipped or error."""

    __test__ = False

    status: str
    command: str = ""
    summary: str = ""
    output: str = ""
    failures: List[str] = field(default_factory=list)
    seconds: float = 0.0
    reasons: Dict[str, str] = field(default_factory=dict)
    full_output: str = ""
    failed_before: bool = False  # the same tests failed the same way without the edit


def is_runtime_cache(path: object) -> bool:
    """True for bytecode and tool caches, or anything inside such a folder."""
    name = str(path).replace("\\", "/").strip().strip('"').rstrip("/").lower()
    return name.endswith((".pyc", ".pyo")) or not RUNTIME_CACHE_DIRS.isdisjoint(name.split("/"))


def _is_link(path: str) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return True
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(reparse and stat.S_ISDIR(info.st_mode))


def _is_private_env(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(".env") and not lowered.endswith((".example", ".sample", ".template"))


def _files(project: Path) -> Iterator[Path]:
    """Workspace files without dependencies, caches, links or .env files."""
    for root, dirs, names in os.walk(project):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not _is_link(os.path.join(root, d))]
        for name in names:
            if not _is_private_env(name) and not is_runtime_cache(name):
                yield Path(root) / name


def snapshot_texts(project: Path) -> Dict[str, bytes]:
    """The workspace's small files as they were before the run, for agents that write straight to disk."""
    saved: Dict[str, bytes] = {}
    total = 0
    for count, path in enumerate(_files(project)):
        if count >= MAX_COPY_FILES or total >= MAX_SNAPSHOT_BYTES:
            break
        try:
            if path.stat().st_size <= MAX_SNAPSHOT_FILE_BYTES:
                saved[str(path)] = path.read_bytes()
                total += len(saved[str(path)])
        except OSError:
            continue
    return saved


# ---------------------------------------------------------------- finding the command


def _read(path: Path, staged: Mapping[str, str]) -> str:
    if str(path) in staged:
        return staged[str(path)]
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _has_python_tests(project: Path, staged: Mapping[str, str]) -> bool:
    def is_test(path: Path) -> bool:
        return path.suffix == ".py" and (path.stem.startswith("test_") or path.stem.endswith("_test"))

    if any(is_test(Path(p)) for p in staged):
        return True
    return any(is_test(p) for _, p in zip(range(MAX_COPY_FILES), _files(project)))


def _python_command(project: Path) -> Optional[TestCommand]:
    options = ["-q", "--tb=short", "--color=no", "--disable-warnings", "-p", "no:cacheprovider",
               "--continue-on-collection-errors"]
    for folder in (".venv", "venv"):
        for python, packages in (
            (Path(folder, "Scripts", "python.exe"), [project / folder / "Lib" / "site-packages"]),
            (Path(folder, "bin", "python"), list((project / folder / "lib").glob("python*/site-packages"))),
        ):
            if (project / python).is_file() and any((p / "pytest").is_dir() for p in packages):
                return TestCommand("python", [str(project / python), "-m", "pytest", *options], f"{python} -m pytest")
    pytest = shutil.which("pytest")
    return TestCommand("python", [pytest, *options], "pytest") if pytest else None


def _node_folder(project: Path, edited: List[Path], staged: Mapping[str, str]) -> Tuple[Optional[Path], str]:
    """The closest folder to the edited files that has a real `npm test` script, and that script."""
    folders: List[Path] = []
    for path in edited:
        if path.suffix.lower() in NODE_SUFFIXES or path.name == "package.json":
            folders += [parent for parent in path.parents if parent == project or project in parent.parents]
    for folder in dict.fromkeys([*folders, project]):
        try:
            manifest = json.loads(_read(folder / "package.json", staged) or "{}")
            script = str((manifest.get("scripts") or {}).get("test") or "").strip()
        except (AttributeError, ValueError):
            continue
        if script and "no test specified" not in script:
            return folder, script
    return None, ""


def find_test_command(
    project: Path, edited: List[Path], staged: Mapping[str, str]
) -> Tuple[Optional[TestCommand], str]:
    """The workspace's test command, or None and the reason there is none."""
    has_python = _has_python_tests(project, staged)
    node_folder, script = _node_folder(project, edited, staged)
    suffixes = {p.suffix.lower() for p in edited}
    prefer_node = bool(suffixes & NODE_SUFFIXES) and not suffixes & {".py", ".pyi"}
    if node_folder is not None and (prefer_node or not has_python):
        verdict, _ = check_command_safety(script)
        if verdict == "BLOCK":
            return None, "The project's npm test script contains a command that is not allowed to run automatically"
        npm = shutil.which("npm")
        if npm is None:
            return None, "The project uses npm test, but npm is not installed"
        folder = node_folder.relative_to(project).as_posix()
        return TestCommand("node", [npm, "test"], "npm test" + ("" if folder == "." else f" in {folder}"), folder), ""
    if has_python:
        command = _python_command(project)
        return command, "" if command else "The project has Python tests, but pytest is not installed"
    return None, ""


# ---------------------------------------------------------------- the temporary copy


def _link_dir(source: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(source), str(link))
    else:
        os.symlink(source, link, target_is_directory=True)


def _link_node_modules(source: Path, target: Path, links: List[Path]) -> None:
    """A real folder of links, so caches that tools keep in node_modules stay in the copy."""
    target.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        if entry.name == ".bin":
            shutil.copytree(entry, target / ".bin", dirs_exist_ok=True)
        elif entry.is_dir():
            if not entry.name.startswith(".") or entry.name == ".pnpm":
                _link_dir(entry, target / entry.name)
                links.append(target / entry.name)
        else:
            shutil.copy2(entry, target / entry.name)


def _force_remove(function, path, _error) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        function(path)
    except OSError:
        pass


def _remove_copy(folder: Path, links: List[Path]) -> None:
    # Links go first and on their own, so nothing can reach through them into the real folder.
    for link in links:
        try:
            os.rmdir(link) if os.name == "nt" else os.unlink(link)
        except OSError:
            pass
    for _ in range(5):
        shutil.rmtree(folder, onerror=_force_remove)
        if not folder.exists():
            return
        time.sleep(0.2)


def _remove_stale_copies() -> None:
    """Copies left behind when an earlier run was stopped from outside."""
    for folder in Path(tempfile.gettempdir()).glob(COPY_PREFIX + "*"):
        try:
            if time.time() - folder.stat().st_mtime < STALE_COPY_SECONDS:
                continue
        except OSError:
            continue
        links = [e for m in (folder / "workspace").rglob("node_modules") if m.is_dir() for e in m.iterdir()
                 if _is_link(str(e))]
        _remove_copy(folder, links)


def _copy_workspace(project: Path, target: Path, overlay: Mapping[str, object],
                    command: Optional[TestCommand] = None, links: Optional[List[Path]] = None) -> None:
    started, total = time.monotonic(), 0
    target.mkdir(parents=True)
    for count, path in enumerate(_files(project)):
        try:
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                continue
            total += size
            if count >= MAX_COPY_FILES or total > MAX_COPY_BYTES or time.monotonic() - started > MAX_COPY_SECONDS:
                raise CopyError("The project is too large to copy for a test run")
            destination = target / path.relative_to(project)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
        except OSError:
            continue
    for raw, content in overlay.items():
        try:
            destination = target / Path(raw).relative_to(project)
        except ValueError:
            continue
        if ".." in destination.parts:
            continue
        if content is None:
            destination.unlink(missing_ok=True)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            destination.write_bytes(content)
        else:
            destination.write_text(str(content), encoding="utf-8", newline="")
    if command is not None and links is not None and command.kind == "node":
        folder = project / command.folder
        while True:
            if (folder / "node_modules").is_dir():
                _link_node_modules(
                    folder / "node_modules", target / folder.relative_to(project) / "node_modules", links
                )
            if folder == project:
                break
            folder = folder.parent


class ReviewCopy:
    """A copy of the workspace for an agent that writes files itself, so its edits can be reviewed first."""

    def __init__(self, project: Path, staged: Mapping[str, str]):
        _remove_stale_copies()
        self.project = Path(project).resolve()
        self._folder = Path(tempfile.mkdtemp(prefix=COPY_PREFIX)).resolve()
        self.path = self._folder / "workspace"
        try:
            _copy_workspace(self.project, self.path, staged)
            self._before = self._contents()
        except BaseException:
            self.remove()
            raise

    def _contents(self) -> Dict[str, bytes]:
        found: Dict[str, bytes] = {}
        for path in _files(self.path):
            try:
                if path.stat().st_size <= MAX_SNAPSHOT_FILE_BYTES:
                    found[path.relative_to(self.path).as_posix()] = path.read_bytes()
            except OSError:
                continue
        return found

    def edits(self) -> Dict[str, str]:
        """New and changed text files, by their path in the real workspace."""
        changed: Dict[str, str] = {}
        for name, data in self._contents().items():
            if self._before.get(name) != data:
                try:
                    changed[str(self.project / name)] = data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
        return changed

    def remove(self) -> None:
        _remove_copy(self._folder, [])


# ---------------------------------------------------------------- running


def _test_env(copy: Path, kind: str) -> Dict[str, str]:
    """No provider keys, and no orchestrator settings, for code that a model has just written."""
    env = {
        k: v for k, v in os.environ.items()
        if not _SECRET_NAME_RE.search(k) and not k.upper().startswith(("ORCH", "_ORCH", "PYTHON", "PYTEST"))
    }
    env.update(CI="1", NO_COLOR="1", COLUMNS="200", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    if kind == "python":
        # Ahead of site-packages, so a project installed with `pip install -e` is not tested from its real folder.
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in (copy, copy / "src") if p.is_dir())
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _tail(text: str) -> str:
    lines = [line.rstrip() for line in text.strip().splitlines()]
    return "\n".join(lines[-TAIL_LINES:])[-TAIL_CHARS:]


def run_in_copy(
    project: Path, command: TestCommand, overlay: Mapping[str, object], timeout: float = TIMEOUT_SECONDS
) -> TestResult:
    """One test run in a fresh copy of the workspace. An overlay value of None leaves that file out."""
    _remove_stale_copies()
    folder = Path(tempfile.mkdtemp(prefix=COPY_PREFIX)).resolve()
    copy, log_path = folder / "workspace", folder / "output.txt"
    links: List[Path] = []
    started = time.monotonic()
    timed_out = False
    try:
        _copy_workspace(project, copy, overlay, command, links)
        started = time.monotonic()
        # Output goes to a file: a process the tests leave running would hold a pipe open.
        with open(log_path, "wb") as log:
            proc = subprocess.Popen(
                command.argv, cwd=copy / command.folder, env=_test_env(copy, command.kind),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt",
            )
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                if proc.poll() is None:
                    _kill_tree(proc)
        seconds = time.monotonic() - started
        text = log_path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
        # Paths in the output should lead to the user's files, not to a folder that is about to go.
        text = text.replace(str(copy) + os.sep, "").replace(str(copy), ".")
    except CopyError as exc:
        return TestResult("skipped", command.label, str(exc))
    except OSError as exc:
        return TestResult("error", command.label, f"The tests could not be started: {exc}")
    finally:
        _remove_copy(folder, links)

    output = _tail(text)
    if timed_out:
        return TestResult("timeout", command.label, f"Stopped after {timeout:g}s", output, seconds=seconds)
    if command.kind == "python" and proc.returncode == 5:
        return TestResult("none", command.label, "pytest found no tests to run", output, seconds=seconds)
    counts = next((line.strip(" =") for line in reversed(text.splitlines()) if _SUMMARY_RE.search(line)), "")
    counts = re.sub(r" in [\d.]+s.*$", "", counts) if command.kind == "python" else ""
    found = _FAILED_RE.findall(text) if command.kind == "python" else []
    reasons = {test: _VARYING_RE.sub("", reason) for test, reason in found}
    passed = proc.returncode == 0
    summary = counts or ("All tests passed" if passed else f"Exit code {proc.returncode}")
    return TestResult("passed" if passed else "failed", command.label, summary, output, list(reasons), seconds, reasons, text)


def _runs_through(result: TestResult, project: Path, edited: List[Path]) -> bool:
    """True when a failure's traceback passes through code in an edited file."""
    names = {p.relative_to(project).as_posix() for p in edited}
    # Python: `pkg/mod.py:12: in func`. An import that fails is `in <module>` and is not about the edit.
    frames = re.findall(r"(?m)^(\S+?):\d+: in (?!<module>)", result.full_output)
    if not result.failures:
        frames = re.findall(r"([\w.@/\\-]+\.\w+):\d+", result.full_output)
    return any(frame.replace("\\", "/").lstrip("./") in names for frame in frames)


def check_edit(
    project: Path,
    command: TestCommand,
    overlay: Mapping[str, str],
    originals: Mapping[str, Optional[bytes]],
    edited: List[Path],
    task: str,
    timeout: float = TIMEOUT_SECONDS,
    baseline: Optional[TestResult] = None,
) -> Tuple[TestResult, Optional[TestResult]]:
    """Test the edit. On failure, also test the workspace without it, so old failures are not blamed on it.

    Returns the result and the run without the edit, which a second check can reuse.
    """
    result = run_in_copy(project, command, overlay, timeout)
    if result.status != "failed":
        return result, baseline
    if baseline is None:
        baseline = run_in_copy(project, command, originals, timeout)
    if baseline.status != "failed":
        return result, baseline
    old = set(baseline.failures)
    # A test that failed before but now fails differently is one that the edit reached and did not get right.
    new = [item for item in result.failures if item not in old or result.reasons[item] != baseline.reasons[item]]
    if new:
        result.failures = new + [item for item in result.failures if item not in new]
        return result, baseline
    if result.failures and not old:
        return result, baseline
    # The same tests failed before. If they run the edited code, or the task is about them, the job is not done.
    if _runs_through(result, project, edited) or (
        _ABOUT_TESTS_RE.search(task) and not _MISSING_MODULE_RE.search(result.output)
    ):
        result.failed_before = True
        return result, baseline
    result.status = "already_failing"
    return result, baseline


def describe(result: TestResult) -> str:
    """One or two plain sentences for the chat."""
    ran = f"`{result.command}`, {result.seconds:.1f}s" if result.seconds else f"`{result.command}`"
    if result.status == "passed":
        return f"Tests passed: {result.summary} ({ran})."
    if result.status == "failed":
        named = "".join(f"\n- `{item}`" for item in result.failures[:5])
        more = f"\n- and {len(result.failures) - 5} more" if len(result.failures) > 5 else ""
        before = " These tests also failed before this edit, so it has not fixed them." if result.failed_before else ""
        return f"Tests failed: {result.summary} ({ran}).{before}{named}{more}"
    if result.status == "already_failing":
        return (
            f"Tests are failing, but the same ones failed before this edit: {result.summary} ({ran}). "
            "No new failures were found."
        )
    if result.status == "timeout":
        return f"Tests did not finish: `{result.command}` was stopped after {result.seconds:.0f}s, so this edit is not verified."
    if result.status == "none":
        return "No test suite was found in this project, so this edit was not tested."
    return f"Tests were not run: {result.summary}."


# ---------------------------------------------------------------- one run's test checks


class PostEditCheck:
    """Tests the edits of one orchestrator run, and remembers what later attempts need to know."""

    def __init__(
        self,
        project: Path,
        task: str,
        *,
        approve,
        on_start=lambda label: None,
        originals: Optional[Mapping[str, bytes]] = None,
        search: bool = True,
        timeout: float = TIMEOUT_SECONDS,
    ):
        """`approve(label)` decides if the command may run; it is asked once. `on_start` announces each check."""
        self.project = Path(os.path.realpath(project))
        self.task = task
        self.timeout = timeout
        self.search = search  # False when the "project" is only a folder like the Desktop
        self.originals = dict(originals or {})
        self.last: Optional[TestResult] = None
        self.failed_at: Optional[float] = None
        self.repairs = 0
        self.handoffs = 0
        self._approve = approve
        self._on_start = on_start
        self._approved: Optional[bool] = None
        self._baseline: Optional[TestResult] = None
        self._checked: object = None

    @property
    def failing(self) -> bool:
        return self.last is not None and self.last.status == "failed"

    def _resolve(self, raw: str) -> Path:
        return Path(os.path.realpath(raw if os.path.isabs(raw) else self.project / raw))

    def check(self, staged: Mapping[str, str], changed: List[str]) -> Optional[TestResult]:
        """Test the current edits. None means that no code in the workspace was edited."""
        overlay = {str(self._resolve(p)): text for p, text in staged.items()}
        on_disk = [str(self._resolve(p)) for p in changed]
        edited = [
            path for path in map(Path, dict.fromkeys([*overlay, *on_disk]))
            if path.suffix.lower() in CODE_SUFFIXES and self.project in path.parents
        ]
        if not edited:
            return None
        state = (sorted(overlay.items()), sorted((p, _fingerprint(p)) for p in on_disk))
        if self.last is not None and state == self._checked:
            return self.last
        self._checked = state
        self.last = self._run(overlay, on_disk, edited)
        if self.failing and self.failed_at is None:
            self.failed_at = time.monotonic()
        return self.last

    def _run(self, overlay: Dict[str, str], on_disk: List[str], edited: List[Path]) -> TestResult:
        command, reason = find_test_command(self.project, edited, overlay) if self.search else (None, "")
        if command is None:
            return TestResult("skipped", summary=reason) if reason else TestResult("none")
        if self._approved is None:
            self._approved = bool(self._approve(command.label))
        if not self._approved:
            return TestResult("skipped", command.label, "you did not approve running them")
        self._on_start(command.label)
        before = {p: self.originals.get(p) for p in on_disk if p not in overlay}
        result, self._baseline = check_edit(
            self.project, command, overlay, before, edited, self.task, self.timeout, self._baseline
        )
        return result

    def repair_note(self) -> str:
        """What the next attempt is told about the failure."""
        assert self.last is not None
        return (
            f"The project's tests ({self.last.command}) FAIL with the current edits: {self.last.summary}\n"
            f"--- last lines of the test output ---\n{self.last.output}\n--- end of the test output ---\n"
            "The edits made so far are kept and are included in the file contents you see. Fix the code so that these "
            "tests pass, with the smallest edit. Do not send the earlier edits again, and do not change or remove a "
            "test unless the task asks for that."
        )


def _fingerprint(path: str) -> Tuple[int, int]:
    try:
        info = os.stat(path)
        return info.st_mtime_ns, info.st_size
    except OSError:
        return 0, -1
