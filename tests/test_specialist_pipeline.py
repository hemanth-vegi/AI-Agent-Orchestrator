"""The multi-file pipeline with scripted models: routing, plan checks, staging, repair, cost policy. No network."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import acp_provider_bridge as bridge
import orchestrator
import project_tests
import provider_policy
import provider_streaming
import specialist_pipeline as sp

ROOT = Path(__file__).resolve().parents[1]
MODELS = {
    "cline-gemini-flash": ("gemini", "gemini-3.5-flash-lite"),
    "cline-free-router": ("openrouter", "openrouter/free"),
    "cline-groq-llama3": ("groq", "openai/gpt-oss-120b"),
    "cline-nvidia-evaluation": ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    "cline-cohere-direct": ("cohere", "north-mini-code-1-0"),
    "cline-cloudflare-glm47-flash": ("cloudflare", "@cf/zai-org/glm-4.7-flash"),
    "copilot": ("github", "copilot"),
    "cline-ollama-vega": ("ollama", "vega:latest"),
}
AGENTS = [{"name": n, "label": n} for n in MODELS]
TASK = "Create a.py and b.py, and update c.txt"


def fenced(text: str) -> str:
    return f"```\n{text}\n```"


def plan(*files: str) -> str:
    return json.dumps([{"file": f, "action": "create", "goal": f"write {f}", "verify_hint": ""} for f in files])


def patch(old: str, new: str) -> str:
    return f"<<<<<<< SEARCH\n{old}\n=======\n{new}\n>>>>>>> REPLACE"


class Models:
    """Scripted answers per provider. An answer is text, a ProviderCallResult, an exception or a function."""

    def __init__(self, monkeypatch, **answers):
        self.answers = {k: list(v) if isinstance(v, (list, tuple)) else v for k, v in answers.items()}
        self.calls: list[tuple[str, str]] = []
        self.prompts: list[list[dict]] = []
        monkeypatch.setattr(bridge, "call_provider_messages", self)
        monkeypatch.setattr(bridge, "load_env", lambda *a, **k: {})

    def __call__(self, provider, model, messages, env, timeout=30):
        self.calls.append((provider, model))
        self.prompts.append(messages)
        script = self.answers.get(provider, bridge.ProviderCallResult(
            text="", usage={}, provider=provider, model=model, error_category="transient_server_error",
            error_summary="down", status_code=503))
        answer = script.pop(0) if isinstance(script, list) else script
        if callable(answer):
            answer = answer(messages)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return bridge.ProviderCallResult(text=answer, usage={"prompt_tokens": 10, "completion_tokens": 5},
                                             provider=provider, model=model)
        return answer

    @property
    def providers(self) -> list[str]:
        return [p for p, _ in self.calls]


class Run:
    def __init__(self, project, task=TASK, blocked=(), tests=(), copilot=None, roles=None, **settings):
        self.staged: list[tuple[str, str]] = []
        self.tested: list[dict] = []
        self.copilot_calls: list[tuple[str, dict]] = []
        self.state: dict = {"attempts": []}
        results = list(tests)

        def run_tests(staged):
            self.tested.append(dict(staged))
            return results.pop(0) if results else None

        def use_copilot(agent, prompt, staged, seconds):
            self.copilot_calls.append((prompt, dict(staged)))
            return copilot(prompt, staged)

        cfg = {"specialist_pipeline": {"roles": roles or {}, **settings}}
        self.pipeline = sp.Pipeline(project, task, sp.settings_from(cfg), AGENTS, self.state, sp.Hooks(
            identity=lambda a: MODELS[a["name"]],
            blocked=lambda a: "not confirmed as free" if a["name"] in blocked else "",
            copilot=use_copilot, start_attempt=lambda a: None, finish_attempt=self.state["attempts"].append,
            save=lambda: None, stage=lambda p, c: self.staged.append((Path(p).name, c)), run_tests=run_tests,
            redact=str, now=orchestrator.now_iso,
        ))
        self.outcome = self.pipeline.run()

    @property
    def names(self):
        return [name for name, _ in self.staged]

    def attempts(self, phase):
        return [(a["provider"], a["outcome"]) for a in self.state["attempts"] if a["phase"] == phase]


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (root / "c.txt").write_bytes(b"one\ntwo\n")
    return root.resolve()


def disk(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.rglob("*") if p.is_file()}


# ---------------------------------------------------------------- when it starts


@pytest.mark.parametrize("task, expected", [
    ("Create pyproject.toml and requirements-dev.txt, and update Dockerfile with OCI labels", True),
    ("Update src/a.py and src/b.py to use the new name", True),
    ("Scaffold a small Flask project with tests", True),
    ("Refactor logging across the whole project", True),
    ("Fix the bug in calc.py", False),
    ("Update calc.py so that `python -m pytest tests/test_calc.py` passes", False),
    ("Update calc.py, but do not change utils.py or main.py", False),
    ("Update src/app.py. In app.py rename the function run", False),
    ("Create a page for my Node.js and Next.js notes in notes.md", False),
    ("What do a.py and b.py do?", False),
    ("Compare a.py and b.py", False),
    ("Fix the login bug", False),
])
def test_only_multi_file_edits_start_the_pipeline(tmp_path, task, expected):
    assert sp.is_multi_file_edit(task, tmp_path) is expected


def test_opt_outs(tmp_path, monkeypatch):
    on = sp.settings_from({"specialist_pipeline": {}})
    assert sp.should_start(TASK, tmp_path, on, {})
    assert not sp.should_start(TASK, tmp_path, on, {"specialistPipeline": False})
    assert not sp.should_start(TASK + " without the specialist pipeline", tmp_path, on, {})
    assert not sp.should_start(TASK, tmp_path, sp.settings_from({"specialist_pipeline": {"enabled": False}}), {})
    assert not sp.should_start(TASK, tmp_path, sp.settings_from({}), {})
    monkeypatch.setenv("ORCHESTRATOR_SPECIALIST_PIPELINE", "0")
    assert not sp.should_start(TASK, tmp_path, sp.settings_from({"specialist_pipeline": {}}), {})


def test_shipped_config_routes():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
    settings = sp.settings_from(cfg)
    assert settings["enabled"] and settings["max_files"] == 8 and settings["max_brief_tokens"] == 3000
    assert settings["roles"] == sp.DEFAULT_ROLES
    names = {a["name"] for a in cfg["agents"]}
    assert all(set(route) <= names for route in settings["roles"].values())


# ---------------------------------------------------------------- scout


def test_named_files_are_read_without_a_model_and_groq_stays_under_its_limit(project, monkeypatch):
    for name in ("a.py", "b.py"):
        (project / name).write_text("\n".join(f"def function_{i}(value):\n    return value * {i}\n" for i in range(4000)))
    for i in range(500):
        (project / f"module_with_a_long_name_{i}.py").write_text("x = 1\n")
    models = Models(monkeypatch, groq="[]")
    run = Run(project)
    assert models.providers == ["groq"]
    assert run.state["specialist_pipeline"]["scout"]["source"] == "local"
    prompt = models.prompts[0]
    chars = sum(len(m["content"]) for m in prompt)
    # Even at three characters per token, with room for the answer.
    assert chars / 3 + bridge.REPLY_RESERVE_TOKENS < provider_policy.TOKENS_PER_MINUTE["groq"]
    assert run.state["specialist_pipeline"]["scout"]["brief_tokens"] <= 3000
    assert "--- c.txt" in prompt[1]["content"] and "def function_0" in prompt[1]["content"]


def test_scout_model_order_and_local_fallback(project, monkeypatch):
    (project / "login.py").write_text("x = 1\n")
    task = "Refactor the login code across the whole project"
    models = Models(monkeypatch, gemini='["nope.py"]', openrouter='["login.py"]', groq="[]")
    run = Run(project, task)
    assert models.providers == ["gemini", "openrouter", "groq"]
    assert run.state["specialist_pipeline"]["scout"]["files"] == ["login.py"]
    assert run.attempts("scout") == [("gemini", "failed"), ("openrouter", "complete")]
    models = Models(monkeypatch, groq="[]")
    run = Run(project, task)
    assert run.state["specialist_pipeline"]["scout"]["source"] == "local"
    assert run.state["specialist_pipeline"]["scout"]["files"] == ["login.py"]


def test_env_files_never_reach_a_model(project, monkeypatch):
    (project / ".env").write_text("API_KEY=very-secret-value\n")
    models = Models(monkeypatch, groq="[]")
    Run(project, "Update .env and c.txt and create a.py")
    assert "very-secret-value" not in json.dumps(models.prompts)


# ---------------------------------------------------------------- architect


@pytest.mark.parametrize("bad", [
    "../outside.py", "/etc/passwd", "C:\\Windows\\x.py", "a/../../x.py", "~/x.py", ".env", ".git/config",
    "node_modules/x.js", "",
])
def test_plan_paths_outside_the_workspace_are_rejected(project, bad):
    with pytest.raises(ValueError):
        sp.parse_plan(plan("a.py", bad), project)


@pytest.mark.parametrize("text", [
    "no json here", '{"file": "a.py"}', '["a.py"]', '[{"file": "a.py", "action": "delete", "goal": "x"}]',
    '[{"file": "a.py", "action": "create"}]', '[{"file": "a.py", "action": "create", "goal": 3}]',
])
def test_plan_schema_is_strict(project, text):
    with pytest.raises(ValueError):
        sp.parse_plan(text, project)


def test_plan_is_normalized(project):
    text = "Here it is:\n```json\n" + json.dumps({"plan": [
        {"file": "./c.txt", "action": "create", "goal": "first"},
        {"file": "sub\\new.py", "action": "edit", "goal": "x"},
        {"file": "C.txt", "action": "edit", "goal": "second"},
    ]}) + "\n```"
    items = sp.parse_plan(text, project)
    assert [(i.file, i.action, i.goal) for i in items] == [("c.txt", "edit", "first\nsecond"), ("sub/new.py", "create", "x")]


def test_bad_plan_gets_one_repair_then_the_next_architect(project, monkeypatch):
    models = Models(monkeypatch, groq=["not json", plan("../x.py", "a.py")], nvidia=plan("a.py", "b.py"),
                    cohere=fenced("x = 1"))
    run = Run(project)
    assert models.providers == ["groq", "groq", "nvidia", "cohere", "cohere"]
    assert "rejected" in models.prompts[1][1]["content"]
    assert run.attempts("architect") == [("groq", "failed"), ("groq", "failed"), ("nvidia", "complete")]
    assert run.outcome.status == "complete" and run.names == ["a.py", "b.py"]


def test_no_valid_plan_goes_back_to_the_standard_agents(project, monkeypatch):
    models = Models(monkeypatch, groq="sorry", nvidia="sorry", gemini="sorry")
    run = Run(project, blocked={"copilot"})
    assert run.outcome.status == "no_plan" and not run.staged
    assert models.providers == ["groq"] * 2 + ["nvidia"] * 2 + ["gemini"] * 2


def test_plan_is_capped(project, monkeypatch):
    names = [f"f{i}.txt" for i in range(10)]
    Models(monkeypatch, groq=plan(*names), cohere=fenced("x"))
    run = Run(project)
    assert run.names == names[:8] and run.outcome.status == "incomplete"
    assert "f8.txt" in run.outcome.text and "f9.txt" in run.outcome.text


# ---------------------------------------------------------------- editor


def test_one_file_per_call_with_only_its_own_content(project, monkeypatch):
    before = disk(project)
    models = Models(monkeypatch, groq=plan("a.py", "b.py", "c.txt"), cohere=[
        fenced("def alpha():\n    return 1"), fenced("from a import alpha"), patch("two", "three")])
    run = Run(project)
    assert run.outcome.status == "complete"
    assert run.staged == [("a.py", "def alpha():\n    return 1\n"), ("b.py", "from a import alpha\n"), ("c.txt", "one\nthree\n")]
    second, third = models.prompts[2][1]["content"], models.prompts[3][1]["content"]
    assert "a.py (defines alpha)" in second and "return 1" not in second
    assert "one\ntwo" in third and "import alpha" not in third
    assert disk(project) == before


def test_later_failure_keeps_earlier_files(project, monkeypatch):
    def editor(messages):
        return "I cannot do that" if "FILE: b.py" in messages[1]["content"] else fenced("x = 1")

    Models(monkeypatch, groq=plan("a.py", "b.py", "d.py"), cohere=editor, cloudflare=editor, gemini=editor)
    run = Run(project, blocked={"copilot"})
    assert run.names == ["a.py", "d.py"] and set(run.pipeline.staged()) == {str(project / "a.py"), str(project / "d.py")}
    assert run.outcome.status == "incomplete"
    assert "Staged 2 of 3" in run.outcome.text and "- `b.py`" in run.outcome.text.split("Not done:")[1]


def test_editor_order_and_no_second_call_to_a_provider_that_is_down(project, monkeypatch):
    models = Models(monkeypatch, groq=plan("a.py", "b.py"), gemini=fenced("x = 1"))
    run = Run(project)
    assert models.providers == ["groq", "cohere", "cloudflare", "gemini", "gemini"]
    assert run.outcome.status == "complete" and not run.copilot_calls


def test_copilot_edit_counts_only_for_the_planned_file(project, monkeypatch):
    Models(monkeypatch, groq=plan("a.py", "b.py"))

    def copilot(prompt, staged):
        name = "a.py" if "FILE: a.py" in prompt else "b.py"
        return sp.Reply(text="done", edits={str(project / name): "y = 2\n", str(project / "other.py"): "z = 3\n"})

    run = Run(project, copilot=copilot)
    assert run.names == ["a.py", "b.py"] and run.outcome.status == "complete"
    assert str(project / "a.py") in run.copilot_calls[1][1]


def test_a_refused_action_stops_the_run(project, monkeypatch):
    Models(monkeypatch, groq=plan("a.py", "b.py", "d.py"))
    run = Run(project, copilot=lambda *_: sp.Reply(error_category="user_denied", error="no"))
    assert len(run.copilot_calls) == 1 and run.pipeline.stopped and not run.staged


@pytest.mark.parametrize("answer, base", [
    ("no code", None), (fenced("a") + "\n" + fenced("b"), None), ("```\ncut off", None),
    (patch("missing line", "x"), "one\ntwo\n"), (fenced("one"), "\n".join(f"line {i}" for i in range(90))),
    (fenced("one\ntwo"), "one\ntwo\n"), (patch("a", "b"), None),
])
def test_unusable_answers(answer, base):
    with pytest.raises(ValueError):
        sp.apply_answer(answer, sp.PlanItem("a.txt", "edit", "change it"), base)


def test_line_endings_and_markdown_fences_are_kept():
    item = sp.PlanItem("a.txt", "edit", "change it")
    assert sp.apply_answer(patch("two", "three"), item, "one\r\ntwo\r\n") == "one\r\nthree\r\n"
    readme = "# Title\n\n```bash\nrun\n```\n\nEnd"
    assert sp.apply_answer(f"```markdown\n{readme}\n```", sp.PlanItem("README.md", "create", "x"), None) == readme + "\n"


# ---------------------------------------------------------------- verifier


@pytest.mark.parametrize("name, good, bad", [
    ("a.py", "x = 1\n", "def broken(:\n"), ("a.json", "{}", "{"), ("a.toml", "a = 1\n", "a = \n"),
    ("a.yaml", "a: 1\n", "a: [1\n"),
])
def test_syntax_checks(name, good, bad):
    if name.endswith(".toml"):
        pytest.importorskip("tomllib")
    if name.endswith(".yaml"):
        pytest.importorskip("yaml")
    assert not sp.syntax_problem(name, good) and sp.syntax_problem(name, bad)


def test_syntax_error_is_repaired_once_and_never_shown(project, monkeypatch):
    models = Models(monkeypatch, groq=plan("a.py", "b.py"),
                    cohere=[fenced("def broken(:"), fenced("b = 1"), fenced("def fixed():\n    pass")])
    run = Run(project)
    assert run.staged == [("b.py", "b = 1\n"), ("a.py", "def fixed():\n    pass\n")]
    assert run.state["specialist_pipeline"]["verifier"]["syntax_errors"] == ["a.py"]
    assert "PROBLEM TO FIX NOW" in models.prompts[-1][1]["content"] and run.outcome.status == "complete"

    models = Models(monkeypatch, groq=plan("a.py", "b.py"),
                    cohere=[fenced("def broken(:"), fenced("b = 1"), fenced("def broken(:\n    pass")])
    run = Run(project)
    assert models.providers.count("cohere") == 3 and run.names == ["b.py"] and run.outcome.status == "incomplete"


def test_missed_file_is_repaired_by_copilot_after_the_primary_editor_failed(project, monkeypatch):
    answers = iter([sp.Reply(text="no change", edits={}), sp.Reply(text="ok", edits={str(project / "a.py"): "a = 1\n"})])

    def editor(messages):
        return "no" if "FILE: a.py" in messages[1]["content"] else fenced("b = 1")

    models = Models(monkeypatch, groq=plan("a.py", "b.py"), cohere=editor, cloudflare=editor, gemini=editor)
    run = Run(project, copilot=lambda *_: next(answers))
    assert run.state["specialist_pipeline"]["verifier"]["missing"] == ["a.py"]
    assert run.attempts("repair") == [("github", "complete")]
    assert run.names == ["b.py", "a.py"] and run.outcome.status == "complete"
    assert models.providers == ["groq", "cohere", "cloudflare", "gemini", "cohere"]


def result(status, summary="1 failed", output=""):
    return project_tests.TestResult(status, "pytest", summary, output)


def test_failing_tests_get_one_targeted_repair(project, monkeypatch):
    models = Models(monkeypatch, groq=plan("a.py", "b.py"), nvidia='{"file": "b.py", "fix": "return 2"}',
                    cohere=[fenced("a = 1"), fenced("b = 1"), patch("b = 1", "b = 2")])
    models.answers["groq"] = [models.answers["groq"], "no patch"]
    run = Run(project, blocked={"copilot"}, tests=[result("failed", output="assert 1 == 2"), result("passed", "3 passed")])
    # The other models are down, so the author itself is asked, last.
    assert models.providers == ["groq", "cohere", "cohere", "nvidia", "gemini", "groq", "cloudflare", "cohere"]
    assert run.staged[-1] == ("b.py", "b = 2\n") and len(run.tested) == 2
    assert "return 2" in models.prompts[-1][1]["content"]
    assert run.outcome.status == "complete" and "Tests passed: 3 passed" in run.outcome.text


def test_still_failing_tests_end_the_run_with_the_edits_kept(project, monkeypatch):
    Models(monkeypatch, groq=plan("a.py", "b.py"), nvidia='{"file": "b.py", "fix": "x"}',
           cohere=[fenced("a = 1"), fenced("b = 1"), patch("b = 1", "b = (")])
    run = Run(project, tests=[result("failed"), result("failed")])
    assert run.outcome.status == "incomplete" and run.pipeline.staged()[str(project / "b.py")] == "b = 1\n"
    assert run.names == ["a.py", "b.py"]


def test_one_file_plan_runs_through_editor_and_verifier(project, monkeypatch):
    (project / "calc.py").write_bytes(b"def add(a, b):\n    return a + b\n")
    (project / "test_calc.py").write_bytes(b"from calc import add\n\nassert add(1, 2) == 4\n")
    models = Models(monkeypatch, groq=plan("test_calc.py"), cohere="no code here",
                    cloudflare=patch("assert add(1, 2) == 4", "assert add(1, 2) == 3"))
    run = Run(project, "Fix test_calc.py so it matches calc.py. Do not modify c.txt.", tests=[result("passed", "1 passed")])
    assert models.providers == ["groq", "cohere", "cloudflare"]
    assert run.staged == [("test_calc.py", "from calc import add\n\nassert add(1, 2) == 3\n")]
    # The editor sees the code that the file has to match, marked as not to be edited.
    prompt = models.prompts[1][1]["content"]
    assert "Do not edit them" in prompt and "return a + b" in prompt
    assert run.outcome.status == "complete" and "Staged 1 of 1 file for" in run.outcome.text
    assert "`c.txt`" not in run.outcome.text  # the request itself protects it, so it needs no mention


PYTEST_OUTPUT = """\
=================================== FAILURES ===================================
_____________________ TestArchiver.test_creates_correct_zip _____________________

    def test_creates_correct_zip(self):
