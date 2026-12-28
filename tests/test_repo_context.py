"""Hermetic unit tests for repo_context: concurrent batch reads and AST/signature repo maps."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

import acp_provider_bridge as bridge
import repo_context


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "archiver.py").write_text(
        '''"""Log archiver core."""
from pathlib import Path


class ArchiveConfig:
    keep: int = 50
    dry_run: bool = True

    def __init__(self, root: Path, keep: int = 50, dry_run: bool = True) -> None:
        self.root = root
        self.keep = keep
        self.dry_run = dry_run

    def _internal(self) -> None:
        pass

    def summary(self) -> dict:
        return {"keep": self.keep, "dry_run": self.dry_run}


def archive_old_logs(dir_path: str, keep: int = 50, *, dry_run: bool = True) -> dict:
    if keep < 0:
        return None
    result = {"kept": keep, "archived": 0}
    result["archive_path"] = "logs.zip"
    return result


def _private_helper():
    return "hidden"
''',
        encoding="utf-8",
    )
    (root / "utils.ts").write_text(
        '''export interface SummaryRow {
  file: string;
  count: number;
}

export type FormatMode = "json" | "text";

export class Formatter extends BaseFormatter {
  render() {}
}

export async function formatReport(items: SummaryRow[], mode: FormatMode = "text"): Promise<string> {
  return JSON.stringify(items);
}

export const countItems = (items: SummaryRow[]): number => items.length;
''',
        encoding="utf-8",
    )
    (root / "legacy.js").write_text(
        '''function parseFlags(argv) {
  return argv;
}
exports.runCli = (args) => args;
module.exports = { parseFlags, runCli };
''',
        encoding="utf-8",
    )
    (root / ".env").write_text("SECRET_API_KEY=super-secret-value\n", encoding="utf-8")
    (root / ".env.example").write_text("SECRET_API_KEY=changeme\n", encoding="utf-8")
    (root / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")
    (root / "binary.dat").write_bytes(b"PNG\x00\x01\x02\x03")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
    return root


def test_read_files_concurrent_batch_preserves_order_and_deduplicates(sample_repo: Path):
    results = repo_context.read_files(
        sample_repo,
        ["archiver.py", "utils.ts", "archiver.py", "legacy.js"],
        max_workers=4,
    )
    assert [r.relative_path for r in results] == ["archiver.py", "utils.ts", "legacy.js"]
    assert all(r.ok for r in results)
    assert "def archive_old_logs" in results[0].content
    assert "export async function formatReport" in results[1].content
    assert "module.exports" in results[2].content


def test_read_files_actually_runs_concurrently(sample_repo: Path, monkeypatch):
    for i in range(4):
        (sample_repo / f"f{i}.txt").write_text(f"hello {i}\n", encoding="utf-8")

    active = 0
    peak = 0
    lock = threading.Lock()
    real_read = repo_context._read_one_unlocked

    def tracked_read(*args, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        try:
            return real_read(*args, **kwargs)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(repo_context, "_read_one_unlocked", tracked_read)
    results = repo_context.read_files(sample_repo, [f"f{i}.txt" for i in range(4)], max_workers=4)
    assert len(results) == 4 and all(r.ok for r in results)
    assert peak >= 2


def test_read_files_enforces_per_file_and_total_char_budgets(sample_repo: Path):
    for i in range(4):
        (sample_repo / f"big{i}.txt").write_text("\n".join(f"line-{i}-{n}" for n in range(100)) + "\n", encoding="utf-8")

    results = repo_context.read_files(
        sample_repo,
        [f"big{i}.txt" for i in range(4)],
        per_file_chars=120,
        total_chars=250,
    )
    assert all(len(r.content) <= 120 for r in results)
    assert sum(len(r.content) for r in results) <= 250
    assert results[0].ok and results[0].truncated
    assert results[1].ok and results[1].truncated
    # Later files cannot exceed remaining total budget
    assert any(not r.ok and "budget" in r.error.lower() for r in results[2:]) or sum(len(r.content) for r in results) <= 250


def test_read_files_blocks_workspace_escapes_secrets_and_binaries(sample_repo: Path, tmp_path: Path):
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")

    results = repo_context.read_files(
        sample_repo,
        [
            ".env",
            "id_rsa",
            ".git/config",
            "../outside_secret.txt",
            str(outside),
            "binary.dat",
            ".env.example",
        ],
    )
    by_req = {r.requested: r for r in results}
    for blocked in (".env", "id_rsa", ".git/config", "../outside_secret.txt", str(outside), "binary.dat"):
        assert not by_req[blocked].ok, f"expected {blocked} to be blocked"
        assert "super-secret-value" not in by_req[blocked].content
        assert "TOP_SECRET_OUTSIDE" not in by_req[blocked].content
    # Safe env templates remain readable
    assert by_req[".env.example"].ok
    assert "changeme" in by_req[".env.example"].content


def test_read_files_prefers_staged_overlay(sample_repo: Path):
    staged = {str(sample_repo / "archiver.py"): "def staged_fn(x: int = 7) -> int:\n    return x\n"}
    results = repo_context.read_files(sample_repo, ["archiver.py"], staged=staged)
    assert results[0].ok and results[0].from_staged
    assert "def staged_fn(x: int = 7)" in results[0].content


def test_python_ast_signature_and_return_key_extraction(sample_repo: Path):
    text = (sample_repo / "archiver.py").read_text(encoding="utf-8")
    sig = repo_context.extract_file_signatures("archiver.py", text)
    assert "[archiver.py]" in sig
    assert "class ArchiveConfig:" in sig
    assert "def __init__(self, root: Path, keep: int=50, dry_run: bool=True) -> None" in sig
    assert "def summary(self) -> dict" in sig
    assert "dict{keep, dry_run}" in sig
    assert "def archive_old_logs(dir_path: str, keep: int=50, *, dry_run: bool=True) -> dict" in sig
    assert "dict{kept, archived, archive_path}" in sig
    assert "_private_helper" not in sig
    assert "_internal" not in sig


def test_js_ts_signature_extraction(sample_repo: Path):
    ts_sig = repo_context.extract_file_signatures("utils.ts", (sample_repo / "utils.ts").read_text(encoding="utf-8"))
    assert "export interface SummaryRow" in ts_sig
    assert "export type FormatMode" in ts_sig
    assert "export class Formatter extends BaseFormatter" in ts_sig
    assert "export function formatReport(" in ts_sig
    assert "export const countItems =" in ts_sig

    js_sig = repo_context.extract_file_signatures("legacy.js", (sample_repo / "legacy.js").read_text(encoding="utf-8"))
    assert "exports.runCli" in js_sig
    assert "module.exports = {parseFlags, runCli}" in js_sig


def test_build_repo_map_respects_budget_and_staged_overrides(sample_repo: Path):
    staged = {
        str(sample_repo / "archiver.py"): (
            "def format_summary(stats: dict, as_json: bool = False) -> dict:\n"
            "    return {'ok': True, 'count': stats.get('kept', 0)}\n"
        )
    }
    repo_map = repo_context.build_repo_map(
        sample_repo,
        ["archiver.py", "utils.ts", ".env"],
        staged=staged,
        max_chars=1200,
    )
    assert "format_summary(stats: dict, as_json: bool=False) -> dict" in repo_map
    assert "dict{ok, count}" in repo_map
    assert "formatReport" in repo_map
    assert "super-secret-value" not in repo_map
    assert len(repo_map) <= 1200


def test_acp_bridge_supports_batch_read_files_in_single_turn(sample_repo: Path, monkeypatch):
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    seen_prompts: list[str] = []

    def fake_call(_provider, _model, messages, *_a, **_k):
        if len(seen_prompts) == 0:
            seen_prompts.append(messages[-1]["content"])
            return bridge.ProviderCallResult(text="@@READ_FILES: archiver.py, utils.ts, .env@@")
        seen_prompts.append(messages[-1]["content"])
        return bridge.ProviderCallResult(text="Done inspecting both files.\nORCHESTRATOR_STATUS: COMPLETE")

    monkeypatch.setattr(bridge, "call_provider_messages", fake_call)
    server = bridge.ACPBridgeServer("gemini", "m", auto_approve=True, read_only=True)
    server.cwd = sample_repo
    out = server.handle_prompt("Inspect archiver.py and utils.ts")
    assert len(seen_prompts) == 2
    assert "def archive_old_logs" in seen_prompts[1]
    assert "export async function formatReport" in seen_prompts[1]
    assert "ERROR:" in seen_prompts[1]
    assert "super-secret-value" not in seen_prompts[1]
    assert "Done inspecting" in out


def test_cjs_object_exports_extracts_keys_only():
    js = "module.exports = { foo: internalFoo, bar, baz: helperFn };\n"
    sig = repo_context.extract_file_signatures("mod.js", js)
    assert "module.exports = {foo, bar, baz}" in sig
    assert "internalFoo" not in sig
    assert "helperFn" not in sig


def test_large_invalid_utf8_file_is_rejected_consistently(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(repo_context, "MAX_READ_BYTES", 64)
    bad = tmp_path / "big_bad.txt"
    bad.write_bytes(b"a" * 30 + b"\xff\xfe" + b"b" * 80)
    res = repo_context.read_files(tmp_path, ["big_bad.txt"])
    assert len(res) == 1 and not res[0].ok
    assert "UTF-8" in res[0].error


def test_preload_oversized_first_file_does_not_starve_smaller_file(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(bridge, "PRELOAD_CHARS", 200)
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    (tmp_path / "big.py").write_text("x = 1\n" * 100, encoding="utf-8")
    (tmp_path / "small.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    seen_initial: list[str] = []

    def fake_call(_provider, _model, messages, *_a, **_k):
        seen_initial.append(messages[1]["content"])
        return bridge.ProviderCallResult(text="Done.\nORCHESTRATOR_STATUS: COMPLETE")

    monkeypatch.setattr(bridge, "call_provider_messages", fake_call)
    server = bridge.ACPBridgeServer("gemini", "m", auto_approve=True, read_only=False)
    server.cwd = tmp_path
    server.handle_prompt("Update big.py and small.py")
    assert seen_initial
    assert "def ok():" in seen_initial[0]
    assert "big.py" not in seen_initial[0] or "[TOOL: read_file 'big.py']" not in seen_initial[0]


def test_space_separated_read_files_marker_reads_all_files(sample_repo: Path, monkeypatch):
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    seen_prompts: list[str] = []

    def fake_call(_provider, _model, messages, *_a, **_k):
        if len(seen_prompts) == 0:
            seen_prompts.append(messages[-1]["content"])
            return bridge.ProviderCallResult(text="@@READ_FILES: archiver.py utils.ts@@")
        seen_prompts.append(messages[-1]["content"])
        return bridge.ProviderCallResult(text="Done.\nORCHESTRATOR_STATUS: COMPLETE")

    monkeypatch.setattr(bridge, "call_provider_messages", fake_call)
    server = bridge.ACPBridgeServer("gemini", "m", auto_approve=True, read_only=True)
    server.cwd = sample_repo
    server.handle_prompt("Inspect archiver.py and utils.ts")
    assert len(seen_prompts) == 2
    assert "def archive_old_logs" in seen_prompts[1]
    assert "export async function formatReport" in seen_prompts[1]
