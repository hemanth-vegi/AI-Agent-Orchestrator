"""The project's own tests judge an edit, in a temporary copy, with one repair and one handoff at most."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

import orchestrator
import project_tests as pt

ROOT = Path(__file__).resolve().parents[1]
BROKEN, GOOD = "def add(a, b):\n    return a * b\n", "def add(a, b):\n    return a + b\n"
ORIGINAL = "def add(a, b):\n    return b + a\n"
TEST_ADD = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
npm = pytest.mark.skipif(shutil.which("npm") is None, reason="npm is not installed")


@pytest.fixture(autouse=True)
def own_temp_folder(tmp_path, monkeypatch):
    """Lets each test prove that no copy is left behind."""
    folder = tmp_path
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(folder))
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    yield folder
    assert not list(folder.glob(pt.COPY_PREFIX + "*"))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "tests").mkdir(parents=True)
    (root / "calc.py").write_text(ORIGINAL)
    (root / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
    (root / "tests" / "test_calc.py").write_text(TEST_ADD)
    return root


def tree(root: Path) -> dict[str, tuple[bytes, int]]:
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def checker(project: Path, **kwargs) -> pt.PostEditCheck:
    kwargs.setdefault("approve", lambda label: True)
    return pt.PostEditCheck(project, kwargs.pop("task", "Change add"), **kwargs)


def staged(project: Path, text: str, name: str = "calc.py") -> dict[str, str]:
    return {str(project / name): text}


# ---------------------------------------------------------------- finding the command


def test_the_project_venv_is_preferred_and_needs_pytest_installed(project, monkeypatch):
    monkeypatch.setattr(pt.shutil, "which", lambda name: f"/bin/{name}")
    assert pt.find_test_command(project, [project / "calc.py"], {})[0].argv[0] == "/bin/pytest"
    python = project / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"")
    assert pt.find_test_command(project, [project / "calc.py"], {})[0].label == "pytest"
    (project / ".venv" / "Lib" / "site-packages" / "pytest").mkdir(parents=True)
    command, _ = pt.find_test_command(project, [project / "calc.py"], {})
    assert command.argv[:3] == [str(python), "-m", "pytest"]
    assert command.label == str(Path(".venv", "Scripts", "python.exe")) + " -m pytest"


def test_no_suite_no_runner_and_unsafe_scripts_are_told_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(pt.shutil, "which", lambda name: "npm" if name == "npm" else None)
    (tmp_path / "app.py").write_text("x = 1\n")
    assert pt.find_test_command(tmp_path, [tmp_path / "app.py"], {}) == (None, "")
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1'}}))
    assert pt.find_test_command(tmp_path, [tmp_path / "a.js"], {}) == (None, "")
    package.write_text(json.dumps({"scripts": {"test": "rm -rf build && jest"}}))
    command, reason = pt.find_test_command(tmp_path, [tmp_path / "a.js"], {})
    assert command is None and "not allowed" in reason
    package.write_text(json.dumps({"scripts": {"test": "jest"}}))
    assert pt.find_test_command(tmp_path, [tmp_path / "a.js"], {})[0].argv == ["npm", "test"]
    (tmp_path / "test_app.py").write_text("")
    command, reason = pt.find_test_command(tmp_path, [tmp_path / "app.py"], {})
    assert command is None and "pytest is not installed" in reason


def test_the_closest_npm_package_is_used(tmp_path, monkeypatch):
    monkeypatch.setattr(pt.shutil, "which", lambda name: name)
    (tmp_path / "web" / "src").mkdir(parents=True)
    for folder in (tmp_path, tmp_path / "web"):
        (folder / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}))
    command, _ = pt.find_test_command(tmp_path, [tmp_path / "web" / "src" / "a.ts"], {})
    assert command.folder == "web" and command.label == "npm test in web"


# ---------------------------------------------------------------- running in the copy


def test_a_staged_edit_is_tested_without_touching_the_workspace(project):
    before = tree(project)
    passed = checker(project).check(staged(project, GOOD), [])
    assert (passed.status, passed.summary) == ("passed", "1 passed")
    failed = checker(project).check(staged(project, BROKEN), [])
    assert failed.status == "failed" and failed.failures == ["tests/test_calc.py::test_add"]
    assert "assert 6 == 5" in failed.output and pt.COPY_PREFIX not in failed.output
    assert tree(project) == before


def test_staged_test_files_count_as_a_suite(tmp_path):
    (tmp_path / "calc.py").write_text(ORIGINAL)
    result = checker(tmp_path).check(staged(tmp_path, TEST_ADD, "test_calc.py"), [])
    assert result.status == "passed"
    assert not (tmp_path / "test_calc.py").exists()


def test_tests_that_write_files_only_change_the_copy(project):
    (project / "data.txt").write_text("real")
    (project / "tests" / "test_calc.py").write_text(
        "from pathlib import Path\ndef test_write():\n    Path('data.txt').write_text('changed')\n"
        "    Path('new.txt').write_text('x')\n"
    )
    before = tree(project)
    assert checker(project).check(staged(project, GOOD), []).status == "passed"
    assert tree(project) == before


def test_provider_keys_and_env_files_do_not_reach_the_tests(project, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_secret")
    monkeypatch.setenv("ORCHESTRATOR_AUTO_APPROVE", "1")
    (project / ".env").write_text("A=1")
    (project / ".env.example").write_text("A=")
    (project / "tests" / "test_calc.py").write_text(
        "import os\nfrom pathlib import Path\ndef test_env():\n"
        "    assert not [k for k in os.environ if 'GROQ' in k or 'ORCHESTRATOR' in k]\n"
        "    assert not Path('.env').exists() and Path('.env.example').exists()\n"
    )
    assert checker(project).check(staged(project, GOOD), []).status == "passed"


def test_a_hanging_test_is_stopped_with_its_children(project):
    marker = project.parent / "alive.txt"
    (project / "tests" / "test_calc.py").write_text(
        "import subprocess, sys, time\ndef test_hang():\n"
        f"    subprocess.Popen([sys.executable, '-c', \"import time\\nwhile True:\\n open({str(marker)!r}, 'a')"
        ".write('x')\\n time.sleep(0.1)\"])\n    time.sleep(60)\n"
    )
    started = time.monotonic()
    result = checker(project, timeout=4).check(staged(project, GOOD), [])
    assert result.status == "timeout" and time.monotonic() - started < 15
    assert "not verified" in pt.describe(result)
    size = marker.stat().st_size if marker.exists() else 0
    time.sleep(0.6)
    assert (marker.stat().st_size if marker.exists() else 0) == size


def test_a_project_that_is_too_large_is_skipped(project, monkeypatch):
    monkeypatch.setattr(pt, "MAX_COPY_FILES", 1)
    monkeypatch.setattr(pt, "_has_python_tests", lambda *a: True)
    result = checker(project).check(staged(project, GOOD), [])
    assert result.status == "skipped" and "too large" in pt.describe(result)


@npm
def test_npm_uses_the_real_packages_through_links_and_leaves_them_alone(tmp_path):
    root = tmp_path / "web"
    package = root / "node_modules" / "adder"
    package.mkdir(parents=True)
    (package / "index.js").write_text("module.exports = (a, b) => a + b;")
    (root / "node_modules" / ".cache").mkdir()
    (root / "package.json").write_text(json.dumps({"scripts": {"test": "node check.js"}}))
    (root / "check.js").write_text(
        "const fs = require('fs'); fs.mkdirSync('node_modules/.cache', {recursive: true});"
        "fs.writeFileSync('node_modules/.cache/x', '1');"
        "if (require('./app')(2, 3) !== 5) { console.error('WRONG SUM'); process.exit(1); }"
    )
    (root / "app.js").write_text("module.exports = require('adder');")
    before = tree(root)
    assert checker(root).check(staged(root, "module.exports = (a, b) => require('adder')(a, b);", "app.js"), []
                                   ).status == "passed"
    failed = checker(root).check(staged(root, "module.exports = () => 0;", "app.js"), [])
    assert failed.status == "failed" and "WRONG SUM" in failed.output
    assert tree(root) == before


# ---------------------------------------------------------------- judging the result


def test_failures_from_before_the_edit_are_not_blamed_on_it(project):
    (project / "tests" / "test_api.py").write_text("import no_such_package_here\n")
    result = checker(project).check(staged(project, GOOD), [])
    assert result.status == "already_failing" and "No new failures" in pt.describe(result)
    # The broken file does not stop the other tests, so a real mistake is still found and named first.
    result = checker(project).check(staged(project, BROKEN), [])
    assert result.status == "failed" and result.failures[0] == "tests/test_calc.py::test_add"


def test_a_task_about_a_failing_test_is_not_done_while_it_fails(project):
    (project / "calc.py").write_text(BROKEN)
    edit = staged(project, BROKEN + "\n")
    assert checker(project, task="Tidy up calc").check(edit, []).status == "already_failing"
    assert checker(project, task="Fix the failing test").check(edit, []).status == "failed"


def test_an_old_failure_inside_the_edited_code_is_not_waved_through(project):
    crash = "def add(a, b):\n    return {}['count']\n"
    (project / "calc.py").write_text(crash)
    (project / "other.py").write_text("x = 1\n")
    result = checker(project).check(staged(project, crash + "\n"), [])
    assert result.status == "failed" and "also failed before this edit" in pt.describe(result)
    assert checker(project).check(staged(project, "x = 2\n", "other.py"), []).status == "already_failing"
    # A package that is not installed is not something the edit can fix.
    (project / "calc.py").write_text("import no_such_package_here\n" + GOOD)
    assert checker(project).check(staged(project, "import no_such_package_here\n\n" + GOOD), []
                                  ).status == "already_failing"


def test_an_old_failure_that_changes_is_an_unfinished_fix(project):
    (project / "calc.py").write_text(BROKEN)
    assert checker(project).check(staged(project, BROKEN.replace("*", "-")), []).status == "failed"


def test_edits_written_to_disk_are_compared_with_the_saved_originals(project):
    originals = pt.snapshot_texts(Path(os.path.realpath(project)))
    (project / "calc.py").write_text(BROKEN)
    assert checker(project, originals=originals).check({}, ["calc.py"]).status == "failed"


def test_only_code_edits_are_tested_and_the_same_edit_is_tested_once(project, monkeypatch):
    assert checker(project).check(staged(project, "# notes", "README.md"), []) is None
    runs = []
    real = pt.run_in_copy
    monkeypatch.setattr(pt, "run_in_copy", lambda *a, **k: runs.append(1) or real(*a, **k))
    tests = checker(project)
    first = tests.check(staged(project, GOOD), [])
    assert tests.check(staged(project, GOOD), []) is first and len(runs) == 1


def test_declining_is_asked_once_and_reported(project):
    asked = []
    tests = checker(project, approve=lambda label: asked.append(label) or False)
    for text in (GOOD, BROKEN):
        assert "Tests were not run" in pt.describe(tests.check(staged(project, text), []))
    assert len(asked) == 1


def test_output_sent_to_the_model_is_the_last_forty_lines():
    text = "\n".join(f"line {n}" for n in range(200))
    assert pt._tail(text).splitlines() == [f"line {n}" for n in range(160, 200)]


def test_settings_and_approval_policy(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_POST_EDIT_TESTS", raising=False)
    assert orchestrator.post_edit_test_settings({}) == (True, 45.0)
    assert orchestrator.post_edit_test_settings({"post_edit_tests": {"enabled": False, "timeout_seconds": 60}}) == (
        False, 60.0)
    monkeypatch.setenv("ORCHESTRATOR_POST_EDIT_TESTS", "0")
    assert orchestrator.post_edit_test_settings({})[0] is False
    assert orchestrator.approve_test_run("pytest", True) is True
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    for answer, expected in (("y", True), ("n", False), (orchestrator.APPROVAL_PENDING_SENTINEL, False)):
        monkeypatch.setattr("builtins.input", lambda *a, answer=answer: answer)
        assert orchestrator.approve_test_run("pytest", False) is expected


# ---------------------------------------------------------------- whole runs of orchestrator.py

# Stages the next text from its script on each prompt, and saves the prompts it was given.
AGENT = r'''
import json, sys
from pathlib import Path
target, script, log = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
def send(value): print(json.dumps(value), flush=True)
def say(text): send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s", "update": {
    "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg: continue
    if msg["method"] == "initialize": result = {"protocolVersion": 1, "agentCapabilities": {}}
    elif msg["method"] == "session/new":
        result = {"sessionId": "s", "models": {"currentModelId": "openrouter/free",
            "availableModels": [{"modelId": "openrouter/free"}]}, "currentProviderId": "openrouter"}
    elif msg["method"] == "session/prompt":
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps([log.stem, msg["params"]["prompt"][0]["text"]]) + "\n")
        texts = json.loads(script.read_text())
        script.write_text(json.dumps(texts[1:]))
        say("\n" + json.dumps({"type": "stage_file", "path": str(target), "content": texts[0]}) + "\n")
        say("ANSWER %d\n\nORCHESTRATOR_STATUS: COMPLETE" % len(texts))
        result = {"stopReason": "end_turn"}
    else: result = {}
    send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
'''


def run_orchestrator(project: Path, *scripts, permissions="safe_auto", answers="", agent_source=None, routes=(), extra=()):
    app = project.parent / "app"
    app.mkdir()
    for name in ("orchestrator", "target_resolver", "safety_guard", "provider_policy", "workspace_guard",
                 "orchestrator_runtime", "provider_streaming", "project_tests", "repo_context",
                 "response_grounding", "specialist_pipeline"):
        shutil.copy2(ROOT / f"{name}.py", app)
    (app / "agent.py").write_text(agent_source or AGENT, encoding="utf-8")
    agents = []
    for number, texts in enumerate(scripts, 1):
        (app / f"script{number}.json").write_text(json.dumps(texts))
        provider, model = routes[number - 1] if routes else ("openrouter", "openrouter/free")
        agents.append({
            "name": f"mock-{number}", "label": f"Mock {number}", "type": "acp", "enabled": True, "zero_cost_only": True,
            "provider": provider, "model": model, "command": sys.executable, "timeout_seconds": 20,
            "args": [str(app / "agent.py"), str(project / "calc.py"), str(app / f"script{number}.json"),
                     str(app / f"prompts{number}.jsonl")],
        })
    (app / "config.json").write_text(json.dumps({
        "project_path": str(project), "agents": [*agents, *extra],
        "ollama": {"model": "unused", "api_url": "http://127.0.0.1:1/api/chat", "timeout_seconds": 1},
        "safety": {"paid_fallback": False, "auto_approve_tools": False, "persist_tool_approvals": False,
                   "continue_after_user_denial": False, "project_mutation_requires_confirmation": True},
    }))
    auto = permissions == "safe_auto"
    env = {**os.environ, "ORCHESTRATOR_STAGED_REVIEW": "1", "ORCHESTRATOR_AUTO_APPROVE": "1" if auto else "0"}
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    done = subprocess.run(
        [sys.executable, str(app / "orchestrator.py"), "--ui-mode", "--project", str(project), "--task",
         "Update add in calc.py", "--permissions", permissions, "--confirm", *(["--auto-approve"] if auto else [])],
        cwd=app, env=env, input=answers, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
    )
    events, text = [], []
    for line in done.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if isinstance(event, dict):
            events.append(event)
            if event.get("type") == "answer_reset":
                text.clear()
        else:
            text.append(line)
    assert (app / "state" / "latest.json").is_file(), done.stdout + done.stderr
    state = json.loads((app / "state" / "latest.json").read_text(encoding="utf-8"))
    prompts = [json.loads(line) for n in range(1, len(scripts) + 1) if (app / f"prompts{n}.jsonl").exists()
               for line in (app / f"prompts{n}.jsonl").read_text(encoding="utf-8").splitlines()]
    steps = [e for e in events if e.get("type") == "agent_step" and e.get("kind") == "verify" and e["status"] != "running"]
    return done, state, events, "\n".join(text), prompts, steps


def test_run_reports_passing_tests(project):
    before = tree(project)
    done, state, _, text, prompts, steps = run_orchestrator(project, [GOOD])
    assert done.returncode == 0 and state["status"] == "completed", done.stdout + done.stderr
    assert "ANSWER 1" in text and "Tests passed: 1 passed" in text and len(prompts) == 1
    assert [(s["label"], s["status"]) for s in steps] == [("Tests passed", "done")]
    assert tree(project) == before


# Like AGENT, but an empty script entry means that it only talks. It always leaves a bytecode file behind.
TALKING_AGENT = AGENT.replace(
    'say("\\n" + json.dumps(', """cache = target.parent / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "calc.cpython-311.pyc").write_bytes(os.urandom(16))
        if texts[0]: say("\\\\n" + json.dumps(""".replace("\\\\", "\\"), 1,
).replace("import ", "import os, ", 1).replace(
    '"ANSWER %d', '"### Summary of Changes\\nI updated `calc.py` as requested. ANSWER %d', 1)


def changed_paths(events):
    return [f["path"] for e in events if e.get("type") == "files_changed" for f in e["files"]]


def test_answer_without_edits_fails_over(project):
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    done, state, events, text, prompts, _ = run_orchestrator(project, [""], [GOOD], agent_source=TALKING_AGENT)
    first, second = state["attempts"]
    assert (first["outcome"], first["error_category"]) == ("failed", "no_edits_produced"), done.stdout + done.stderr
    assert "NO_EDITS_PRODUCED" in first["error"] and not first["staged_files"] and not first["file_editing_verified"]
    assert "circuit_breaker" not in first  # the route works, so it gets no cooldown
    assert second["outcome"] == "complete" and state["status"] == "completed" and done.returncode == 0
    assert any(e.get("type") == "failover_event" for e in events)
    assert (project / "__pycache__").is_dir() and not any("pycache" in p for p in changed_paths(events))
    assert not any("pycache" in p for p in state["run_modified_files"])


def test_answer_without_edits_from_the_last_agent_is_a_failure(project):
    done, state, events, text, _, _ = run_orchestrator(project, [""], agent_source=TALKING_AGENT)
    assert done.returncode == 2 and state["status"] == "all_agents_failed", done.stdout + done.stderr
    assert "NO_EDITS_PRODUCED" in text and not changed_paths(events)


def test_run_repairs_once_with_the_same_agent(project):
    done, state, events, text, prompts, steps = run_orchestrator(project, [BROKEN, GOOD], [GOOD])
    assert done.returncode == 0 and state["status"] == "completed", done.stdout + done.stderr
    assert [agent for agent, _ in prompts] == ["prompts1", "prompts1"]
    assert "[TESTS MUST PASS]" not in prompts[0][1]
    assert "[TESTS MUST PASS]" in prompts[1][1] and "assert 6 == 5" in prompts[1][1]
    assert BROKEN.strip() in prompts[1][1]  # the staged edit, which is not on disk
    assert [s["label"] for s in steps] == ["Tests failed", "Tests passed"] and "assert 6 == 5" in steps[0]["output"]
    assert "ANSWER 1" in text and "ANSWER 2" not in text and "Tests failed" not in text


def test_run_hands_off_once_and_then_stops(project):
    before = tree(project)
    worse = BROKEN.replace("*", "-")
    done, state, events, text, prompts, steps = run_orchestrator(
        project, [BROKEN, worse], [BROKEN.replace("*", "//")], [GOOD])
    assert [agent for agent, _ in prompts] == ["prompts1", "prompts1", "prompts2"], done.stdout + done.stderr
    assert "[TESTS MUST PASS]" in prompts[2][1] and "assert -1 == 5" in prompts[2][1]
    assert done.returncode == 2 and state["status"] == "needs_user"
    assert [s["label"] for s in steps] == ["Tests failed"] * 3
    assert "Not finished" in text and "tests/test_calc.py::test_add" in text and "Tests passed" not in text
    assert any(e.get("type") == "failover_event" and "Tests still fail" in e["reason"] for e in events)
    assert tree(project) == before


def test_next_agent_can_finish_the_fix(project):
    done, state, _, text, prompts, _ = run_orchestrator(project, [BROKEN, BROKEN + "\n"], [GOOD])
    assert done.returncode == 0 and state["status"] == "completed", done.stdout + done.stderr
    assert len(prompts) == 3 and "Tests passed: 1 passed" in text


def test_single_agent_shows_the_failure(project):
    done, state, _, text, prompts, _ = run_orchestrator(project, [BROKEN, BROKEN + "\n"])
    assert done.returncode == 2 and state["status"] == "needs_user" and len(prompts) == 2
    assert text.count("Not finished") == 1


@pytest.mark.parametrize("answer, expected", [("y\n", "Tests passed: 1 passed"), ("n\n", "Tests were not run"),
                                              ("", "Tests were not run")])
def test_ask_before_edits_prompts_for_the_test_run(project, answer, expected):
    done, state, events, text, _, _ = run_orchestrator(project, [GOOD], permissions="manual", answers=answer)
    assert [e["command"] for e in events if e.get("type") == "ui_prompt"] == [
        "Run the project's tests in a temporary copy: pytest"], done.stdout + done.stderr
    assert expected in text and state["status"] == "completed"


def test_run_without_a_suite_says_so(project):
    shutil.rmtree(project / "tests")
    done, state, _, text, _, steps = run_orchestrator(project, [GOOD])
    assert state["status"] == "completed", done.stdout + done.stderr
    assert "No test suite was found" in text and "passed" not in text.lower()
    assert steps[-1]["label"] == "No test suite found" and steps[-1]["status"] == "warning"