>       with zipfile.ZipFile(zip_path, 'r') as zf:

test_archiver.py:81:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _
C:\\Python311\\Lib\\zipfile.py:1295: in __init__
    self.fp = io.open(file, filemode)
E   FileNotFoundError: [Errno 2] No such file or directory: 'logs.zip'

/usr/lib/python3.11/zipfile.py:1295: FileNotFoundError
_____________________________ test_code_raises _____________________________
test_archiver.py:90: in test_code_raises
    archive_old_logs(".")
pkg/archiver.py:12: in archive_old_logs
    raise KeyError(1)
E   KeyError: 1
_____________________________ test_plain _____________________________
>       assert 1 == 2
E       assert 1 == 2

test_archiver.py:95: AssertionError
=========================== short test summary info ============================
FAILED test_archiver.py::TestArchiver::test_creates_correct_zip - FileNotFoundError
"""
UNITTEST_OUTPUT = """\
======================================================================
ERROR: test_zip (test_archiver.TestArchiver.test_zip)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "test_archiver.py", line 81, in test_zip
    with zipfile.ZipFile(zip_path) as zf:
  File "C:\\Python311\\Lib\\zipfile.py", line 1295, in __init__
    self.fp = io.open(file, filemode)
FileNotFoundError: [Errno 2] No such file or directory: 'logs.zip'
"""
# What pytest prints when the test copy and Python are on the same drive.
SHORT_OUTPUT = """\
_____________________ TestArchiver.test_zip _____________________
test_archiver.py:84: in test_zip
    with zipfile.ZipFile(Path(result["archive_path"])) as zf:
..\\..\\Python311\\Lib\\pathlib.py:493: in _parse_args
    a = os.fspath(a)
E   TypeError: expected str, bytes or os.PathLike object, not NoneType
_____________________ TestArchiver.test_newest _____________________
test_archiver.py:46: in test_newest
    self.assertEqual(remaining, ['run-2.json'])
E   AssertionError: Lists differ: ['run-0.json'] != ['run-2.json']
=========================== short test summary info ===========================
FAILED test_archiver.py::TestArchiver::test_zip - TypeError: ...
2 failed, 2 passed in 0.73s
"""
ARCHIVER = """\
def archive_old_logs(dir_path, keep=50, *, dry_run=True) -> dict:
    def helper():
        return "not this"
    if keep < 0:
        return None
    result = {"kept": keep}
    result["archive_path"] = "x.zip"
    return result

def unused(): return 1
def _private(): return 2
"""


def test_failure_origins():
    assert sp.failure_origins(PYTEST_OUTPUT) == [
        ("test_archiver.py", "FileNotFoundError"), ("pkg/archiver.py", "KeyError"), ("test_archiver.py", "AssertionError")]
    assert sp.failure_origins(UNITTEST_OUTPUT) == [("test_archiver.py", "FileNotFoundError")]
    assert sp.failure_origins(SHORT_OUTPUT) == [("test_archiver.py", "TypeError"), ("test_archiver.py", "AssertionError")]
    assert sp.failure_origins("no traceback") == []


def test_failure_report_keeps_only_what_explains_each_failure():
    report = sp.failure_report(SHORT_OUTPUT)
    assert report.split("\n\n") == [
        "[TestArchiver.test_zip]\ntest_archiver.py:84: in test_zip\n"
        '    with zipfile.ZipFile(Path(result["archive_path"])) as zf:\n'
        "E   TypeError: expected str, bytes or os.PathLike object, not NoneType",
        "[TestArchiver.test_newest]\ntest_archiver.py:46: in test_newest\n"
        "    self.assertEqual(remaining, ['run-2.json'])\n"
        "E   AssertionError: Lists differ: ['run-0.json'] != ['run-2.json']",
    ]
    assert "zipfile.py" not in sp.failure_report(PYTEST_OUTPUT) + sp.failure_report(UNITTEST_OUTPUT)
    assert "with zipfile.ZipFile(zip_path) as zf:" in sp.failure_report(UNITTEST_OUTPUT)
    assert sp.failure_report("x" * 9000 + " the end").endswith("the end")
    many = "".join(f"____ test_{n} ____\ntest_a.py:{n}: in test_{n}\n    check()\nE   AssertionError: {'y' * 900}\n" for n in range(9))
    assert len(sp.failure_report(many)) <= 2400 and "[test_0]" in sp.failure_report(many)


def test_contract_shows_signature_and_returned_values():
    assert sp.contract("archiver.py", ARCHIVER, "import archive_old_logs") == (
        "--- archiver.py ---\narchive_old_logs(dir_path, keep=50, *, dry_run=True) -> dict\n  return None\n"
        "  result = {'kept': keep}\n  result['archive_path'] = 'x.zip'\n  return result")
    assert "unused()" in sp.contract("archiver.py", ARCHIVER) and "_private" not in sp.contract("archiver.py", ARCHIVER)
    assert sp.contract("a.js", "function f() {}") == "" == sp.contract("a.py", "def broken(:")


def test_failed_test_file_goes_to_another_model_with_the_failures_and_the_contract(project, monkeypatch):
    def write(messages):
        return fenced("from archiver import archive_old_logs\nzip = 'old'") if "FILE: test_archiver.py" in (
            messages[1]["content"]) else fenced(ARCHIVER)

    models = Models(monkeypatch, groq=plan("archiver.py", "test_archiver.py"), cloudflare=write,
                    nvidia='{"file": "test_archiver.py", "fix": "use archive_path"}', gemini=patch("'old'", "'new'"))
    run = Run(project, "Create archiver.py and test_archiver.py",
              tests=[result("failed", "2 failed", SHORT_OUTPUT), result("passed", "4 passed")])
    # Cohere is down. Cloudflare wrote the file, so Gemini repairs it.
    assert models.providers == ["groq", "cohere", "cloudflare", "cloudflare", "nvidia", "gemini"]
    assert run.attempts("repair") == [("gemini", "complete")] and run.outcome.status == "complete"
    prompt = models.prompts[-1][1]["content"]
    assert sp.failure_report(SHORT_OUTPUT) in prompt and "use archive_path" in prompt
    assert "archive_old_logs(dir_path, keep=50, *, dry_run=True) -> dict" in prompt
    assert "result['archive_path'] = 'x.zip'" in prompt and "short test summary" not in prompt
    assert "`test_archiver.py`: created by Cloudflare, then repaired once by Gemini" in run.outcome.text


@pytest.mark.parametrize("author, blocked, first", [
    ("cline-cloudflare-glm47-flash", set(), "gemini"), ("cline-gemini-flash", set(), "cohere"),
    ("cline-cloudflare-glm47-flash", {"cline-gemini-flash", "cline-cohere-direct"}, "groq"),
])
def test_repair_routes_put_the_author_last_and_obey_the_cost_policy(project, monkeypatch, author, blocked, first):
    models = Models(monkeypatch, gemini=fenced("x = 2"), cohere=fenced("x = 2"), groq=fenced("x = 2"))
    monkeypatch.setattr(sp.Pipeline, "run", lambda self: None)
    pipeline = Run(project, blocked=blocked, roles={"repair": [*sp.DEFAULT_ROLES["repair"], "cline-ollama-vega"]}).pipeline
    item = sp.PlanItem("a.py", "create", "x", author=author, draft="x = (")
    routes = [a["name"] for a in pipeline._repair_routes(item)]
    assert routes[-1] == author and "cline-ollama-vega" not in routes
    assert pipeline._repair(item, "broken") and models.providers == [first]
    assert not pipeline._repair(item, "again")  # one repair for each file


def test_failing_tests_leave_a_normal_review_pause(project, monkeypatch, capsys, no_cascade):
    """The chat tells this state from a crashed run by these fields."""
    Models(monkeypatch, groq=plan("a.py", "b.py"), cohere=[fenced("a = 1"), fenced("b = 1")])
    monkeypatch.setattr(sp.Pipeline, "_run_tests", lambda self: setattr(self, "test_result", result("failed")))
    code, state, _, out = orchestrate(monkeypatch, capsys, project, "Create a.py and b.py")
    assert code == 2 and state["status"] == "needs_user" and state["finished_at"], out
    assert not state.get("pending_approval") and not state.get("active_agent")
    assert [Path(f).name for a in state["attempts"] for f in a.get("staged_files") or []] == ["a.py", "b.py"]


def archiver_editor(messages):
    text = messages[1]["content"]
    if "PROBLEM TO FIX NOW" in text:
        return patch("open('logs.zip')", "open('new.zip')") if "FILE: test_archiver.py" in text else patch("x = 1", "x = 2")
    return fenced("open('logs.zip')") if "FILE: test_archiver.py" in text else fenced("x = 1")


@pytest.mark.parametrize("diagnosis", [
    '{"file": "test_archiver.py", "fix": "open the returned path"}', '{"file": "", "fix": ""}', None])
def test_an_error_in_the_test_itself_repairs_the_test(project, monkeypatch, diagnosis):
    answers = {"nvidia": diagnosis} if diagnosis else {}
    models = Models(monkeypatch, groq=[plan("archiver.py", "test_archiver.py"), "no json"], cohere=archiver_editor, **answers)
    failed = result("failed", output=UNITTEST_OUTPUT)
    run = Run(project, "Create archiver.py and test_archiver.py; name the zip logs-DATE.zip",
              tests=[failed, result("passed", "1 passed")])
    assert run.outcome.status == "complete" and run.staged[-1] == ("test_archiver.py", "open('new.zip')\n")
    assert run.names == ["archiver.py", "test_archiver.py", "test_archiver.py"]
    asked = models.prompts[models.providers.index("nvidia")][1]["content"]
    assert "logs-DATE.zip" in asked and "FileNotFoundError raised in test_archiver.py" in asked
    assert "--- archiver.py ---" in asked and "--- test_archiver.py ---" in asked
    assert "x = 1" in models.prompts[-1][1]["content"] and sp.KEEP_TESTS in models.prompts[-1][1]["content"]


def test_code_and_its_test_can_each_be_repaired_once(project, monkeypatch):
    models = Models(monkeypatch, groq=plan("archiver.py", "test_archiver.py"), cohere=archiver_editor,
                    nvidia=['{"file": "archiver.py", "fix": "x"}', '{"file": "test_archiver.py", "fix": "y"}'])
    failed = result("failed", output=UNITTEST_OUTPUT)
    run = Run(project, "Create archiver.py and test_archiver.py", tests=[failed, failed, failed])
    assert run.names == ["archiver.py", "test_archiver.py", "archiver.py", "test_archiver.py"]
    assert models.providers.count("nvidia") == 2 and len(run.tested) == 3 and run.outcome.status == "incomplete"


# ---------------------------------------------------------------- cost policy, local models, telemetry


def test_blocked_routes_are_never_called(project, monkeypatch):
    models = Models(monkeypatch, groq=plan("a.py", "b.py"), cohere=fenced("x = 1"))
    run = Run(project, blocked={"cline-cohere-direct", "copilot"})
    assert "cohere" not in models.providers and not run.copilot_calls
    assert ("cohere", "skipped_not_suitable") in run.attempts("editor")
    assert run.outcome.status == "incomplete" and not run.staged


def hooks_for(tmp_path, cfg, store=None):
    state = {"run_id": "t", "status": "running", "attempts": [], "events": []}
    return orchestrator.make_pipeline_hooks(state=state, cfg=cfg, project=tmp_path, circuit_store=store,
                                            auto_approve=False, run_tests=lambda s: None)


def test_real_cost_policy_fails_closed(tmp_path, monkeypatch):
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
    agents = {a["name"]: a for a in cfg["agents"]}
    hooks = hooks_for(tmp_path, cfg)
    cohere = agents["cline-cohere-direct"]
    # Verified once at the start of the run, but the live balance can no longer be read.
    copilot = {**agents["copilot"], "included_allowance_verified": True, "remaining_included_requests": 40}
    assert hooks.blocked(cohere) == "" and hooks.blocked(copilot)
    allowance = {"included_allowance_verified": True, "remaining_included_requests": 3}
    monkeypatch.setattr(provider_policy, "copilot_allowance", lambda *a, **k: dict(allowance))
    assert hooks.blocked(copilot) == ""
    allowance["remaining_included_requests"] = 0
    assert hooks.blocked(copilot)
    args = ["some-paid-model" if x == "north-mini-code-1-0" else x for x in cohere["args"]]
    assert hooks.blocked({**cohere, "args": args})
    monkeypatch.setattr(orchestrator, "is_zero_cost_agent", lambda *a, **k: 1 / 0)
    assert "failed" in hooks.blocked(cohere)


def test_local_models_never_take_part(project, monkeypatch):
    models = Models(monkeypatch)
    roles = {role: [*names, "cline-ollama-vega"] for role, names in sp.DEFAULT_ROLES.items()}
    run = Run(project, blocked={"copilot"}, roles=roles)
    assert run.outcome.status == "no_plan" and "ollama" not in models.providers
    assert all(a["provider"] != "ollama" for a in run.state["attempts"])


def test_attempts_have_phase_tokens_and_time(project, monkeypatch):
    events = []
    provider_streaming.set_sink(events.append)
    Models(monkeypatch, groq=plan("a.py", "b.py"), cohere=fenced("x = 1"))
    run = Run(project)
    attempts = run.state["attempts"]
    assert [a["attempt_number"] for a in attempts] == [1, 2, 3]
    assert [(a["phase"], a["provider"], a["file"]) for a in attempts] == [
        ("architect", "groq", None), ("editor", "cohere", "a.py"), ("editor", "cohere", "b.py")]
    assert all(a["tokens"] == {"input": 10, "output": 5, "total": 15, "estimated": False} for a in attempts)
    assert all(a["duration_seconds"] >= 0 and a["finished_at"] for a in attempts)
    assert run.state["specialist_pipeline"]["phases"]["editor"]["calls"] == 2
    labels = [e["label"] for e in events if e["type"] == "agent_step" and e["status"] != "running"]
    assert labels == ["Scout: reading the named files", "Architect: 2 files planned", "Editor [1/2] a.py",
                      "Editor [2/2] b.py", "Verifier: checking the files"]


def test_hidden_text_still_counts_tokens():
    events = []
    provider_streaming.set_sink(events.append)
    with provider_streaming.hidden_text():
        call = provider_streaming.CallTelemetry("groq", "m", [{"content": "hello there"}])
        call.on_delta('[{"file": "a.py"}]' * 10)
        call.finish()
    assert {e["type"] for e in events} == {"token_usage"} and provider_streaming.session_total() > 0


# ---------------------------------------------------------------- through the orchestrator


def orchestrate(monkeypatch, capsys, project, task, *extra, review=True, only=()):
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
    cfg["project_path"] = str(project)  # the configured one exists only on the owner's computer
    cfg["agents"] = [a for a in cfg["agents"] if not only or a["name"] in only]
    monkeypatch.setattr(orchestrator, "read_config", lambda: json.loads(json.dumps(cfg)))
    for name in ("ORCHESTRATOR_AUTO_APPROVE", "ORCHESTRATOR_SPECIALIST_PIPELINE", "ORCHESTRATOR_STAGED_REVIEW"):
        monkeypatch.setenv(name, "0")
    monkeypatch.delenv("ORCHESTRATOR_SPECIALIST_PIPELINE")
    if review:
        monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "1")
    for name in ("UI_MODE", "GLOBAL_AUTO_APPROVE", "AUTOPILOT_MODE"):
        monkeypatch.setattr(orchestrator, name, False)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "--ui-mode", "--confirm", "--project", str(project), "--task", task, *extra])
    code = orchestrator.main()
    out, errors = capsys.readouterr()
    assert (orchestrator.STATE_DIR / "latest.json").is_file(), errors
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    return code, json.loads((orchestrator.STATE_DIR / "latest.json").read_text(encoding="utf-8")), events, out


@pytest.fixture
def no_cascade(monkeypatch):
    """Fail every agent process, and record which ones the standard cascade started."""
    started = []

    def refuse(self, prompt):
        started.append(getattr(self, "provider", None) or " ".join(map(str, self.command)))
        raise orchestrator.OrchestratorError("not available in this test")

    monkeypatch.setattr(orchestrator.ACPProcess, "run_task", refuse)
    monkeypatch.setattr(orchestrator, "run_ollama_fallback", lambda *a, **k: started.append("ollama-text") or {"outcome": "failed"})
    return started


def test_full_run_stages_everything_and_writes_nothing(project, monkeypatch, capsys, no_cascade):
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    before = disk(project)
    Models(monkeypatch, groq=plan("a.py", "b.py", "c.txt"),
           cohere=[fenced("a = 1"), fenced("b = 1"), patch("two", "three")])
    code, state, events, out = orchestrate(monkeypatch, capsys, project, TASK)
    assert code == 0 and state["status"] == "completed", out
    assert [Path(e["path"]).name for e in events if e["type"] == "stage_file"] == ["a.py", "b.py", "c.txt"]
    assert not no_cascade and disk(project) == before
    assert state["workspace_check"]["changed"] is False and "Staged 3 of 3" in state["final_response"]
    assert '"goal"' not in "".join(line for line in out.splitlines() if not line.startswith("{"))
    log = json.loads((orchestrator.LOG_DIR / f"run-{state['run_id']}.json").read_text(encoding="utf-8"))
    assert [a["attempt_number"] for a in log["attempts"]] == [1, 2, 3, 4]


def test_no_plan_uses_the_cascade_but_never_ollama(project, monkeypatch, capsys, no_cascade):
    Models(monkeypatch)
    code, state, _, out = orchestrate(monkeypatch, capsys, project, TASK)
    assert code == 2 and state["specialist_pipeline"]["status"] == "no_plan"
    assert not any("ollama" in s for s in no_cascade), no_cascade
    assert "ollama" not in {a.get("provider") for a in state["attempts"]} and "Small local models" in out


@pytest.mark.parametrize("task, extra, review", [
    ("Update c.txt", (), True), ("What do a.py and b.py do?", ("--chat-mode", "ask"), True),
    (TASK, ("--execution-mode", "plan"), True), (TASK, ("--no-specialist-pipeline",), True), (TASK, (), False),
])
def test_other_runs_keep_the_standard_path(project, monkeypatch, capsys, no_cascade, task, extra, review):
    monkeypatch.setattr(sp.Pipeline, "run", lambda self: pytest.fail("the pipeline started"))
    monkeypatch.setattr(orchestrator, "run_local_chat_only", lambda *a, **k: "answer")
    Models(monkeypatch)
    _, state, _, _ = orchestrate(monkeypatch, capsys, project, task, *extra, review=review, only=("cline-gemini-flash",))
    assert "specialist_pipeline" not in state and state["attempts"]


# ---------------------------------------------------------------- topological waves, parallel Wave 2, AST injection


def test_compute_waves_groups_dependencies_and_handles_cycles(project):
    plan_json = json.dumps([
        {"file": "archiver.py", "action": "create", "goal": "core", "depends_on": []},
        {"file": "cli.py", "action": "create", "goal": "cli", "depends_on": ["archiver.py"]},
        {"file": "test_archiver.py", "action": "create", "goal": "tests", "depends_on": ["archiver.py"]},
        {"file": "test_cli.py", "action": "create", "goal": "cli tests", "depends_on": ["cli.py"]},
    ])
    items = sp.parse_plan(plan_json, project)
    waves, has_cycle = sp.compute_waves(items)
    assert has_cycle is False
    assert [[i.file for i in w] for w in waves] == [
        ["archiver.py"],
        ["cli.py", "test_archiver.py"],
        ["test_cli.py"],
    ]
    assert [i.wave for i in items] == [1, 2, 2, 3]

    # Cycle fallback returns sequential waves in original plan order
    cyclic_json = json.dumps([
        {"file": "a.py", "action": "create", "goal": "a", "depends_on": ["b.py"]},
        {"file": "b.py", "action": "create", "goal": "b", "depends_on": ["a.py"]},
    ])
    cyclic_items = sp.parse_plan(cyclic_json, project)
    seq_waves, has_cycle = sp.compute_waves(cyclic_items)
    assert has_cycle is True
    assert [[i.file for i in w] for w in seq_waves] == [["a.py"], ["b.py"]]


def test_parallel_wave2_editing_injects_wave1_ast_signatures_and_isolates_failures(project, monkeypatch):
    import threading
    import time

    plan_json = json.dumps([
        {"file": "archiver.py", "action": "create", "goal": "add format_summary", "depends_on": []},
        {"file": "cli.py", "action": "create", "goal": "use format_summary", "depends_on": ["archiver.py"]},
        {"file": "test_archiver.py", "action": "create", "goal": "test format_summary", "depends_on": ["archiver.py"]},
    ])
    active_w2 = 0
    peak_w2 = 0
    lock = threading.Lock()
    wave2_prompts: dict[str, str] = {}

    def cohere_editor(messages):
        nonlocal active_w2, peak_w2
        user = messages[1]["content"]
        if "FILE: archiver.py" in user:
            return fenced(
                "def format_summary(stats: dict, as_json: bool = False) -> dict:\n"
                "    return {'archived': stats.get('archived', 0), 'format': 'json' if as_json else 'text'}"
            )
        with lock:
            active_w2 += 1
            peak_w2 = max(peak_w2, active_w2)
        time.sleep(0.06)
        try:
            if "FILE: cli.py" in user:
                wave2_prompts["cli.py"] = user
                return fenced("from archiver import format_summary\nprint(format_summary({}, as_json=True))")
            wave2_prompts["test_archiver.py"] = user
            return fenced("from archiver import format_summary\nassert format_summary({})['archived'] == 0")
        finally:
            with lock:
                active_w2 -= 1

    Models(monkeypatch, groq=plan_json, cohere=cohere_editor)
    run = Run(project, "Create archiver.py, cli.py, and test_archiver.py", max_parallel_editors=2)
    assert run.outcome.status == "complete"
    assert set(run.names) == {"archiver.py", "cli.py", "test_archiver.py"}
    assert peak_w2 == 2
    assert run.state["specialist_pipeline"]["waves"][0]["parallel"] is False
    assert run.state["specialist_pipeline"]["waves"][1]["parallel"] is True
    # Wave 1 live AST signature + return keys injected into BOTH parallel Wave 2 prompts
    for fname in ("cli.py", "test_archiver.py"):
        assert "LIVE SIGNATURES OF STAGED DEPENDENCY FILES" in wave2_prompts[fname]
        assert "format_summary(stats: dict, as_json: bool=False) -> dict" in wave2_prompts[fname]
        assert "dict{archived, format}" in wave2_prompts[fname]
    # Deterministic summary includes diff counts
    assert "(+2 -0)" in run.outcome.text

    # Failure in one parallel Wave 2 file never discards the other Wave 2 file or Wave 1
    def partial_fail_editor(messages):
        user = messages[1]["content"]
        if "FILE: archiver.py" in user:
            return fenced("def format_summary(x=1):\n    return {'ok': True}")
        if "FILE: cli.py" in user:
            return "cannot edit right now"
        return fenced("from archiver import format_summary\nassert format_summary()['ok']")

    Models(monkeypatch, groq=plan_json, cohere=partial_fail_editor, cloudflare=partial_fail_editor, gemini=partial_fail_editor)
    run2 = Run(project, "Create archiver.py, cli.py, and test_archiver.py", blocked={"copilot"}, max_parallel_editors=2)
    assert run2.outcome.status == "incomplete"
    assert set(run2.names) == {"archiver.py", "test_archiver.py"}
    assert "- `cli.py`" in run2.outcome.text.split("Not done:")[1]


def test_noop_trailing_newline_edit_is_rejected_and_never_staged(project, monkeypatch):
    # c.txt has b"one\ntwo\n"; returning identical lines without trailing newline is a +0 -0 no-op
    Models(monkeypatch, groq=plan("a.py", "c.txt"), cohere=[fenced("a = 1"), fenced("one\ntwo")])
    run = Run(project, blocked={"copilot"})
    assert "a.py" in run.names
    assert "c.txt" not in run.names
    assert str(project / "c.txt") not in run.pipeline.staged()


def test_kwarg_attribute_access_is_not_treated_as_requested_file(project):
    task = "Update cli.py to call format_summary(result, as_json=args.json) and update archiver.py"
    assert sp.requested_files(task, project) == ["cli.py", "archiver.py"]


def test_syntax_repaired_file_still_gets_one_test_failure_repair(project, monkeypatch):
    models = Models(
        monkeypatch,
        groq=plan("a.py", "test_a.py"),
        cohere=[fenced("a = 1"), fenced("def broken(:"), patch("assert 1 == 2", "assert 1 == 1")],
        gemini=[fenced("assert 1 == 2")],
        nvidia='{"file": "test_a.py", "fix": "fix assertion"}',
    )
    run = Run(project, "Create a.py and test_a.py", blocked={"copilot"},
              tests=[result("failed", "1 failed", "test_a.py:1: AssertionError"), result("passed", "1 passed")])
    assert run.outcome.status == "complete"
    assert run.staged[-1] == ("test_a.py", "assert 1 == 1\n")
    assert "Tests passed: 1 passed" in run.outcome.text


def test_parallel_wave_assigns_unique_attempt_numbers(project, monkeypatch):
    import time

    plan_json = json.dumps([
        {"file": "archiver.py", "action": "create", "goal": "Create format_summary", "depends_on": []},
        {"file": "cli.py", "action": "create", "goal": "Create cli", "depends_on": ["archiver.py"]},
        {"file": "test_archiver.py", "action": "create", "goal": "Create test", "depends_on": ["archiver.py"]},
    ])

    def slow_editor(messages):
        user = messages[1]["content"]
        if "FILE: archiver.py" in user:
            return fenced("def format_summary(x=1):\n    return {'ok': True}")
        time.sleep(0.05)
        return fenced("x = 1\n")

    Models(monkeypatch, groq=plan_json, cohere=slow_editor)
    run = Run(project, "Create archiver.py, cli.py, and test_archiver.py", blocked={"copilot"}, max_parallel_editors=2)
    assert run.outcome.status == "complete"
    nums = [a["attempt_number"] for a in run.state["attempts"]]
    assert len(nums) == len(set(nums)), f"duplicate attempt numbers: {nums}"


