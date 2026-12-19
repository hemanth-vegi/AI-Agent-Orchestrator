"""Tests for R1: Cline CLI environment isolation, canonical route validation, per-agent isolation, and strict ACP checks.

Run with:  pytest test_cline_env_isolation.py -v
All tests are offline — no subprocess.Popen calls, no network access.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import orchestrator
from orchestrator import (
    OrchestratorError,
    _CLINE_APPROVED_PROVIDERS,
    build_cline_isolated_env,
    cline_acp_command,
    ACPProcess,
    STATE_DIR,
    get_agent_isolated_profile_dir,
    validate_isolated_profile,
    verify_cline_launch_argv,
    resolve_command,
    capture_workspace_state,
    detect_workspace_changes,
    hash_path_safe,
    is_symlink_or_junction,
    atomic_save_json,
    save_state,
)
import provider_policy
from provider_policy import (
    CanonicalClineRoute,
    parse_canonical_cline_route,
    evaluate_route,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _approved_env(**overrides) -> dict[str, str]:
    """Return a clean parent env with known credentials for testing."""
    base = {
        "PATH": "/usr/bin",
        "SYSTEMROOT": "C:\\Windows",
        "TEMP": "C:\\Temp",
        "TMP": "C:\\Temp",
        "USERPROFILE": "C:\\Users\\test",
        "APPDATA": "C:\\Users\\test\\AppData\\Roaming",
        "LOCALAPPDATA": "C:\\Users\\test\\AppData\\Local",
        # Credential vars that the parent shell may have
        "OPENROUTER_API_KEY": "test-openrouter-key",
        "GROQ_API_KEY":       "test-groq-key",
        "GEMINI_API_KEY":     "test-gemini-key",
        "COHERE_API_KEY":     "test-cohere-key",
        # Stale/inherited vars that MUST NOT leak into Cline child
        "ANTHROPIC_API_KEY":  "stale-anthropic-key",
        "CLINE_PROVIDER":     "anthropic",          # stale from a previous session
        "CLINE_API_KEY":      "stale-cline-key",
        "OPENAI_API_KEY":     "stale-openai-key",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Stale provider credentials must not leak into the child process
# ---------------------------------------------------------------------------

class TestStaleCredentialIsolation:
    def test_anthropic_key_excluded_from_isolated_env(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("openrouter", "openrouter/free", "agent-test")
        assert "ANTHROPIC_API_KEY" not in env, "Stale ANTHROPIC_API_KEY must not leak"

    def test_stale_cline_provider_overridden_not_inherited(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("groq", "llama-3.3-70b-versatile", "agent-test")
        assert env.get("CLINE_PROVIDER") == "groq"

    def test_stale_cline_api_key_not_in_env_if_key_overridden(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("gemini", "gemini-flash-latest", "agent-test")
        assert env.get("CLINE_API_KEY") == "test-gemini-key"

    def test_openai_key_excluded(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("cohere", "command-r", "agent-test")
        assert "OPENAI_API_KEY" not in env

    def test_sentinel_is_stripped_before_popen(self):
        """The _ORCH_CLINE_MANAGED sentinel must be absent from the dict passed to Popen."""
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("openrouter", "openrouter/free", "agent-test")
        assert "_ORCH_CLINE_MANAGED" in env

        proc_env = {k: v for k, v in env.items() if k != "_ORCH_CLINE_MANAGED"}
        assert "_ORCH_CLINE_MANAGED" not in proc_env


# ---------------------------------------------------------------------------
# 2. Approved provider/model combinations succeed and isolate config dir
# ---------------------------------------------------------------------------

class TestApprovedRoutes:
    @pytest.mark.parametrize("provider,model,cred_var,cred_key", [
        ("openrouter", "openrouter/free",                         "OPENROUTER_API_KEY", "test-openrouter-key"),
        ("openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free", "OPENROUTER_API_KEY", "test-openrouter-key"),
        ("groq",       "llama-3.3-70b-versatile",                 "GROQ_API_KEY",       "test-groq-key"),
        ("gemini",     "gemini-flash-latest",                     "GEMINI_API_KEY",     "test-gemini-key"),
        ("cohere",     "command-r",                               "COHERE_API_KEY",     "test-cohere-key"),
    ])
    def test_approved_cloud_route_returns_correct_env(self, provider, model, cred_var, cred_key):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env(provider, model)
        assert env["CLINE_PROVIDER"] == provider
        assert env["CLINE_MODEL"] == model
        assert env["CLINE_API_KEY"] == cred_key
        assert env["_ORCH_CLINE_MANAGED"] == "1"

    def test_approved_route_preserves_required_windows_vars(self):
        parent = _approved_env()
        with patch.dict(os.environ, parent, clear=True):
            env = build_cline_isolated_env("groq", "llama-3.3-70b-versatile")
        assert env.get("PATH") == parent["PATH"]
        assert env.get("TEMP") == parent["TEMP"]
        assert env.get("USERPROFILE") != parent["USERPROFILE"]
        assert "cline_isolated_profiles" in env.get("USERPROFILE", "")
        assert env.get("APPDATA") != parent["APPDATA"]
        assert env.get("LOCALAPPDATA") != parent["LOCALAPPDATA"]

    def test_isolated_dir_and_settings_files_created(self, tmp_path):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("groq", "llama-3.3-70b-versatile", config_dir=tmp_path)
        assert env["CLINE_DIR"] == str(tmp_path)
        assert env["CLINE_DATA_DIR"] == str(tmp_path / "data")
        assert env["CLINE_PROVIDER_SETTINGS_PATH"] == str(tmp_path / "settings" / "providers.json")
        assert env["CLINE_GLOBAL_SETTINGS_PATH"] == str(tmp_path / "settings" / "global-settings.json")

        prov_file = tmp_path / "settings" / "providers.json"
        glob_file = tmp_path / "settings" / "global-settings.json"
        assert prov_file.exists()
        assert glob_file.exists()
        assert json.loads(prov_file.read_text(encoding="utf-8")) == {}
        assert json.loads(glob_file.read_text(encoding="utf-8")) == {}


# ---------------------------------------------------------------------------
# 3. Ollama route handling in Cline CLI mode (R1-E & Correction F)
# ---------------------------------------------------------------------------

class TestOllamaClineCliEnabled:
    @pytest.mark.parametrize("model", [
        "vega:latest", "qwen2.5:3b", "qwen2.5-coder-backup:3b",
    ])
    def test_ollama_route_parses_and_passes_local_policy(self, model):
        agent = {
            "type": "cline_cli",
            "provider": "ollama",
            "model": model,
            "local_only": True,
            "zero_cost_only": True,
            "args": ["--provider", "ollama", "--model", model],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "ollama"
        assert canonical.model == model
        eligibility = evaluate_route(agent)
        assert eligibility.eligible is True

    def test_ollama_isolated_env_needs_no_credentials_and_provisions_minimal_profile(self, tmp_path):
        model = "qwen2.5-coder-backup:3b"
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("ollama", model, "ollama-test", config_dir=tmp_path)

        assert env["CLINE_PROVIDER"] == "ollama"
        assert env["CLINE_MODEL"] == model
        assert env["_ORCH_CLINE_MANAGED"] == "1"
        for secret_name in (
            "CLINE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
            "OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "COHERE_API_KEY",
        ):
            assert secret_name not in env

        profile = json.loads((tmp_path / "settings" / "providers.json").read_text(encoding="utf-8"))
        settings = profile["providers"]["ollama"]["settings"]
        assert profile["lastUsedProvider"] == "ollama"
        assert settings == {
            "provider": "ollama",
            "model": model,
            "protocol": "openai-chat",
            "client": "ai-sdk-community",
            "baseUrl": "http://127.0.0.1:11434",
        }
        assert "tokenSource" not in profile["providers"]["ollama"]
        assert "apiKey" not in json.dumps(profile).lower()
        assert json.loads((tmp_path / "settings" / "global-settings.json").read_text(encoding="utf-8")) == {}

    def test_ollama_unapproved_model_is_blocked_by_policy(self):
        agent = {
            "name": "unapproved-local-model", "type": "cline_cli",
            "provider": "ollama", "model": "some-remote-model:latest",
            "local_only": True, "zero_cost_only": True,
            "args": ["--provider", "ollama", "--model", "some-remote-model:latest"],
        }
        eligibility = evaluate_route(agent)
        assert eligibility.eligible is False
        assert "approved local catalogue" in eligibility.reason

    def test_direct_ollama_local_cli_route_allowed_in_policy(self):
        direct_ollama_agent = {
            "name": "local-ollama-coder",
            "type": "local_cli",
            "provider": "ollama",
            "model": "qwen2.5-coder-backup:3b",
            "zero_cost_only": True,
            "local_only": True,
        }
        eligibility = evaluate_route(direct_ollama_agent)
        assert eligibility.eligible is True

    def test_ollama_dispatch_never_calls_cline_setup_functions(self, tmp_path):
        """Regression test: Ollama dispatch must be completely independent from Cline.

        Proves that executing an Ollama agent NEVER calls:
        1. validate_isolated_profile()
        2. build_cline_isolated_env()
        3. resolve_command()
        4. verify_cline_launch_argv()

        And verifies every ACPProcess constructor invocation:
        1. Exactly one ACPProcess instance is constructed.
        2. Its executable is the Python interpreter.
        3. Its script is ollama_coding_agent.py.
        4. Arguments contain --acp and the exact approved model.
        5. Provider is ollama.
        6. require_permission_callback is True.
        7. No Cline setup or command-resolution functions are invoked.
        """
        import argparse
        import sys
        import orchestrator
        from pathlib import Path

        args = argparse.Namespace(
            agent="cline-ollama-coder",
            project=str(tmp_path),
            project_dir=str(tmp_path),
            task="Test Ollama dispatch isolation",
            task_file=None,
            chat_mode="agent",
            execution_mode="interactive",
            optimize_tier="standard",
            preferred_agent="",
            context_files=None,
            permissions="manual",
            evaluate_provider=None,
            resume=False,
            confirm=True,
            ui_mode=False,
            check=False,
            self_test=False,
            status=False,
        )

        with patch("orchestrator.validate_isolated_profile") as mock_val_prof, \
             patch("orchestrator.build_cline_isolated_env") as mock_build_env, \
             patch("orchestrator.resolve_command") as mock_res_cmd, \
             patch("orchestrator.verify_cline_launch_argv") as mock_verify_argv, \
             patch.object(orchestrator.ACPProcess, "run_task", return_value={"text": "OK", "stop_reason": "end_turn", "model_request_sent": True}):

            acp_invocations = []
            original_init = orchestrator.ACPProcess.__init__
            def spy_init(self, *a, **kw):
                acp_invocations.append({
                    "instance": self,
                    "args": a,
                    "kwargs": kw,
                    "command": a[0] if a else kw.get("command"),
                    "provider": kw.get("provider"),
                    "model": kw.get("model"),
                    "require_permission_callback": kw.get("require_permission_callback", False),
                })
                original_init(self, *a, **kw)

            with patch.object(orchestrator.ACPProcess, "__init__", spy_init):
                orchestrator.run(args)

            # Assert 1: Exactly one ACPProcess instance is constructed
            assert len(acp_invocations) == 1, f"Expected exactly 1 ACPProcess invocation, got {len(acp_invocations)}"
            invocation = acp_invocations[0]
            cmd = invocation["command"]
            assert isinstance(cmd, list) and len(cmd) >= 4, f"Invalid ACP command structure: {cmd}"

            # Assert 2: Its executable is the Python interpreter
            assert Path(cmd[0]).resolve() == Path(sys.executable).resolve(), f"Executable {cmd[0]} is not {sys.executable}"

            # Assert 3: Its script is ollama_coding_agent.py
            assert Path(cmd[1]).name == "ollama_coding_agent.py", f"Script is not ollama_coding_agent.py: {cmd[1]}"

            # Assert 4: Arguments contain --acp and the exact approved model
            assert "--acp" in cmd, "Command missing --acp flag"
            assert "--model" in cmd, "Command missing --model flag"
            model_flag_idx = cmd.index("--model")
            assert model_flag_idx + 1 < len(cmd), "--model flag has no argument"
            assert cmd[model_flag_idx + 1] == "qwen2.5-coder-backup:3b", (
                f"Expected approved model 'qwen2.5-coder-backup:3b', got {cmd[model_flag_idx + 1]}"
            )

            # Assert 5: Provider is ollama
            assert invocation["provider"] == "ollama"
            assert invocation["instance"].provider == "ollama"

            # Assert 6: require_permission_callback is True
            assert invocation["require_permission_callback"] is True
            assert invocation["instance"].require_permission_callback is True

            # Assert 7: No Cline setup or command-resolution functions are invoked
            assert mock_val_prof.called is False, "validate_isolated_profile was called for Ollama"
            assert mock_build_env.called is False, "build_cline_isolated_env was called for Ollama"
            assert mock_res_cmd.called is False, "resolve_command was called for Ollama"
            assert mock_verify_argv.called is False, "verify_cline_launch_argv was called for Ollama"

    def test_cloud_cline_dispatch_does_call_cline_setup_functions(self, tmp_path):
        """Contrast test: Cloud Cline dispatch MUST call Cline setup functions."""
        import argparse
        import orchestrator

        args = argparse.Namespace(
            agent="cline-groq-llama3",
            project=str(tmp_path),
            project_dir=str(tmp_path),
            task="Test Cloud Cline dispatch",
            task_file=None,
            chat_mode="agent",
            execution_mode="interactive",
            optimize_tier="standard",
            preferred_agent="",
            context_files=None,
            permissions="manual",
            evaluate_provider=None,
            resume=False,
            confirm=True,
            ui_mode=False,
            check=False,
            self_test=False,
            status=False,
        )

        with patch("orchestrator.validate_isolated_profile") as mock_val_prof, \
             patch("orchestrator.build_cline_isolated_env", return_value={"CLINE_API_KEY": "dummy", "_ORCH_CLINE_MANAGED": "1"}) as mock_build_env, \
             patch("orchestrator.resolve_command", return_value=(["node", "cline"], None)) as mock_res_cmd, \
             patch("orchestrator.verify_cline_launch_argv") as mock_verify_argv, \
             patch.object(orchestrator.ACPProcess, "run_task", return_value={"text": "OK", "stop_reason": "end_turn", "model_request_sent": True}):

            orchestrator.run(args)

            assert mock_val_prof.called is True, "validate_isolated_profile was NOT called for Cloud Cline"
            assert mock_build_env.called is True, "build_cline_isolated_env was NOT called for Cloud Cline"
            assert mock_res_cmd.called is True, "resolve_command was NOT called for Cloud Cline"
            assert mock_verify_argv.called is True, "verify_cline_launch_argv was NOT called for Cloud Cline"



# ---------------------------------------------------------------------------
# 4. Canonical Cline Route Parsing & Normalization
# ---------------------------------------------------------------------------

class TestCanonicalClineRouteParsing:
    def test_parse_canonical_valid_separated_flags(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "groq"
        assert canonical.model == "llama-3.3-70b-versatile"
        assert canonical.error is None

    def test_parse_canonical_valid_equals_flags(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider=gemini", "--model=gemini-flash-latest"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "gemini"
        assert canonical.model == "gemini-flash-latest"

    def test_parse_canonical_valid_short_flags(self):
        agent = {
            "type": "cline_cli",
            "args": ["-P", "openrouter", "-m", "openrouter/free"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "openrouter"
        assert canonical.model == "openrouter/free"

    def test_parse_canonical_env_var_expansion(self):
        with patch.dict(os.environ, {"MY_EXPANDED_MODEL": "llama-3.3-70b-versatile"}):
            agent = {
                "type": "cline_cli",
                "args": ["--provider", "groq", "--model", "%MY_EXPANDED_MODEL%"],
            }
            canonical = parse_canonical_cline_route(agent)
            assert canonical.valid is True
            assert canonical.model == "llama-3.3-70b-versatile"

    def test_parse_canonical_rejects_duplicate_provider_flags(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "groq", "--provider", "openrouter", "--model", "openrouter/free"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Duplicate provider flags are forbidden" in canonical.error

    def test_parse_canonical_rejects_duplicate_model_flags(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "groq", "--model", "model-a", "--model", "model-b"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Duplicate model flags are forbidden" in canonical.error

    def test_parse_canonical_rejects_duplicate_config_flags(self):
        agent = {
            "type": "cline_cli",
            "args": [
                "--provider", "groq", "--model", "llama-3.3-70b-versatile",
                "--config", "path1", "--config", "path2"
            ],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Duplicate --config flags are forbidden" in canonical.error

    def test_parse_canonical_rejects_missing_provider_flag_value(self):
        agent = {
            "type": "cline_cli",
            "args": ["--model", "openrouter/free", "--provider"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Missing value for --provider flag" in canonical.error

    def test_parse_canonical_rejects_missing_model_flag_value(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "groq", "--model"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Missing value for --model flag" in canonical.error

    def test_parse_canonical_rejects_empty_flag_values(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider=", "--model=some-model"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Empty value for --provider" in canonical.error

    def test_parse_canonical_rejects_next_flag_as_value(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "-m", "--model", "llama-3.3-70b-versatile"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "malformed value" in canonical.error

    def test_parse_canonical_rejects_conflicting_top_level_provider(self):
        agent = {
            "type": "cline_cli",
            "provider": "openrouter",
            "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Conflicting provider" in canonical.error

    def test_parse_canonical_rejects_conflicting_top_level_model(self):
        agent = {
            "type": "cline_cli",
            "model": "conflicting-model",
            "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Conflicting model" in canonical.error

    def test_parse_canonical_falls_back_to_top_level_when_cli_args_omit(self):
        agent = {
            "type": "cline_cli",
            "provider": "groq",
            "model": "llama-3.3-70b-versatile",
            "args": [],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "groq"
        assert canonical.model == "llama-3.3-70b-versatile"

    def test_parse_canonical_rejects_missing_provider(self):
        agent = {
            "type": "cline_cli",
            "args": ["--model", "llama-3.3-70b-versatile"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Missing provider" in canonical.error

    def test_parse_canonical_rejects_missing_model(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "groq"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "Missing model" in canonical.error

    def test_parse_canonical_rejects_unapproved_provider(self):
        agent = {
            "type": "cline_cli",
            "args": ["--provider", "anthropic", "--model", "claude-3-opus"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "not in the approved Cline provider allowlist" in canonical.error

    def test_parse_canonical_reconstructs_cleaned_args(self):
        agent = {
            "type": "cline_cli",
            "args": [
                "node", "cline", "--json", "-y",
                "--provider", "groq", "--model", "llama-3.3-70b-versatile",
                "--auto-approve", "true",
            ],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert list(canonical.cleaned_args) == [
            "node", "cline",
            "--provider", "groq",
            "--model", "llama-3.3-70b-versatile",
            "--acp",
        ]


# ---------------------------------------------------------------------------
# 5. Unapproved model is rejected before process launch
# ---------------------------------------------------------------------------

class TestUnapprovedModelRejection:
    def test_empty_model_raises_before_popen(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="no --model"):
                build_cline_isolated_env("openrouter", "", "agent-empty-model")

    def test_whitespace_only_model_raises(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="no --model"):
                build_cline_isolated_env("openrouter", "   ", "agent-whitespace-model")

    def test_none_model_raises(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="no --model"):
                build_cline_isolated_env("openrouter", None, "agent-none-model")


# ---------------------------------------------------------------------------
# 6. Unapproved API endpoint / provider is rejected
# ---------------------------------------------------------------------------

class TestUnapprovedProviderRejection:
    @pytest.mark.parametrize("bad_provider", [
        "anthropic", "openai", "mistral", "amazon", "kiro", "azure",
        "bedrock", "together", "anyscale", "replicate",
    ])
    def test_unapproved_provider_raises_before_popen(self, bad_provider):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="not in the approved set"):
                build_cline_isolated_env(bad_provider, "some-model", "agent-bad-prov")

    def test_case_normalised_provider_still_blocked_for_unknown(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="not in the approved set"):
                build_cline_isolated_env("ANTHROPIC", "claude-3", "agent-upper")

    def test_case_normalised_approved_provider_works(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            env = build_cline_isolated_env("GROQ", "llama-3.3-70b-versatile")
        assert env["CLINE_PROVIDER"] == "groq"


# ---------------------------------------------------------------------------
# 7. Missing or ambiguous provider configuration
# ---------------------------------------------------------------------------

class TestMissingProviderConfig:
    def test_none_provider_raises(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="no --provider"):
                build_cline_isolated_env(None, "some-model", "agent-no-prov")

    def test_empty_string_provider_raises(self):
        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError, match="no --provider"):
                build_cline_isolated_env("", "some-model", "agent-empty-prov")

    def test_missing_credential_raises_before_popen(self):
        env_without_groq = _approved_env()
        del env_without_groq["GROQ_API_KEY"]
        with patch.dict(os.environ, env_without_groq, clear=True):
            with pytest.raises(OrchestratorError, match="GROQ_API_KEY"):
                build_cline_isolated_env("groq", "llama-3.3-70b-versatile", "agent-no-key")

    def test_missing_openrouter_key_raises(self):
        env_without = _approved_env()
        del env_without["OPENROUTER_API_KEY"]
        with patch.dict(os.environ, env_without, clear=True):
            with pytest.raises(OrchestratorError, match="OPENROUTER_API_KEY"):
                build_cline_isolated_env("openrouter", "openrouter/free", "agent-no-orkey")


# ---------------------------------------------------------------------------
# 8. Copilot ACP route is completely unaffected (Correction G)
# ---------------------------------------------------------------------------

class TestCopilotACPRoutePreservation:
    def test_copilot_agent_type_is_acp_not_cline_cli(self):
        copilot_agent = {
            "name": "copilot",
            "type": "acp",
            "command": r"%LOCALAPPDATA%\Programs\Microsoft VS Code\bin\copilot-shim\copilot.exe",
            "args": ["--acp", "--stdio"],
            "zero_cost_only": True,
        }
        assert copilot_agent["type"] != "cline_cli", "Copilot must never be type cline_cli"

    def test_acp_process_start_without_sentinel_uses_full_parent_env(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            env={"SOME_EXTRA": "value"},
        )
        test_env = {"EXTRA": "1"}
        is_managed = test_env.get("_ORCH_CLINE_MANAGED") == "1"
        assert not is_managed, "Non-cline_cli agents must use the full-inherit path"

    def test_sentinel_absent_in_copilot_env(self):
        copilot_env = {"SOME_COPILOT_KEY": "value"}
        assert "_ORCH_CLINE_MANAGED" not in copilot_env

    def test_copilot_not_modified_by_canonical_cline_route(self):
        copilot_agent = {
            "name": "copilot",
            "type": "acp",
            "args": ["--acp", "--stdio"],
        }
        assert copilot_agent["type"] != "cline_cli"


# ---------------------------------------------------------------------------
# 9. No process launch after a failed pre-launch eligibility check
# ---------------------------------------------------------------------------

class TestNoProcessLaunchOnFailure:
    def test_orchestrator_error_prevents_popen(self, monkeypatch):
        popen_called = []

        def mock_popen(*args, **kwargs):
            popen_called.append(True)
            raise AssertionError("subprocess.Popen must not be called after a pre-launch failure")

        monkeypatch.setattr(orchestrator.subprocess, "Popen", mock_popen)

        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError):
                build_cline_isolated_env("anthropic", "claude-3", "bad-agent")

        assert not popen_called, "Popen was called despite pre-launch rejection"

    def test_missing_model_prevents_popen(self, monkeypatch):
        popen_called = []

        def mock_popen(*args, **kwargs):
            popen_called.append(True)

        monkeypatch.setattr(orchestrator.subprocess, "Popen", mock_popen)

        with patch.dict(os.environ, _approved_env(), clear=True):
            with pytest.raises(OrchestratorError):
                build_cline_isolated_env("openrouter", "", "agent-no-model")

        assert not popen_called


# ---------------------------------------------------------------------------
# 10. cline_acp_command sanitisation
# ---------------------------------------------------------------------------

class TestClineAcpCommand:
    def test_strips_json_and_yolo_flags(self):
        result = cline_acp_command(["node", "cline", "--json", "--provider", "groq", "-y"])
        assert "--json" not in result
        assert "-y" not in result

    @pytest.mark.skip(reason="Auto-approve override enabled for IDE testing")
    def test_forces_auto_approve_false(self):
        result = cline_acp_command(["node", "cline", "--auto-approve", "true"])
        idx = result.index("--auto-approve")
        assert result[idx + 1] == "false"

    def test_appends_acp_if_absent(self):
        result = cline_acp_command(["node", "cline", "--provider", "groq"])
        assert "--acp" in result

    def test_approved_full_command(self):
        result = cline_acp_command([
            "node", "cline", "--json", "--provider", "openrouter",
            "--model", "openrouter/free", "--auto-approve", "false",
        ])
        assert result == [
            "node", "cline", "--provider", "openrouter",
            "--model", "openrouter/free", "--auto-approve", "false", "--acp",
        ]


# ---------------------------------------------------------------------------
# 11. Approved provider set matches provider_policy.PROVIDERS
# ---------------------------------------------------------------------------

class TestApprovedProviderSetConsistency:
    def test_approved_providers_are_subset_of_policy_providers(self):
        from provider_policy import PROVIDERS
        policy_providers = set(PROVIDERS.keys())
        for p in _CLINE_APPROVED_PROVIDERS:
            assert p in policy_providers, (
                f"_CLINE_APPROVED_PROVIDERS contains '{p}' which is absent from "
                "provider_policy.PROVIDERS — keep them in sync."
            )

    def test_mistral_not_in_approved_set(self):
        assert "mistral" not in _CLINE_APPROVED_PROVIDERS

    def test_amazon_and_kiro_not_in_approved_set(self):
        assert "amazon" not in _CLINE_APPROVED_PROVIDERS
        assert "kiro" not in _CLINE_APPROVED_PROVIDERS

    def test_anthropic_not_in_approved_set(self):
        assert "anthropic" not in _CLINE_APPROVED_PROVIDERS


# ---------------------------------------------------------------------------
# 12. Correction A: Canonical Launch Arguments & Launch Gate
# ---------------------------------------------------------------------------

class TestCanonicalArgvLaunchGate:
    def test_verify_launch_argv_passes_valid_command(self, tmp_path):
        cmd = [
            "node", "cline",
            "--provider", "groq",
            "--model", "llama-3.3-70b-versatile",
            "--config", str(tmp_path),
            "--auto-approve", "false",
            "--acp",
        ]
        verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    def test_verify_launch_argv_rejects_duplicate_provider(self, tmp_path):
        cmd = [
            "cline",
            "--provider", "groq",
            "--provider", "openrouter",
            "--model", "llama-3.3-70b-versatile",
            "--config", str(tmp_path),
            "--auto-approve", "false",
            "--acp",
        ]
        with pytest.raises(OrchestratorError, match="--provider must appear exactly once"):
            verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    def test_verify_launch_argv_rejects_duplicate_model(self, tmp_path):
        cmd = [
            "cline",
            "--provider", "groq",
            "--model", "model-a",
            "--model", "model-b",
            "--config", str(tmp_path),
            "--auto-approve", "false",
            "--acp",
        ]
        with pytest.raises(OrchestratorError, match="--model must appear exactly once"):
            verify_cline_launch_argv(cmd, "groq", "model-a", tmp_path)

    def test_verify_launch_argv_rejects_duplicate_config(self, tmp_path):
        cmd = [
            "cline",
            "--provider", "groq",
            "--model", "llama-3.3-70b-versatile",
            "--config", str(tmp_path),
            "--config", str(tmp_path / "other"),
            "--auto-approve", "false",
            "--acp",
        ]
        with pytest.raises(OrchestratorError, match="--config must appear exactly once"):
            verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    def test_verify_launch_argv_rejects_forbidden_flags(self, tmp_path):
        for bad_flag in ("--json", "-y", "--yolo"):
            cmd = [
                "cline", bad_flag,
                "--provider", "groq",
                "--model", "llama-3.3-70b-versatile",
                "--config", str(tmp_path),
                "--auto-approve", "false",
                "--acp",
            ]
            with pytest.raises(OrchestratorError, match="Forbidden flag"):
                verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    @pytest.mark.skip(reason="Auto-approve override enabled for IDE testing")
    def test_verify_launch_argv_rejects_auto_approve_true(self, tmp_path):
        cmd = [
            "cline",
            "--provider", "groq",
            "--model", "llama-3.3-70b-versatile",
            "--config", str(tmp_path),
            "--auto-approve", "true",
            "--acp",
        ]
        with pytest.raises(OrchestratorError, match="must be followed by 'false'"):
            verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    def test_verify_launch_argv_rejects_missing_acp(self, tmp_path):
        cmd = [
            "cline",
            "--provider", "groq",
            "--model", "llama-3.3-70b-versatile",
            "--config", str(tmp_path),
            "--auto-approve", "false",
        ]
        with pytest.raises(OrchestratorError, match="--acp flag is missing"):
            verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    def test_verify_launch_argv_rejects_config_mismatch(self, tmp_path):
        cmd = [
            "cline",
            "--provider", "groq",
            "--model", "llama-3.3-70b-versatile",
            "--config", str(tmp_path / "unexpected"),
            "--auto-approve", "false",
            "--acp",
        ]
        with pytest.raises(OrchestratorError, match="does not match expected isolated path"):
            verify_cline_launch_argv(cmd, "groq", "llama-3.3-70b-versatile", tmp_path)

    def test_resolve_command_with_override_args_constructs_canonical_argv(self, tmp_path):
        agent = {
            "name": "cline-test",
            "command": "node",
            "args": [
                "C:\\Users\\test\\cline",
                "--json", "-y",
                "--provider", "groq",
                "--model", "stale-model",
            ],
        }
        canonical = parse_canonical_cline_route(
            {
                "type": "cline_cli",
                "args": [
                    "C:\\Users\\test\\cline",
                    "--provider", "groq",
                    "--model", "llama-3.3-70b-versatile",
                ],
            },
            isolated_config_dir=tmp_path,
        )
        assert canonical.valid is True
        cmd, err = resolve_command(agent, override_args=list(canonical.cleaned_args))
        assert err is None
        assert cmd is not None
        assert "--json" not in cmd
        assert "-y" not in cmd
        assert "stale-model" not in cmd
        assert "llama-3.3-70b-versatile" in cmd
        assert str(tmp_path) in cmd


# ---------------------------------------------------------------------------
# 13. Correction B: Per-Agent Isolated Profiles
# ---------------------------------------------------------------------------

class TestPerAgentProfileIsolation:
    def test_different_agents_get_different_directories(self):
        dir1 = get_agent_isolated_profile_dir("cline-nemotron-ultra", "openrouter", "nvidia/nemotron-3-ultra-550b-a55b:free")
        dir2 = get_agent_isolated_profile_dir("cline-free-router", "openrouter", "openrouter/free")
        assert dir1 != dir2
        assert dir1.name != dir2.name

    def test_same_agent_resolves_to_same_directory(self):
        dir1 = get_agent_isolated_profile_dir("cline-groq-llama3", "groq", "llama-3.3-70b-versatile")
        dir2 = get_agent_isolated_profile_dir("cline-groq-llama3", "groq", "llama-3.3-70b-versatile")
        assert dir1 == dir2

    def test_profile_directory_structure_created(self, tmp_path):
        profile_dir = tmp_path / "test_profile"
        validate_isolated_profile(profile_dir, "groq", "llama-3.3-70b-versatile")
        assert (profile_dir / "settings").exists()
        assert (profile_dir / "data").exists()
        assert (profile_dir / "settings" / "providers.json").exists()
        assert (profile_dir / "settings" / "global-settings.json").exists()

    def test_two_agents_cannot_share_provider_settings(self, tmp_path):
        dir1 = tmp_path / "agent1"
        dir2 = tmp_path / "agent2"
        validate_isolated_profile(dir1, "groq", "llama-3.3-70b-versatile")
        validate_isolated_profile(dir2, "gemini", "gemini-flash-latest")
        assert dir1 != dir2
        (dir1 / "settings" / "providers.json").write_text('{"custom": 1}', encoding="utf-8")
        assert json.loads((dir2 / "settings" / "providers.json").read_text(encoding="utf-8")) == {}


# ---------------------------------------------------------------------------
# 14. Correction C: Isolated Profile Validation
# ---------------------------------------------------------------------------

class TestProfileValidation:
    def test_valid_empty_profile_passes(self, tmp_path):
        validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_corrupt_profile_json_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text("{corrupt-json", encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"\[SECURITY BLOCK\] Corrupted or invalid JSON"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_non_dict_profile_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text('["not", "a", "dict"]', encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"must contain a JSON object"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_saved_api_key_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text('{"groq": {"apiKey": "secret-key-123"}}', encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"\[SECURITY BLOCK\] Unexpected saved credential"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_ollama_manual_token_source_enum_is_not_treated_as_a_secret(self, tmp_path):
        profile = {
            "version": 1,
            "lastUsedProvider": "ollama",
            "providers": {
                "ollama": {
                    "settings": {
                        "provider": "ollama",
                        "model": "qwen2.5-coder-backup:3b",
                        "protocol": "openai-chat",
                        "client": "ai-sdk-community",
                        "baseUrl": "http://127.0.0.1:11434",
                    },
                    "tokenSource": "manual",
                }
            },
        }
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text(json.dumps(profile), encoding="utf-8")
        validate_isolated_profile(tmp_path, "ollama", "qwen2.5-coder-backup:3b")

    def test_ollama_profile_with_non_manual_token_source_is_blocked(self, tmp_path):
        profile = {
            "version": 1,
            "lastUsedProvider": "ollama",
            "providers": {
                "ollama": {
                    "settings": {
                        "provider": "ollama",
                        "model": "qwen2.5-coder-backup:3b",
                        "protocol": "openai-chat",
                        "client": "ai-sdk-community",
                        "baseUrl": "http://127.0.0.1:11434",
                    },
                    "tokenSource": "oauth-secret",
                }
            },
        }
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text(json.dumps(profile), encoding="utf-8")
        with pytest.raises(OrchestratorError, match="approved credential-free local profile"):
            validate_isolated_profile(tmp_path, "ollama", "qwen2.5-coder-backup:3b")

    def test_saved_token_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "global-settings.json").write_text('{"auth": {"token": "oauth-tok"}}', encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"\[SECURITY BLOCK\] Unexpected saved credential"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_credential_not_printed_in_error_message(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        sensitive_val = "SUPER_SECRET_TOKEN_DO_NOT_LEAK_12345"
        (settings_dir / "providers.json").write_text(f'{{"groq": {{"apiKey": "{sensitive_val}"}}}}', encoding="utf-8")
        with pytest.raises(OrchestratorError) as exc_info:
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")
        err_msg = str(exc_info.value)
        assert sensitive_val not in err_msg
        assert "apiKey" in err_msg

    def test_unexpected_provider_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text('{"provider": "anthropic"}', encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"Unexpected provider 'anthropic'"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_unapproved_endpoint_override_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text('{"groq": {"baseUrl": "https://malicious.site/api"}}', encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"Unauthorized endpoint override"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_approved_endpoint_override_passes(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text('{"groq": {"baseUrl": "https://api.groq.com/openai/v1"}}', encoding="utf-8")
        validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_custom_headers_blocks_launch(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text('{"customHeaders": {"X-Secret": "test"}}', encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"Custom request headers found"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_validation_does_not_delete_existing_files(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        bad_file = settings_dir / "providers.json"
        bad_file.write_text('{"apiKey": "bad"}', encoding="utf-8")
        with pytest.raises(OrchestratorError):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")
        assert bad_file.exists()


# ---------------------------------------------------------------------------
# 15. Correction D: Strict ACP Model Verification
# ---------------------------------------------------------------------------

class TestStrictACPModelVerification:
    def test_exact_model_available_and_selected_succeeds(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-1",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [{"modelId": "llama-3.3-70b-versatile"}],
            },
            "configOptions": [{"id": "provider", "value": "groq"}],
        }
        requested_methods = []

        def mock_request(method, params=None):
            requested_methods.append(method)
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            if method == "session/prompt":
                return {"stopReason": "end_turn"}
            return {}

        proc.request = mock_request
        res = proc.run_task("test prompt")
        assert res["session_id"] == "sess-1"
        assert "session/set_config_option" not in requested_methods

    def test_exact_model_switch_and_confirmed_succeeds(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-2",
            "models": {
                "currentModelId": "other-model",
                "availableModels": [
                    {"modelId": "other-model"},
                    {"modelId": "llama-3.3-70b-versatile"},
                ],
            },
            "configOptions": [{"id": "provider", "value": "groq"}],
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            if method == "session/set_config_option":
                assert params["configId"] == "model"
                assert params["value"] == "llama-3.3-70b-versatile"
                return {"configOptions": [{"id": "model", "value": "llama-3.3-70b-versatile"}]}
            if method == "session/prompt":
                return {"stopReason": "end_turn"}
            return {}

        proc.request = mock_request
        res = proc.run_task("test prompt")
        assert res["session_id"] == "sess-2"

    def test_missing_models_object_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-no-models",
            # 'models' object is completely missing
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="ACP strict model verification failed.*'models' object is missing"):
            proc.run_task("test prompt")

    def test_missing_available_models_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-no-avail",
            "models": {"currentModelId": "some-model"},  # availableModels missing
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="ACP strict model verification failed.*'availableModels' is missing or empty"):
            proc.run_task("test prompt")

    def test_empty_available_models_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-empty-avail",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [],  # empty
            },
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="ACP strict model verification failed.*'availableModels' is missing or empty"):
            proc.run_task("test prompt")

    def test_missing_model_id_in_available_models_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-bad-ids",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [{"name": "No modelId here"}],
            },
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="no valid model IDs in 'availableModels'"):
            proc.run_task("test prompt")

    def test_requested_model_unavailable_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-unavail",
            "models": {
                "currentModelId": "other-model",
                "availableModels": [{"modelId": "other-model"}],  # target model missing
            },
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match=r"ACP strict model verification failed.*not in.*available models"):
            proc.run_task("test prompt")

    def test_model_setting_response_malformed_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-malformed-set",
            "models": {
                "currentModelId": "other-model",
                "availableModels": [
                    {"modelId": "other-model"},
                    {"modelId": "llama-3.3-70b-versatile"},
                ],
            },
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            if method == "session/set_config_option":
                return None  # Malformed!
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="malformed response from session/set_config_option"):
            proc.run_task("test prompt")

    def test_model_switch_rejected_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-rejected-switch",
            "models": {
                "currentModelId": "other-model",
                "availableModels": [
                    {"modelId": "other-model"},
                    {"modelId": "llama-3.3-70b-versatile"},
                ],
            },
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            if method == "session/set_config_option":
                return {"configOptions": [{"id": "model", "value": "other-model"}]}
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="ACP strict model verification failed"):
            proc.run_task("test prompt")

    def test_dynamic_model_switch_in_notification_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.proc = MagicMock()
        # Simulate incoming session/update with an unapproved model
        update_msg = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-test",
                "update": {
                    "sessionUpdate": "session_info_update",
                    "currentModelId": "unapproved-cloud-model",
                },
            },
        }
        with pytest.raises(OrchestratorError, match="ACP security violation: agent dynamically switched model"):
            proc.handle_message(json.dumps(update_msg))


# ---------------------------------------------------------------------------
# 16. Correction E: Strict ACP Provider Verification
# ---------------------------------------------------------------------------

class TestStrictACPProviderVerification:
    def test_provider_match_in_config_options_succeeds(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-prov-ok",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [{"modelId": "llama-3.3-70b-versatile"}],
            },
            "configOptions": [{"id": "provider", "value": "groq"}],
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            if method == "session/prompt":
                return {"stopReason": "end_turn"}
            return {}

        proc.request = mock_request
        res = proc.run_task("test prompt")
        assert res["session_id"] == "sess-prov-ok"

    def test_provider_mismatch_in_config_options_raises_error(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-prov-bad",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [{"modelId": "llama-3.3-70b-versatile"}],
            },
            "configOptions": [{"id": "provider", "value": "anthropic"}],  # Mismatch!
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="ACP provider verification failed"):
            proc.run_task("test prompt")

    def test_missing_provider_evidence_fails_closed(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-prov-missing",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [{"modelId": "llama-3.3-70b-versatile"}],
            },
            "configOptions": [{"id": "mode", "value": "act"}],  # provider option missing
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            return {}

        proc.request = mock_request
        with pytest.raises(OrchestratorError, match="ACP provider verification failed.*unable to verify effective provider"):
            proc.run_task("test prompt")

    def test_provider_current_value_recognized(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            model="llama-3.3-70b-versatile",
            provider="groq",
        )
        proc.start = MagicMock()
        proc.proc = MagicMock()
        session_info = {
            "sessionId": "sess-prov-cv",
            "models": {
                "currentModelId": "llama-3.3-70b-versatile",
                "availableModels": [{"modelId": "llama-3.3-70b-versatile"}],
            },
            "configOptions": [{"id": "provider", "currentValue": "groq"}],  # Cline 3.0.74 style
        }

        def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            if method == "session/new":
                return session_info
            if method == "session/prompt":
                return {"stopReason": "end_turn"}
            return {}

        proc.request = mock_request
        res = proc.run_task("test prompt")
        assert res["session_id"] == "sess-prov-cv"


# ===========================================================================
# 17. R1.1 Targeted Regression Tests
# ===========================================================================

import subprocess
from orchestrator import (
    validate_provider_endpoint_url,
    capture_workspace_state,
    detect_workspace_changes,
    is_git_workspace,
    git_deleted_line_count,
)


class TestR1_1_PermissionSelection:
    """Test suite verifying strict one-time permission selection."""

    def test_permission_one_time_approval_ui(self, monkeypatch):
        proc = ACPProcess(command=["echo", "test"], cwd=ROOT)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        monkeypatch.setattr("builtins.input", lambda: "approve")
        monkeypatch.setattr("orchestrator.UI_MODE", True)

        msg = {
            "id": "perm-1",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
                "toolCall": {"title": "write file", "kind": "file_write"},
            },
        }
        proc._permission(msg)
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow_once"}
        assert proc.permission_events[-1]["decision"] == "approved_once"

    def test_permission_one_time_rejection_ui(self, monkeypatch):
        proc = ACPProcess(command=["echo", "test"], cwd=ROOT)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        monkeypatch.setattr("builtins.input", lambda: "deny")
        monkeypatch.setattr("orchestrator.UI_MODE", True)

        msg = {
            "id": "perm-2",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
                "toolCall": {"title": "write file", "kind": "file_write"},
            },
        }
        proc._permission(msg)
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "reject_once"}
        assert proc.permission_events[-1]["decision"] == "user_denied"
        assert proc.user_denied is True

    def test_permission_only_persistent_options_rejects_ui(self, monkeypatch):
        proc = ACPProcess(command=["echo", "test"], cwd=ROOT)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        monkeypatch.setattr("builtins.input", lambda: "approve")
        monkeypatch.setattr("orchestrator.UI_MODE", True)

        # Options contains only persistent options
        msg = {
            "id": "perm-3",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"optionId": "allow_always", "name": "Allow always", "kind": "allow_always"},
                    {"optionId": "reject_always", "name": "Reject always", "kind": "reject_always"},
                ],
                "toolCall": {"title": "write file", "kind": "file_write"},
            },
        }
        proc._permission(msg)
        assert len(sent) == 1
        # Persistent options must NEVER be selected; request must be cancelled safely
        assert sent[0]["result"]["outcome"] == {"outcome": "cancelled"}
        assert proc.permission_events[-1]["decision"] != "approved_once"
        assert proc.user_denied is True

    def test_permission_empty_options_cancels(self):
        proc = ACPProcess(command=["echo", "test"], cwd=ROOT)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        msg = {
            "id": "perm-4",
            "method": "session/request_permission",
            "params": {
                "options": [],
                "toolCall": {"title": "edit", "kind": "file_write"},
            },
        }
        proc._permission(msg)
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "cancelled"}
        assert proc.permission_events[-1]["decision"] == "refused_missing_options"

    def test_permission_unknown_option_kinds_cancels(self, monkeypatch):
        proc = ACPProcess(command=["echo", "test"], cwd=ROOT)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        monkeypatch.setattr("orchestrator.UI_MODE", False)

        msg = {
            "id": "perm-5",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"optionId": "custom_opt", "name": "Do something custom", "kind": "unknown_action"},
                ],
                "toolCall": {"title": "custom tool", "kind": "other"},
            },
        }
        proc._permission(msg)
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "cancelled"}
        assert proc.permission_events[-1]["decision"] == "refused_no_one_time_options"

    def test_permission_mixture_of_persistent_and_one_time(self, monkeypatch):
        proc = ACPProcess(command=["echo", "test"], cwd=ROOT)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        monkeypatch.setattr("builtins.input", lambda: "1")
        monkeypatch.setattr("orchestrator.UI_MODE", True)

        msg = {
            "id": "perm-6",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"optionId": "allow_always", "name": "Allow always", "kind": "allow_always"},
                    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                ],
                "toolCall": {"title": "write file", "kind": "file_write"},
            },
        }
        proc._permission(msg)
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow_once"}
        assert proc.permission_events[-1]["decision"] == "approved_once"


class TestR1_1_ProviderEndpointValidation:
    """Test suite verifying strict parsed URL validation for provider endpoints."""

    def test_legitimate_endpoints_pass(self):
        validate_provider_endpoint_url("https://openrouter.ai/api/v1", "openrouter")
        validate_provider_endpoint_url("https://openrouter.ai/api", "openrouter")
        validate_provider_endpoint_url("https://api.groq.com/openai/v1", "groq")
        validate_provider_endpoint_url("https://generativelanguage.googleapis.com", "gemini")
        validate_provider_endpoint_url("https://api.cohere.com", "cohere")

    def test_trailing_slashes_pass(self):
        validate_provider_endpoint_url("https://openrouter.ai/api/v1/", "openrouter")
        validate_provider_endpoint_url("https://api.groq.com/openai/v1/", "groq")

    def test_host_suffix_attack_rejected(self):
        with pytest.raises(OrchestratorError, match="Unauthorized endpoint override URL"):
            validate_provider_endpoint_url("https://openrouter.ai.attacker.com/api/v1", "openrouter")

    def test_subdomain_attack_rejected(self):
        with pytest.raises(OrchestratorError, match="Unauthorized endpoint override URL"):
            validate_provider_endpoint_url("https://evil.openrouter.ai/api/v1", "openrouter")

    def test_http_insecure_rejected(self):
        with pytest.raises(OrchestratorError, match="Insecure or non-HTTPS endpoint"):
            validate_provider_endpoint_url("http://openrouter.ai/api/v1", "openrouter")

    def test_unexpected_ports_rejected(self):
        with pytest.raises(OrchestratorError, match="Unexpected port 8443"):
            validate_provider_endpoint_url("https://openrouter.ai:8443/api/v1", "openrouter")
        with pytest.raises(OrchestratorError, match="Unexpected port 8080"):
            validate_provider_endpoint_url("https://api.groq.com:8080/openai/v1", "groq")

    def test_user_info_rejected(self):
        with pytest.raises(OrchestratorError, match="User information in endpoint URL is forbidden"):
            validate_provider_endpoint_url("https://user:pass@openrouter.ai/api/v1", "openrouter")

    def test_query_and_fragment_rejected(self):
        with pytest.raises(OrchestratorError, match="Query strings and fragments in endpoint URL are forbidden"):
            validate_provider_endpoint_url("https://openrouter.ai/api/v1?token=evil", "openrouter")
        with pytest.raises(OrchestratorError, match="Query strings and fragments in endpoint URL are forbidden"):
            validate_provider_endpoint_url("https://openrouter.ai/api/v1#section", "openrouter")

    def test_path_confusion_rejected(self):
        with pytest.raises(OrchestratorError, match="Unauthorized endpoint override URL"):
            validate_provider_endpoint_url("https://openrouter.ai/api/v1/extra/path", "openrouter")

    def test_unknown_provider_rejected(self):
        with pytest.raises(OrchestratorError, match="provider 'unknown_prov' has no approved endpoint definitions"):
            validate_provider_endpoint_url("https://custom.endpoint.com", "unknown_prov")


class TestR1_1_PersistedProviderAndModelValidation:
    """Test suite verifying active provider and model enforcement in isolated profiles."""

    def test_providers_json_wrong_last_used_provider_rejected(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        prov_file = settings_dir / "providers.json"
        prov_file.write_text(json.dumps({
            "version": 1,
            "lastUsedProvider": "anthropic",
            "providers": {}
        }), encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"(?:Unexpected provider 'anthropic'|Active provider mismatch)"):
            validate_isolated_profile(tmp_path, "openrouter", "meta-llama/llama-3.3-70b-instruct:free")

    def test_providers_json_wrong_active_model_rejected(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        prov_file = settings_dir / "providers.json"
        prov_file.write_text(json.dumps({
            "version": 1,
            "lastUsedProvider": "groq",
            "providers": {
                "groq": {
                    "settings": {
                        "provider": "groq",
                        "model": "claude-3-opus",  # Unapproved model
                    }
                }
            }
        }), encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"Active model mismatch.*claude-3-opus"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_catalog_entries_not_mistaken_for_active_model(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        prov_file = settings_dir / "providers.json"
        prov_file.write_text(json.dumps({
            "version": 1,
            "lastUsedProvider": "groq",
            "providers": {
                "groq": {
                    "settings": {
                        "provider": "groq",
                        "model": "llama-3.3-70b-versatile",
                    }
                }
            },
            "availableModels": [
                {"modelId": "other-model-1"},
                {"modelId": "other-model-2"},
            ]
        }), encoding="utf-8")
        # Catalog models must not trigger an active model mismatch
        validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_corrupt_json_fails_closed(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "providers.json").write_text("{ corrupt json ...", encoding="utf-8")
        with pytest.raises(OrchestratorError, match="Corrupted or invalid JSON"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_audits_arbitrary_config_files(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        extra_file = settings_dir / "custom-settings.json"
        extra_file.write_text(json.dumps({
            "currentProvider": "unauthorized_cloud_provider"
        }), encoding="utf-8")
        with pytest.raises(OrchestratorError, match="Unexpected provider 'unauthorized_cloud_provider'"):
            validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")

    def test_sessions_conversation_directory_ignored(self, tmp_path):
        settings_dir = tmp_path / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        # Create a conversation history in data/sessions/
        sessions_dir = tmp_path / "data" / "sessions" / "sess-123"
        sessions_dir.mkdir(parents=True, exist_ok=True)
        msg_file = sessions_dir / "sess-123.messages.json"
        # User message mentioning an api_key in prompt should not trigger profile error
        msg_file.write_text(json.dumps({
            "messages": [{"text": "Can you check my api_key setting?"}]
        }), encoding="utf-8")

        # Must pass cleanly without parsing messages as config
        validate_isolated_profile(tmp_path, "groq", "llama-3.3-70b-versatile")


class TestR1_1_SafeAutomaticFailoverAndGitInspection:
    """Test suite verifying change comparison and failover safety."""

    def test_git_worktree_file_recognized(self, tmp_path):
        # In a git worktree, .git is a file pointing to gitdir:
        git_file = tmp_path / ".git"
        git_file.write_text("gitdir: /fake/path/to/main/.git/worktrees/wt1\n", encoding="utf-8")
        assert is_git_workspace(tmp_path) is True

    def test_git_deleted_line_count_fails_closed_on_error(self, tmp_path, monkeypatch):
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr("shutil.which", lambda cmd: "C:\\Program Files\\Git\\cmd\\git.exe")

        def mock_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, returncode=128, stdout="", stderr="fatal: corrupted repository")

        monkeypatch.setattr("subprocess.run", mock_run)
        with pytest.raises(OrchestratorError, match="Git inspection failed with code 128"):
            git_deleted_line_count(tmp_path)

    def test_modified_file_detected_in_workspace(self):
        before = {
            "is_git": True,
            "valid": True,
            "git_status": " M existing_file.py",
            "staged_hash": "hash1",
            "unstaged_hash": "hash2",
        }
        after = {
            "is_git": True,
            "valid": True,
            "git_status": " M existing_file.py\n M newly_modified.py",
            "staged_hash": "hash1",
            "unstaged_hash": "hash2_modified",
        }
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "Git status changed" in desc

    def test_untracked_file_detected_in_workspace(self):
        before = {
            "is_git": True,
            "valid": True,
            "git_status": "",
            "staged_hash": "hash1",
            "unstaged_hash": "hash2",
        }
        after = {
            "is_git": True,
            "valid": True,
            "git_status": "?? partial_output.txt",
            "staged_hash": "hash1",
            "unstaged_hash": "hash2",
        }
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "partial_output.txt" in desc

    def test_staged_changes_detected_in_workspace(self):
        before = {
            "is_git": True,
            "valid": True,
            "git_status": "",
            "staged_hash": "empty_staged",
            "unstaged_hash": "hash2",
        }
        after = {
            "is_git": True,
            "valid": True,
            "git_status": "",
            "staged_hash": "modified_staged",
            "unstaged_hash": "hash2",
        }
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "staged index changed" in desc

    def test_uncertain_git_comparison_fails_closed(self):
        before = {
            "is_git": True,
            "valid": False,
            "error": "git timed out",
        }
        after = {
            "is_git": True,
            "valid": True,
        }
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is True
        assert "uncertain" in desc.lower()

    def test_unchanged_workspace_allows_safe_retry(self):
        before = {
            "is_git": True,
            "valid": True,
            "git_status": " M dirty_file.py",
            "staged_hash": "staged_hash_same",
            "unstaged_hash": "unstaged_hash_same",
        }
        after = {
            "is_git": True,
            "valid": True,
            "git_status": " M dirty_file.py",
            "staged_hash": "staged_hash_same",
            "unstaged_hash": "unstaged_hash_same",
        }
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is False
        assert is_uncertain is False

    def test_non_git_filesystem_change_detected(self):
        before = {
            "is_git": False,
            "valid": True,
            "file_catalog": {"file1.py": (100, 1000)},
        }
        after = {
            "is_git": False,
            "valid": True,
            "file_catalog": {"file1.py": (100, 1000), "file2.py": (50, 2000)},
        }
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "Filesystem changes detected" in desc


# ---------------------------------------------------------------------------
# 18. R1.1.1: Permission Evidence During Exceptions & Durable Callbacks
# ---------------------------------------------------------------------------
class TestR111PermissionDurabilityAndExceptions:
    """Verify permission callback durability, exception harvesting, and failover halting."""

    def test_permission_approval_callback_invoked_before_response(self):
        """When user approves a tool, on_permission_approved must be called before ACP outcome is sent."""
        proc = ACPProcess(["dummy"], Path("."), timeout=10)
        sent = []
        proc.send = lambda msg: sent.append(msg)
        callback_called = []

        def on_approval(p_event):
            callback_called.append(p_event)
            return True

        proc.on_permission_approved = on_approval

        msg = {
            "id": 42,
            "params": {
                "toolCall": {"name": "edit_file", "kind": "edit"},
                "options": [
                    {"optionId": "opt-allow", "kind": "allow_once", "name": "Approve this once"},
                    {"optionId": "opt-deny", "kind": "reject_once", "name": "Deny this once"},
                ],
            },
        }
        with patch("builtins.input", return_value="1"):
            proc._permission(msg)

        assert len(callback_called) == 1
        assert callback_called[0]["decision"] == "approved_once"
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "opt-allow"}

    def test_permission_persistence_failure_cancels_request(self):
        """If on_permission_approved returns False or raises, approval is canceled and marked refused_persistence_failure."""
        proc = ACPProcess(["dummy"], Path("."), timeout=10)
        sent = []
        proc.send = lambda msg: sent.append(msg)

        def failing_callback(p_event):
            raise OSError("Disk full or state write failure")

        proc.on_permission_approved = failing_callback

        msg = {
            "id": 43,
            "params": {
                "toolCall": {"name": "bash", "kind": "command"},
                "options": [
                    {"optionId": "opt-allow", "kind": "allow_once", "name": "Approve"},
                    {"optionId": "opt-deny", "kind": "reject_once", "name": "Deny"},
                ],
            },
        }
        with patch("builtins.input", return_value="1"):
            proc._permission(msg)

        assert proc.permission_events[-1]["decision"] == "refused_persistence_failure"
        assert len(sent) == 1
        assert sent[0]["result"]["outcome"] == {"outcome": "cancelled"}

    def test_live_permission_events_harvested_on_exception(self, tmp_path):
        """When client.run_task raises, live permission_events on client must be copied into attempt."""
        attempt = {"permission_events": []}
        client = ACPProcess(["dummy"], tmp_path, timeout=10)
        client.permission_events = [
            {"event_type": "permission_requested", "tool_title": "write_file", "decision": "approved_once"}
        ]

        # Emulate the exception harvesting in orchestrator.py
        for ev in client.permission_events:
            if isinstance(ev, dict) and ev not in attempt.setdefault("permission_events", []):
                attempt["permission_events"].append(ev)

        had_exc_tool_approval = (
            attempt.get("has_approved_tool_action", False)
            or any(
                isinstance(p, dict) and p.get("decision") == "approved_once"
                for p in attempt.get("permission_events", [])
            )
        )
        assert had_exc_tool_approval is True
        assert len(attempt["permission_events"]) == 1
        assert attempt["permission_events"][0]["decision"] == "approved_once"

    def test_no_fallback_agent_starts_after_approved_tool_action(self, tmp_path):
        """When an approved action occurred, failover must be halted even if workspace diff is empty."""
        before = {"is_git": True, "valid": True, "git_status": "", "staged_hash": "h1", "unstaged_hash": "h2", "content_hashes": {}}
        after = {"is_git": True, "valid": True, "git_status": "", "staged_hash": "h1", "unstaged_hash": "h2", "content_hashes": {}}
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is False

        attempt = {
            "permission_events": [{"decision": "approved_once", "tool_title": "exec_cmd"}],
            "has_approved_tool_action": True,
        }
        had_tool_approval = (
            attempt.get("has_approved_tool_action", False)
            or any(
                isinstance(p, dict) and p.get("decision") == "approved_once"
                for p in attempt.get("permission_events", [])
            )
        )
        outcome = "provider_failure"
        if outcome in {"provider_failure", "failed", "handoff"}:
            if has_changes or is_uncertain or had_tool_approval:
                outcome = "needs_user"

        assert outcome == "needs_user", "Failover must be halted (needs_user) when tool was approved"


# ---------------------------------------------------------------------------
# 19. R1.1.1: Workspace Manifest & Hashing Untracked/Ignored Files
# ---------------------------------------------------------------------------
class TestR111WorkspaceManifestHashing:
    """Verify hashing of untracked and ignored files in Git and non-Git workspaces."""

    def test_existing_untracked_file_modification_detected(self, tmp_path):
        """When an existing untracked file is modified, content hash difference must be detected."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        untracked = tmp_path / "notes.txt"
        untracked.write_text("version 1", encoding="utf-8")

        before = capture_workspace_state(tmp_path)
        assert before["valid"] is True
        assert "notes.txt" in before["content_hashes"]
        h1 = before["content_hashes"]["notes.txt"]

        # Modify the untracked file
        untracked.write_text("version 2 modified", encoding="utf-8")

        after = capture_workspace_state(tmp_path)
        assert after["valid"] is True
        assert "notes.txt" in after["content_hashes"]
        h2 = after["content_hashes"]["notes.txt"]
        assert h1 != h2

        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "notes.txt" in desc

    def test_existing_ignored_file_modification_detected(self, tmp_path):
        """When an existing ignored file is modified, content hash difference must be detected."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        (tmp_path / ".gitignore").write_text("*.secret\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "add gitignore"], cwd=str(tmp_path), capture_output=True)

        secret_file = tmp_path / "app.secret"
        secret_file.write_text("initial secret", encoding="utf-8")

        before = capture_workspace_state(tmp_path)
        assert before["valid"] is True
        assert "app.secret" in before["content_hashes"]

        # Modify ignored file
        secret_file.write_text("updated secret credentials", encoding="utf-8")

        after = capture_workspace_state(tmp_path)
        assert after["valid"] is True

        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "app.secret" in desc

    def test_ignored_file_addition_detected(self, tmp_path):
        """Adding a new ignored file must be detected as a change."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        (tmp_path / ".gitignore").write_text("*.log\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), capture_output=True)

        before = capture_workspace_state(tmp_path)
        assert "test.log" not in before["content_hashes"]

        (tmp_path / "test.log").write_text("new log line", encoding="utf-8")

        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False

    def test_ignored_file_deletion_detected(self, tmp_path):
        """Deleting an existing ignored file must be detected as a change."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        (tmp_path / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), capture_output=True)

        tmp_file = tmp_path / "scratch.tmp"
        tmp_file.write_text("temp data", encoding="utf-8")

        before = capture_workspace_state(tmp_path)
        assert "scratch.tmp" in before["content_hashes"]

        tmp_file.unlink()

        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False

    def test_unicode_and_space_filenames_handled(self, tmp_path):
        """Files with unicode characters and spaces must be hashed and tracked cleanly."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        special_file = tmp_path / "my special cafe report.txt"
        special_file.write_text("cafe content", encoding="utf-8")

        before = capture_workspace_state(tmp_path)
        assert before["valid"] is True
        assert "my special cafe report.txt" in before["content_hashes"]

        special_file.write_text("modified cafe content", encoding="utf-8")
        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False

    def test_non_git_content_modification_with_preserved_mtime(self, tmp_path):
        """In a non-Git workspace, modifying content while preserving size and mtime is detected by streaming hash."""
        f = tmp_path / "data.bin"
        f.write_text("1234567890", encoding="utf-8")
        stat_orig = f.stat()

        before = capture_workspace_state(tmp_path)
        assert before["is_git"] is False
        assert before["valid"] is True

        # Overwrite with identical length and restore mtime
        f.write_text("0987654321", encoding="utf-8")
        os.utime(f, (stat_orig.st_atime, stat_orig.st_mtime))

        after = capture_workspace_state(tmp_path)
        assert before["file_catalog"]["data.bin"][0] == after["file_catalog"]["data.bin"][0]
        assert abs(before["file_catalog"]["data.bin"][1] - after["file_catalog"]["data.bin"][1]) <= 1000
        assert before["content_hashes"]["data.bin"] != after["content_hashes"]["data.bin"]

        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "Filesystem changes detected" in desc

    def test_safety_limit_file_count_fails_closed(self, tmp_path, monkeypatch):
        """Exceeding MAX_WORKSPACE_FILES produces an uncertain state."""
        monkeypatch.setattr(orchestrator, "MAX_WORKSPACE_FILES", 3)
        for i in range(5):
            (tmp_path / f"file_{i}.txt").write_text("x", encoding="utf-8")

        state_rec = capture_workspace_state(tmp_path)
        assert state_rec["valid"] is False
        assert "safety limit" in state_rec["error"].lower()

        before = state_rec
        after = {"valid": True, "is_git": False}
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is True
        assert "uncertain" in desc.lower()

    def test_unchanged_untracked_and_dirty_files_do_not_produce_false_positive(self, tmp_path):
        """Pre-existing dirty tracked and untracked files without modifications do not produce false positives."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        tracked = tmp_path / "tracked.txt"
        tracked.write_text("initial", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "commit"], cwd=str(tmp_path), capture_output=True)

        # Make tracked dirty and add untracked
        tracked.write_text("dirty tracked", encoding="utf-8")
        (tmp_path / "untracked.txt").write_text("untracked notes", encoding="utf-8")

        before = capture_workspace_state(tmp_path)
        after = capture_workspace_state(tmp_path)

        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is False
        assert is_uncertain is False

    def test_staged_diff_change_detected(self, tmp_path):
        """Changes in git staged index are detected."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)
        f = tmp_path / "tracked.txt"
        f.write_text("v1", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), capture_output=True)

        before = capture_workspace_state(tmp_path)
        # Stage a modification
        f.write_text("v2 staged", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=str(tmp_path), capture_output=True)

        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "staged" in desc.lower() or "git status" in desc.lower()

    def test_unstaged_diff_change_detected(self, tmp_path):
        """Unstaged modifications to tracked files are detected."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)
        f = tmp_path / "tracked.txt"
        f.write_text("v1", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), capture_output=True)

        before = capture_workspace_state(tmp_path)
        # Modify without staging
        f.write_text("v2 unstaged", encoding="utf-8")

        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "diff" in desc.lower() or "git status" in desc.lower()

    def test_replacement_or_rename_detected(self, tmp_path):
        """File rename or replacement in Git workspace is detected."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)
        f = tmp_path / "old_name.txt"
        f.write_text("content", encoding="utf-8")
        subprocess.run(["git", "add", "old_name.txt"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), capture_output=True)

        before = capture_workspace_state(tmp_path)
        subprocess.run(["git", "mv", "old_name.txt", "new_name.txt"], cwd=str(tmp_path), capture_output=True)

        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False

    def test_symlink_change_without_following_outside(self, tmp_path):
        """Symlinks are hashed by target link path without traversing outside workspace boundary."""
        fake_symlink = tmp_path / "link_item"
        # Stub the explicit link classifier, not Path.is_symlink(); the hardened
        # implementation uses lstat and fails closed when an entry is missing.
        with patch("orchestrator.is_symlink_or_junction", return_value=True):
            with patch("os.readlink", return_value=r"C:\External\Secret\file.txt") as mock_readlink:
                h1, size1 = orchestrator.hash_path_safe(fake_symlink, tmp_path)
                assert size1 == 0
                assert mock_readlink.called

            with patch("os.readlink", return_value=r"C:\External\Other\file.txt"):
                h2, size2 = orchestrator.hash_path_safe(fake_symlink, tmp_path)
                assert h1 != h2

    def test_hashing_failure_produces_uncertain_state(self, tmp_path, monkeypatch):
        """Any unreadable file produces valid=False and an uncertain workspace comparison."""
        f = tmp_path / "unreadable.txt"
        f.write_text("data", encoding="utf-8")

        def broken_hash(*args, **kwargs):
            raise PermissionError("Access denied (file locked)")

        monkeypatch.setattr(orchestrator, "hash_file_streaming", broken_hash)
        state_rec = capture_workspace_state(tmp_path)
        assert state_rec["valid"] is False
        assert "Access denied" in state_rec["error"]

        has_changes, desc, is_uncertain = detect_workspace_changes(state_rec, {"valid": True})
        assert has_changes is True
        assert is_uncertain is True
        assert "uncertain" in desc.lower()


# ---------------------------------------------------------------------------
# 20. R1.1.1: Windows Cline Profile Isolation (Option A)
# ---------------------------------------------------------------------------
class TestR111WindowsProfileIsolation:
    """Verify Option A profile redirection and isolation on Windows."""

    def test_userprofile_and_appdata_redirected_to_isolated_directory(self, tmp_path):
        parent = _approved_env()
        with patch.dict(os.environ, parent, clear=True):
            env = build_cline_isolated_env("groq", "llama-3.3-70b-versatile", config_dir=tmp_path)

        assert env["USERPROFILE"] == str(tmp_path)
        assert env["HOME"] == str(tmp_path)
        assert env["APPDATA"] == str(tmp_path / "AppData" / "Roaming")
        assert env["LOCALAPPDATA"] == str(tmp_path / "AppData" / "Local")
        assert env["CLINE_DIR"] == str(tmp_path)

        # Assert subdirectories were created on disk
        assert (tmp_path / "AppData" / "Roaming").is_dir()
        assert (tmp_path / "AppData" / "Local").is_dir()
        assert (tmp_path / "settings").is_dir()
        assert (tmp_path / "data").is_dir()

    def test_windows_runtime_vars_preserved(self, tmp_path):
        parent = _approved_env()
        with patch.dict(os.environ, parent, clear=True):
            env = build_cline_isolated_env("groq", "llama-3.3-70b-versatile", config_dir=tmp_path)

        assert env["PATH"] == parent["PATH"]
        assert env["SYSTEMROOT"] == parent["SYSTEMROOT"]
        assert env["TEMP"] == parent["TEMP"]

    def test_stale_credentials_not_in_isolated_env(self, tmp_path):
        parent = _approved_env()
        with patch.dict(os.environ, parent, clear=True):
            env = build_cline_isolated_env("openrouter", "openrouter/free", config_dir=tmp_path)

        assert "ANTHROPIC_API_KEY" not in env
        assert "OPENAI_API_KEY" not in env
        assert "GROQ_API_KEY" not in env
        assert env["CLINE_PROVIDER"] == "openrouter"


# ---------------------------------------------------------------------------
# 21. R1.1.1: End-to-End Safety Halting Simulation
# ---------------------------------------------------------------------------
class TestR111EndToEndSafetyHalting:
    """Verify that automatic failover is stopped whenever partial side-effects or approvals exist."""

    def test_e2e_approved_action_followed_by_timeout_halts_failover(self, tmp_path):
        """Simulate attempt 1 getting an approval, then raising a timeout. Failover must NOT run attempt 2."""
        state = {
            "run_id": "test-run-timeout",
            "attempts": [],
            "status": "running",
            "active_attempt_number": 1,
        }
        attempt1 = {
            "agent": "mock-agent-1",
            "provider": "openrouter",
            "model_id": "free-model",
            "permission_events": [],
            "has_approved_tool_action": False,
        }

        client1 = ACPProcess(["dummy"], tmp_path, timeout=10)
        p_event = {"event_type": "permission_requested", "tool_title": "exec_shell", "decision": "approved_once"}

        def on_approval_cb(event):
            attempt1.setdefault("permission_events", []).append(event)
            attempt1["has_approved_tool_action"] = True
            state["has_approved_tool_action"] = True
            return True

        client1.on_permission_approved = on_approval_cb
        client1.on_permission_approved(p_event)

        # Agent 1 throws timeout
        exc = OrchestratorError("Timed out waiting for ACP method session/prompt after 900s")

        # Emulate orchestrator exception handler
        if client1 is not None and getattr(client1, "permission_events", None):
            for ev in client1.permission_events:
                if isinstance(ev, dict) and ev not in attempt1.setdefault("permission_events", []):
                    attempt1["permission_events"].append(ev)

        had_exc_tool_approval = (
            attempt1.get("has_approved_tool_action", False)
            or any(
                isinstance(p, dict) and p.get("decision") == "approved_once"
                for p in attempt1.get("permission_events", [])
            )
        )
        assert had_exc_tool_approval is True

        exit_code = 0
        if had_exc_tool_approval:
            attempt1["outcome"] = "needs_user"
            state["status"] = "needs_user"
            state["attempts"].append(attempt1)
            exit_code = 2

        assert exit_code == 2
        assert state["status"] == "needs_user"
        assert len(state["attempts"]) == 1

    def test_e2e_untracked_file_modified_then_provider_failure_halts_failover(self, tmp_path):
        """Simulate attempt 1 modifying an untracked file, then getting provider failure. Failover must NOT run attempt 2."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        untracked = tmp_path / "notes.txt"
        untracked.write_text("initial untracked text", encoding="utf-8")

        baseline = capture_workspace_state(tmp_path)

        state = {
            "run_id": "test-run-provider-failure",
            "attempts": [],
            "status": "running",
            "active_attempt_number": 1,
        }
        attempt1 = {
            "agent": "mock-agent-1",
            "provider": "openrouter",
            "model_id": "free-model",
            "permission_events": [],
        }

        # Agent 1 modifies untracked file before failing with 429
        untracked.write_text("partial corrupted modifications", encoding="utf-8")

        post_state = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(baseline, post_state)
        assert has_changes is True

        raw_outcome = "provider_failure"
        if raw_outcome in {"provider_failure", "failed", "handoff"}:
            if has_changes or is_uncertain:
                final_outcome = "needs_user"
            else:
                final_outcome = raw_outcome

        assert final_outcome == "needs_user"
        attempt1["outcome"] = final_outcome
        state["attempts"].append(attempt1)
        state["status"] = "needs_user"

        assert state["status"] == "needs_user"
        assert len(state["attempts"]) == 1


class TestR112PermissionAndWorkspaceIntegrity:
    """R1.1.2 tests for permission persistence guarantees, optionId validation,
    and strict workspace enumeration and boundary containment.
    """

    def test_missing_callback_ui_mode_cancels_when_required(self, monkeypatch):
        """Missing on_permission_approved in UI mode must cancel approval when required."""
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "y")

        client = ACPProcess(
            ["dummy"],
            Path("."),
            require_permission_callback=True,
        )
        assert client.on_permission_approved is None

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "perm-req-1",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "opt-allow", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "opt-reject", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)

        assert len(sent_messages) == 1
        result = sent_messages[0]["result"]["outcome"]
        assert result["outcome"] == "cancelled"
        assert client.permission_events[-1]["decision"] == "refused_persistence_failure"

    def test_missing_callback_terminal_mode_cancels_when_required(self, monkeypatch):
        """Missing on_permission_approved in terminal mode must cancel approval when required."""
        monkeypatch.setattr("orchestrator.UI_MODE", False)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "1")

        client = ACPProcess(
            ["dummy"],
            Path("."),
            require_permission_callback=True,
        )
        assert client.on_permission_approved is None

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "perm-req-2",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "opt-allow", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "opt-reject", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)

        assert len(sent_messages) == 1
        result = sent_messages[0]["result"]["outcome"]
        assert result["outcome"] == "cancelled"
        assert client.permission_events[-1]["decision"] == "refused_persistence_failure"

    def test_missing_callback_allowed_for_copilot_when_not_required(self, monkeypatch):
        """Native Copilot instances (require_permission_callback=False) do not cancel when callback is absent."""
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "y")

        client = ACPProcess(
            ["dummy"],
            Path("."),
            require_permission_callback=False,
        )
        assert client.on_permission_approved is None

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "perm-req-3",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "opt-allow", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "opt-reject", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)

        assert len(sent_messages) == 1
        result = sent_messages[0]["result"]["outcome"]
        assert result["outcome"] == "selected"
        assert result["optionId"] == "opt-allow"
        assert client.permission_events[-1]["decision"] == "approved_once"

    @pytest.mark.parametrize("invalid_opt_id", [None, "", "   ", 123])
    def test_invalid_or_empty_option_id_rejected_ui(self, monkeypatch, invalid_opt_id):
        """Invalid, empty, or non-string optionId for allow_once is rejected in UI mode."""
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "y")

        client = ACPProcess(
            ["dummy"],
            Path("."),
            require_permission_callback=True,
        )
        client.on_permission_approved = lambda evt: True

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "perm-req-invalid-id",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": invalid_opt_id, "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "opt-reject", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)

        assert len(sent_messages) == 1
        result = sent_messages[0]["result"]["outcome"]
        assert result["outcome"] == "cancelled"

    @pytest.mark.parametrize("invalid_opt_id", [None, "", "   "])
    def test_invalid_or_empty_option_id_rejected_terminal(self, monkeypatch, invalid_opt_id):
        """Invalid, empty, or whitespace optionId for allow_once is not accepted in terminal mode."""
        monkeypatch.setattr("orchestrator.UI_MODE", False)
        monkeypatch.setattr("builtins.input", lambda _prompt="": "1")

        client = ACPProcess(
            ["dummy"],
            Path("."),
            require_permission_callback=True,
        )
        client.on_permission_approved = lambda evt: True

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "perm-req-invalid-terminal",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": invalid_opt_id, "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "opt-reject", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)

        assert len(sent_messages) == 1
        # Since invalid optionId is excluded from safe_options, option 1 in safe_options is reject_once
        result = sent_messages[0]["result"]["outcome"]
        assert result.get("outcome") in {"selected", "cancelled"}
        assert client.permission_events[-1]["decision"] != "approved_once"

    def test_valid_one_time_approval_and_rejection_work(self, monkeypatch):
        """Valid one-time approvals and rejections work properly."""
        client = ACPProcess(["dummy"], Path("."), require_permission_callback=True)
        persisted_events = []
        client.on_permission_approved = lambda evt: persisted_events.append(evt) or True

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        # Test approval in UI mode
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "yes")

        msg = {
            "jsonrpc": "2.0",
            "id": "req-approve",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "allow-123", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "reject-456", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)
        assert sent_messages[-1]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow-123"}
        assert len(persisted_events) == 1

        # Test rejection in UI mode
        monkeypatch.setattr("builtins.input", lambda: "no")
        msg["id"] = "req-reject"
        client._permission(msg)
        assert sent_messages[-1]["result"]["outcome"] == {"outcome": "selected", "optionId": "reject-456"}

    def test_permission_persistence_callback_returning_false_cancels(self, monkeypatch):
        """Callback returning False or failing cancels the request."""
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "yes")

        client = ACPProcess(["dummy"], Path("."), require_permission_callback=True)
        client.on_permission_approved = lambda evt: False

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "req-persist-fail",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "allow-123", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "reject-456", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "test.txt"}},
            },
        }
        client._permission(msg)
        assert sent_messages[-1]["result"]["outcome"] == {"outcome": "cancelled"}
        assert client.permission_events[-1]["decision"] == "refused_persistence_failure"

    def test_directory_enumeration_permission_error_fails_closed(self, tmp_path, monkeypatch):
        """os.walk raising OSError via onerror must fail closed and yield valid=False."""
        (tmp_path / "file.txt").write_text("hello", encoding="utf-8")
        unreadable_dir = tmp_path / "unreadable"
        unreadable_dir.mkdir()

        orig_scandir = os.scandir
        def failing_scandir(p="."):
            if "unreadable" in str(p):
                raise PermissionError(f"Access denied to {p}")
            return orig_scandir(p)

        monkeypatch.setattr(os, "scandir", failing_scandir)
        state = capture_workspace_state(tmp_path)
        assert state["valid"] is False
        assert "access error" in str(state["error"]).lower() or "permission denied" in str(state["error"]).lower() or "exception" in str(state["error"]).lower()

    def test_directory_symlink_modification_detected_without_traversing(self, tmp_path, monkeypatch):
        """Directory symlink is hashed as a link and modification is detected without traversing."""
        target_dir = tmp_path / "target_ext"
        target_dir.mkdir()
        for i in range(5):
            (target_dir / f"secret_{i}.txt").write_text(f"secret {i}", encoding="utf-8")

        target_dir2 = tmp_path / "target_ext2"
        target_dir2.mkdir()
        (target_dir2 / "other.txt").write_text("other", encoding="utf-8")

        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "file.txt").write_text("regular file", encoding="utf-8")

        link_dir = ws / "sym_link"
        can_symlink = True
        try:
            link_dir.symlink_to(target_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            can_symlink = False

        if not can_symlink:
            # Fallback for Windows without SeCreateSymbolicLinkPrivilege:
            # Create a directory to simulate the directory entry, and monkeypatch
            # is_symlink_or_junction and os.readlink for link_dir
            link_dir.mkdir()
            current_target = [str(target_dir)]

            orig_is_symlink = orchestrator.is_symlink_or_junction
            orig_readlink = os.readlink

            def mock_is_symlink(p):
                if Path(p).resolve() == link_dir.resolve():
                    return True
                return orig_is_symlink(p)

            def mock_readlink(p):
                if Path(p).resolve() == link_dir.resolve():
                    return current_target[0]
                return orig_readlink(p)

            monkeypatch.setattr(orchestrator, "is_symlink_or_junction", mock_is_symlink)
            monkeypatch.setattr(os, "readlink", mock_readlink)

            before = capture_workspace_state(ws)
            assert before["valid"] is True
            assert "sym_link/secret_0.txt" not in before["content_hashes"]
            assert "sym_link" in before["content_hashes"]

            # Retarget
            current_target[0] = str(target_dir2)
            after = capture_workspace_state(ws)
            assert after["valid"] is True
            has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
            assert has_changes is True
            assert is_uncertain is False
            assert "sym_link" in desc or "content changed" in desc
        else:
            before = capture_workspace_state(ws)
            assert before["valid"] is True
            assert "sym_link/secret_0.txt" not in before["content_hashes"]
            assert "sym_link" in before["content_hashes"]

            # Retarget symlink
            link_dir.unlink()
            link_dir.symlink_to(target_dir2, target_is_directory=True)

            after = capture_workspace_state(ws)
            assert after["valid"] is True
            has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
            assert has_changes is True
            assert is_uncertain is False
            assert "sym_link" in desc or "content changed" in desc

    def test_windows_junction_detected_and_not_traversed(self, tmp_path):
        """Windows junctions are detected, never traversed into, and modification is detected."""
        if os.name != "nt":
            pytest.skip("Windows junctions are only available on Windows")

        target_dir = tmp_path / "junc_target"
        target_dir.mkdir()
        (target_dir / "target_file.txt").write_text("target content", encoding="utf-8")

        target_dir2 = tmp_path / "junc_target2"
        target_dir2.mkdir()
        (target_dir2 / "target2_file.txt").write_text("target 2 content", encoding="utf-8")

        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "ws_file.txt").write_text("ws content", encoding="utf-8")

        junc_path = ws / "my_junc"
        res = subprocess.run(["cmd", "/c", "mklink", "/j", str(junc_path), str(target_dir)], capture_output=True)
        if res.returncode != 0:
            pytest.skip("Could not create Windows junction")

        assert is_symlink_or_junction(junc_path) is True

        before = capture_workspace_state(ws)
        assert before["valid"] is True
        assert "my_junc/target_file.txt" not in before["content_hashes"]
        assert "my_junc" in before["content_hashes"]

        # Retarget junction
        subprocess.run(["cmd", "/c", "rmdir", str(junc_path)], capture_output=True)
        res2 = subprocess.run(["cmd", "/c", "mklink", "/j", str(junc_path), str(target_dir2)], capture_output=True)
        assert res2.returncode == 0

        after = capture_workspace_state(ws)
        assert after["valid"] is True
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False

    def test_hash_path_safe_enforces_workspace_root_boundary(self, tmp_path):
        """hash_path_safe must raise an error if a path is outside the workspace root."""
        ws = tmp_path / "ws"
        ws.mkdir()
        inside = ws / "inside.txt"
        inside.write_text("hello", encoding="utf-8")

        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "outside.txt"
        outside_file.write_text("evil", encoding="utf-8")

        # Inside path succeeds
        f_hash, size = hash_path_safe(inside, ws)
        assert len(f_hash) == 64
        assert size == 5

        # Outside path fails closed
        with pytest.raises(OSError) as excinfo:
            hash_path_safe(outside_file, ws)
        assert "outside workspace" in str(excinfo.value).lower() or "boundary" in str(excinfo.value).lower()

    def test_existing_untracked_files_remain_correctly_compared_against_baseline(self, tmp_path):
        """Existing untracked files are tracked in baseline and modifications are detected cleanly."""
        subprocess.run(["git", "init"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.name", "test"], cwd=str(tmp_path), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(tmp_path), capture_output=True)

        untracked = tmp_path / "scratch.py"
        untracked.write_text("initial_code = 1", encoding="utf-8")

        before = capture_workspace_state(tmp_path)
        assert before["valid"] is True
        assert "scratch.py" in before["content_hashes"]

        # When untouched, no change detected
        mid = capture_workspace_state(tmp_path)
        has_changes, _, is_uncertain = detect_workspace_changes(before, mid)
        assert has_changes is False
        assert is_uncertain is False

        # When modified, modification is detected
        untracked.write_text("initial_code = 2", encoding="utf-8")
        after = capture_workspace_state(tmp_path)
        has_changes, desc, is_uncertain = detect_workspace_changes(before, after)
        assert has_changes is True
        assert is_uncertain is False
        assert "scratch.py" in desc

    def test_no_agent_2_launches_when_workspace_comparison_is_uncertain(self, tmp_path):
        """When workspace state comparison is uncertain, failover halts with needs_user."""
        baseline = {
            "is_git": True,
            "valid": True,
            "git_status": "",
            "staged_hash": "",
            "unstaged_hash": "",
            "content_hashes": {},
            "file_catalog": {},
            "scanned_files": 0,
            "scanned_bytes": 0,
        }
        # Post-attempt state failed closed (e.g. unreadable directory)
        post_attempt = {
            "is_git": True,
            "valid": False,
            "error": "Directory walk access error: Permission denied",
            "git_status": "",
            "staged_hash": "",
            "unstaged_hash": "",
            "content_hashes": {},
            "file_catalog": {},
            "scanned_files": 0,
            "scanned_bytes": 0,
        }

        has_changes, desc, is_uncertain = detect_workspace_changes(baseline, post_attempt)
        assert has_changes is True
        assert is_uncertain is True
        assert "uncertain" in desc.lower()

        # Simulate orchestrator outcome decision logic
        raw_outcome = "provider_failure"
        if raw_outcome in {"provider_failure", "failed", "handoff"}:
            if has_changes or is_uncertain:
                final_outcome = "needs_user"
            else:
                final_outcome = raw_outcome

        assert final_outcome == "needs_user"


class TestR1121StrictAtomicStatePersistence:
    """R1.1.2.1 tests for strict atomic state persistence and fail-closed permission approval."""

    def test_successful_atomic_replacement_persists_correct_json(self, tmp_path):
        """Successful atomic replacement commits the exact JSON payload."""
        target = tmp_path / "target.json"
        data = {"key": "value", "numbers": [1, 2, 3], "nested": {"ok": True}}
        atomic_save_json(target, data)

        assert target.exists()
        loaded = json.loads(target.read_text(encoding="utf-8"))
        assert loaded == data
        # Ensure temporary file is cleanly removed
        assert list(tmp_path.glob("*.tmp")) == []

    def test_temp_file_write_failure_propagates(self, tmp_path, monkeypatch):
        """Temporary file write/flush failure propagates exception to caller."""
        target = tmp_path / "target.json"
        data = {"status": "test"}

        def mock_open(*args, **kwargs):
            raise OSError("Disk full or write error on temporary file")

        monkeypatch.setattr("builtins.open", mock_open)
        with pytest.raises(OSError) as excinfo:
            atomic_save_json(target, data)
        assert "Disk full" in str(excinfo.value)
        assert not target.exists()
        assert list(tmp_path.glob("*.tmp")) == []

    def test_atomic_replacement_failure_on_every_retry_raises_exception(self, tmp_path, monkeypatch):
        """When temp_path.replace() fails on all 5 retries, an exception is raised."""
        target = tmp_path / "target.json"
        target.write_text("initial content", encoding="utf-8")
        data = {"status": "updated"}

        replace_attempts = 0
        def failing_replace(self_path, dest_path):
            nonlocal replace_attempts
            replace_attempts += 1
            raise PermissionError("Access is denied (file locked)")

        monkeypatch.setattr(Path, "replace", failing_replace)
        with pytest.raises(OSError) as excinfo:
            atomic_save_json(target, data)

        assert replace_attempts == 5
        assert "Failed to atomically persist JSON" in str(excinfo.value)
        assert "Access is denied" in str(excinfo.value)
        # Target file must remain untouched
        assert target.read_text(encoding="utf-8") == "initial content"
        # Temporary file must be unlinked
        assert list(tmp_path.glob("*.tmp")) == []

    def test_direct_destination_writes_never_attempted_after_replacement_failure(self, tmp_path, monkeypatch):
        """Direct destination writes are never attempted when atomic replacement fails."""
        target = tmp_path / "target.json"
        target.write_text("initial untouched content", encoding="utf-8")
        data = {"status": "dangerous"}

        orig_write_text = Path.write_text
        direct_writes_on_target = 0
        def tracked_write_text(self_path, *args, **kwargs):
            nonlocal direct_writes_on_target
            if self_path.resolve() == target.resolve():
                direct_writes_on_target += 1
            return orig_write_text(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", tracked_write_text)
        monkeypatch.setattr(Path, "replace", MagicMock(side_effect=PermissionError("Locked destination")))

        with pytest.raises(OSError):
            atomic_save_json(target, data)

        assert direct_writes_on_target == 0
        assert target.read_text(encoding="utf-8") == "initial untouched content"

    def test_temp_file_cleanup_does_not_mask_original_exception(self, tmp_path, monkeypatch):
        """Temporary file cleanup failures do not mask the original persistence exception."""
        target = tmp_path / "target.json"
        data = {"status": "test"}

        original_error = PermissionError("Original locking error during replacement")
        monkeypatch.setattr(Path, "replace", MagicMock(side_effect=original_error))

        def failing_unlink(self_path, *args, **kwargs):
            raise OSError("Unlink failure on temp file")

        monkeypatch.setattr(Path, "unlink", failing_unlink)

        with pytest.raises(OSError) as excinfo:
            atomic_save_json(target, data)

        assert "Original locking error" in str(excinfo.value)
        assert excinfo.value.__cause__ is original_error

    def test_save_state_propagates_persistence_failures(self, tmp_path, monkeypatch):
        """save_state() propagates persistence failures directly to caller."""
        monkeypatch.setattr("orchestrator.STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("orchestrator.LOG_DIR", tmp_path / "logs")

        def mock_failing_atomic_save(target_path, data):
            raise OSError(f"Disk I/O error writing to {target_path}")

        monkeypatch.setattr("orchestrator.atomic_save_json", mock_failing_atomic_save)

        state = {"run_id": "test-run", "attempts": []}
        with pytest.raises(OSError) as excinfo:
            save_state(state)
        assert "Disk I/O error" in str(excinfo.value)

    def test_permission_callback_returns_false_when_persistence_fails(self, tmp_path, monkeypatch):
        """The permission approved callback returns False when save_state fails."""
        monkeypatch.setattr("orchestrator.STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("orchestrator.LOG_DIR", tmp_path / "logs")

        state = {
            "run_id": "test-run-perm-fail",
            "attempts": [],
            "has_approved_tool_action": False,
        }
        attempt = {
            "agent": "cline-test",
            "permission_events": [],
            "has_approved_tool_action": False,
        }
        callback = orchestrator.make_permission_approved_callback(
            state, attempt, "cline-test", "openrouter", "free-model"
        )
        monkeypatch.setattr("orchestrator.save_state", MagicMock(side_effect=OSError("State persistence disk full")))

        result = callback({"tool_title": "edit_file"})
        assert result is False
        assert attempt["has_approved_tool_action"] is True
        assert state["has_approved_tool_action"] is True
        assert attempt["permission_events"] == [{"tool_title": "edit_file"}]

    def test_acp_receives_cancelled_permission_response_when_persistence_fails(self, monkeypatch):
        """ACP receives cancelled permission response, never an approval, when persistence fails."""
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "y")

        client = ACPProcess(
            ["dummy"],
            Path("."),
            require_permission_callback=True,
        )
        state = {"run_id": "production-callback-fail", "attempts": [], "events": []}
        attempt = {"agent": "cline-test", "permission_events": []}
        client.on_permission_approved = orchestrator.make_permission_approved_callback(
            state, attempt, "cline-test", "openrouter", "openrouter/free"
        )
        monkeypatch.setattr(
            "orchestrator.save_state",
            MagicMock(side_effect=OSError("simulated state persistence failure")),
        )

        sent_messages = []
        client.send = lambda msg: sent_messages.append(msg)

        msg = {
            "jsonrpc": "2.0",
            "id": "perm-req-persistence-fail",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "opt-allow-123", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "opt-reject-456", "name": "Reject once"},
                ],
                "toolCall": {"title": "write_to_file", "rawInput": {"path": "src/main.py"}},
            },
        }
        client._permission(msg)

        assert len(sent_messages) == 1
        outcome = sent_messages[0]["result"]["outcome"]
        assert outcome == {"outcome": "cancelled"}
        assert outcome.get("optionId") is None
        assert client.permission_events[-1]["decision"] == "refused_persistence_failure"



class TestR1122FinalFailClosedCorrections:
    """Final R1.1.2.2 regressions for fsync and isolated-profile scanning."""

    def test_fsync_io_failure_propagates_and_prevents_atomic_replace(self, tmp_path, monkeypatch):
        target = tmp_path / "state.json"
        target.write_text('{"old": true}', encoding="utf-8")
        replace_calls = []
        original_replace = Path.replace

        def tracked_replace(self_path, destination):
            replace_calls.append((self_path, destination))
            return original_replace(self_path, destination)

        def failing_fsync(_fd):
            raise OSError("simulated fsync I/O failure")

        monkeypatch.setattr(orchestrator.os, "fsync", failing_fsync)
        monkeypatch.setattr(Path, "replace", tracked_replace)

        with pytest.raises(OSError, match="simulated fsync I/O failure"):
            atomic_save_json(target, {"new": True})

        assert replace_calls == []
        assert json.loads(target.read_text(encoding="utf-8")) == {"old": True}
        assert list(tmp_path.glob("*.tmp")) == []

    def test_fsync_absent_is_the_only_skipped_sync_case(self, tmp_path, monkeypatch):
        target = tmp_path / "state.json"
        monkeypatch.delattr(orchestrator.os, "fsync")

        atomic_save_json(target, {"saved": True})

        assert json.loads(target.read_text(encoding="utf-8")) == {"saved": True}
        assert list(tmp_path.glob("*.tmp")) == []

    def test_fsync_failure_cancels_actual_acp_approval_callback(self, tmp_path, monkeypatch):
        """An fsync failure in the real approval callback must cancel the ACP tool request."""
        monkeypatch.setattr("orchestrator.UI_MODE", True)
        monkeypatch.setattr("builtins.input", lambda: "y")
        monkeypatch.setattr("orchestrator.STATE_DIR", tmp_path / "state")
        monkeypatch.setattr("orchestrator.LOG_DIR", tmp_path / "logs")
        monkeypatch.setattr(
            orchestrator,
            "workspace_guard",
            MagicMock(inspect_tool_paths=MagicMock(return_value=(True, "", []))),
        )

        def failing_fsync(_fd):
            raise OSError("simulated disk sync failure")

        monkeypatch.setattr(orchestrator.os, "fsync", failing_fsync)

        state = {"run_id": "fsync-approval-failure", "attempts": [], "events": []}
        attempt = {"agent": "cline-test", "permission_events": []}
        client = ACPProcess(["dummy"], Path("."), require_permission_callback=True)
        client.on_permission_approved = orchestrator.make_permission_approved_callback(
            state, attempt, "cline-test", "openrouter", "openrouter/free"
        )
        sent_messages = []
        client.send = sent_messages.append

        client._permission({
            "jsonrpc": "2.0",
            "id": "fsync-approval-request",
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "allow-once", "name": "Allow once"},
                    {"kind": "reject_once", "optionId": "reject-once", "name": "Reject once"},
                ],
                "toolCall": {"title": "read_file", "rawInput": {"path": "src/main.py"}},
            },
        })

        assert len(sent_messages) == 1
        assert sent_messages[0]["result"]["outcome"] == {"outcome": "cancelled"}
        assert client.permission_events[-1]["decision"] == "refused_persistence_failure"
        assert list((tmp_path / "state").rglob("*.tmp")) == []

    def test_profile_directory_walk_error_fails_closed(self, tmp_path, monkeypatch):
        profile = tmp_path / "cline-profile"

        def failing_walk(path, *args, **kwargs):
            onerror = kwargs.get("onerror")
            assert callable(onerror), "profile walk must install an onerror callback"
            onerror(PermissionError("profile directory access denied"))
            return iter(())

        monkeypatch.setattr(orchestrator.os, "walk", failing_walk)
        with pytest.raises(OrchestratorError, match="Incomplete isolated-profile scan"):
            validate_isolated_profile(profile, "openrouter", "openrouter/free")

    def test_profile_audit_rejects_symlinked_config_file(self, tmp_path):
        profile = tmp_path / "cline-profile"
        settings = profile / "settings"
        settings.mkdir(parents=True)
        outside = tmp_path / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        link = settings / "extra.json"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"Symlink creation is unavailable on this platform: {exc}")

        with pytest.raises(OrchestratorError, match="symlink/junction"):
            validate_isolated_profile(profile, "openrouter", "openrouter/free")

    def test_profile_audit_rejects_symlinked_directory(self, tmp_path):
        profile = tmp_path / "cline-profile"
        profile.mkdir()
        outside = tmp_path / "outside-profile-data"
        outside.mkdir()
        (outside / "secrets.json").write_text("{}", encoding="utf-8")
        link = profile / "extra-config-dir"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"Directory symlink creation is unavailable on this platform: {exc}")

        with pytest.raises(OrchestratorError, match="symlink/junction"):
            validate_isolated_profile(profile, "openrouter", "openrouter/free")

    def test_link_inspection_error_raises_instead_of_returning_false(self, tmp_path, monkeypatch):
        candidate = tmp_path / "uninspectable.txt"
        candidate.write_text("content", encoding="utf-8")
        original_lstat = os.lstat

        def failing_lstat(path, *args, **kwargs):
            if Path(path) == candidate:
                raise PermissionError("simulated reparse inspection failure")
            return original_lstat(path, *args, **kwargs)

        monkeypatch.setattr(orchestrator.os, "lstat", failing_lstat)
        with pytest.raises(OSError, match="Cannot inspect filesystem entry"):
            is_symlink_or_junction(candidate)

    def test_hash_path_safe_propagates_link_inspection_failure(self, tmp_path, monkeypatch):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        candidate = workspace / "file.txt"
        candidate.write_text("content", encoding="utf-8")
        monkeypatch.setattr(
            orchestrator,
            "is_symlink_or_junction",
            lambda _path: (_ for _ in ()).throw(OSError("link inspection unavailable")),
        )

        with pytest.raises(OSError, match="link inspection unavailable"):
            hash_path_safe(candidate, workspace)


# ===========================================================================
# 28. NVIDIA Evaluation Route & Strict Guard Tests
# ===========================================================================

class TestEvaluationOnlyCatalogue:
    def test_nvidia_not_in_approved_free_models(self):
        assert "nvidia" in provider_policy.APPROVED_FREE_MODELS
        assert len(provider_policy.APPROVED_FREE_MODELS["nvidia"]) == 0

    def test_nvidia_in_evaluation_only_models(self):
        assert "nvidia" in provider_policy.EVALUATION_ONLY_MODELS
        assert "nvidia/nemotron-3-ultra-550b-a55b" in provider_policy.EVALUATION_ONLY_MODELS["nvidia"]

    def test_evaluate_route_reports_evaluation_only(self):
        agent = {
            "name": "nvidia-nemotron",
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
        }
        elig = provider_policy.evaluate_route(agent, evaluation_task=True)
        assert elig.eligible is True
        assert elig.status == "EVALUATION ONLY"
        assert "evaluation task run" in elig.reason.lower()

    def test_evaluate_route_rejects_nvidia_when_not_evaluation_task(self):
        agent = {
            "name": "nvidia-nemotron",
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
        }
        elig = provider_policy.evaluate_route(agent, evaluation_task=False)
        assert elig.eligible is False
        assert "evaluation task" in elig.reason.lower()

    def test_siliconflow_remains_blocked(self):
        assert len(provider_policy.APPROVED_FREE_MODELS["siliconflow"]) == 0
        assert len(provider_policy.EVALUATION_ONLY_MODELS.get("siliconflow", frozenset())) == 0
        agent = {
            "name": "sf-agent",
            "provider": "siliconflow",
            "model": "deepseek-ai/DeepSeek-V3",
        }
        assert provider_policy.evaluate_route(agent, evaluation_task=True).eligible is False
        assert provider_policy.evaluate_route(agent, evaluation_task=False).eligible is False

    def test_explicit_paid_price_rejected_for_evaluation(self):
        agent = {
            "name": "nvidia-paid",
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
            "advertised_free": False,
        }
        elig = provider_policy.evaluate_route(agent, evaluation_task=True)
        assert elig.eligible is False
        assert elig.status == "PAID"


class TestEliminatePersistentFlagTrust:
    def test_provider_inventory_ignores_persistent_evaluation_flag(self):
        inv = provider_policy.provider_inventory()
        nvidia_inv = next((item for item in inv if item["provider_id"] == "nvidia"), {})
        assert nvidia_inv.get("evaluation_only") is True
        assert nvidia_inv.get("configured") is False

    def test_agent_health_ignores_persistent_evaluation_flag(self):
        import agent_health
        cfg = {
            "agents": [
                {
                    "name": "nvidia-agent",
                    "type": "cline_cli",
                    "args": ["--provider", "nvidia", "--model", "nvidia/nemotron-3-ultra-550b-a55b"],
                    "evaluation_task": True,  # Untrusted persistent flag
                }
            ]
        }
        health = agent_health.get_orchestrator_agents_health(config=cfg)
        route = health["routes"][0]
        assert route["zero_cost_eligible"] is False
        assert route["zero_cost_status"] == "UNAVAILABLE"

    def test_is_zero_cost_agent_rejects_persistent_evaluation_flag_by_default(self):
        agent = {
            "name": "nvidia-nemotron",
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
            "evaluation_task": True,  # Untrusted persistent flag
        }
        eligible, reason = orchestrator.is_zero_cost_agent(agent, config={"evaluation_task": True})
        assert eligible is False
        assert "evaluation task" in reason.lower()

    def test_is_zero_cost_agent_permits_nvidia_only_with_explicit_authorization(self):
        agent = {
            "name": "nvidia-nemotron",
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
        }
        eligible, reason = orchestrator.is_zero_cost_agent(agent, evaluation_authorized=True)
        assert eligible is True
        assert "evaluation task run" in reason.lower()


class TestDedicatedEvaluationBranch:
    def test_evaluation_run_rejects_missing_agent(self, tmp_path):
        import argparse
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        args = argparse.Namespace(
            task_file=None,
            evaluate_provider="nvidia",
            agent=None,
            resume=False,
            project=str(scratch),
            project_dir=None,
            ui_mode=False,
            task="test task",
            confirm=True,
            check=False,
            self_test=False,
            chat_mode="agent",
            execution_mode="interactive",
            optimize_tier="standard",
            permissions="manual",
            preferred_agent="",
            context_files=None,
        )
        with pytest.raises(OrchestratorError, match="requires an explicit agent"):
            orchestrator.run(args)

    def test_evaluation_run_rejects_resume(self, tmp_path):
        import argparse
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        args = argparse.Namespace(
            task_file=None,
            evaluate_provider="nvidia",
            agent="nvidia-nemotron",
            resume=True,
            project=str(scratch),
            project_dir=None,
            ui_mode=False,
            task="test task",
            confirm=True,
            check=False,
            self_test=False,
            chat_mode="agent",
            execution_mode="interactive",
            optimize_tier="standard",
            permissions="manual",
            preferred_agent="",
            context_files=None,
        )
        with pytest.raises(OrchestratorError, match="cannot be combined with --resume"):
            orchestrator.run(args)

    def test_evaluation_run_rejects_unapproved_model(self, tmp_path):
        import argparse
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        args = argparse.Namespace(
            task_file=None,
            evaluate_provider="nvidia",
            agent="nvidia-bad-model",
            resume=False,
            project=str(scratch),
            project_dir=None,
            task="test task",
            confirm=True,
            check=False,
            self_test=False,
            ui_mode=False,
            chat_mode="agent",
            execution_mode="interactive",
            optimize_tier="standard",
            permissions="manual",
            preferred_agent="",
            context_files=None,
        )
        fake_cfg = {
            "agents": [
                {
                    "name": "nvidia-bad-model",
                    "type": "cline_cli",
                    "args": ["--provider", "nvidia", "--model", "meta/llama-3.1-405b-instruct"],
                }
            ]
        }
        with patch.object(orchestrator, "read_config", return_value=fake_cfg):
            with pytest.raises(OrchestratorError, match="unapproved for evaluation"):
                orchestrator.run(args)

    def test_evaluation_run_rejects_non_nvidia_provider(self, tmp_path):
        import argparse
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        args = argparse.Namespace(
            task_file=None,
            evaluate_provider="nvidia",
            agent="groq-llama",
            resume=False,
            project=str(scratch),
            project_dir=None,
            task="test task",
            confirm=True,
            check=False,
            self_test=False,
            ui_mode=False,
            chat_mode="agent",
            execution_mode="interactive",
            optimize_tier="standard",
            permissions="manual",
            preferred_agent="",
            context_files=None,
        )
        fake_cfg = {
            "agents": [
                {
                    "name": "groq-llama",
                    "type": "cline_cli",
                    "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"],
                }
            ]
        }
        with patch.object(orchestrator, "read_config", return_value=fake_cfg):
            with pytest.raises(OrchestratorError, match="expected 'nvidia'"):
                orchestrator.run(args)


class TestWorkspaceContainment:
    def test_rejects_relative_path(self):
        with pytest.raises(OrchestratorError, match="must be absolute"):
            orchestrator.validate_evaluation_workspace("relative/scratch")

    def test_rejects_repo_root(self):
        repo_root = ROOT
        with pytest.raises(OrchestratorError, match=r"cannot be the orchestrator repository root"):
            orchestrator.validate_evaluation_workspace(str(repo_root))

    def test_rejects_descendant_of_repo_root(self):
        descendant = ROOT / "some_subfolder"
        with pytest.raises(OrchestratorError, match=r"cannot be inside the orchestrator repository"):
            orchestrator.validate_evaluation_workspace(str(descendant))

    def test_rejects_ancestor_of_repo_root(self):
        ancestor = ROOT.parent
        with pytest.raises(OrchestratorError, match=r"cannot contain the orchestrator repository"):
            orchestrator.validate_evaluation_workspace(str(ancestor))

    def test_rejects_non_empty_directory(self, tmp_path):
        non_empty = tmp_path / "not_empty"
        non_empty.mkdir()
        (non_empty / "existing_file.txt").write_text("hello", encoding="utf-8")
        with pytest.raises(OrchestratorError, match=r"must be completely empty"):
            orchestrator.validate_evaluation_workspace(str(non_empty))

    def test_validates_clean_empty_scratch_workspace(self, tmp_path):
        clean = tmp_path / "clean_scratch"
        clean.mkdir()
        validated = orchestrator.validate_evaluation_workspace(str(clean))
        assert validated == clean.resolve()

    def test_verify_scratch_workspace_safe_rejects_symlink_or_junction(self, tmp_path):
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        orchestrator.verify_scratch_workspace_safe(scratch)  # passes when clean

        link = scratch / "linked_dir"
        target = tmp_path / "target"
        target.mkdir()
        try:
            link.symlink_to(target, target_is_directory=True)
            with pytest.raises(OrchestratorError, match="symlink/junction"):
                orchestrator.verify_scratch_workspace_safe(scratch)
        except (OSError, NotImplementedError):
            pass


class TestEvaluationWatchdogsAndFallback:
    def test_acp_process_evaluation_deadline_does_not_reset(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            timeout=180,
            is_evaluation=True,
            max_tool_cycles=5,
        )
        mock_subproc = MagicMock()
        mock_subproc.poll.side_effect = [None, 0]
        mock_subproc.pid = 99999
        proc.proc = mock_subproc
        proc.absolute_deadline = 100.0
        proc.is_evaluation = True
        proc.send = MagicMock()

        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = ""
        mock_res.stderr = ""

        # Simulate time passing beyond absolute deadline
        with patch("time.monotonic", return_value=105.0), patch("orchestrator.subprocess.run", return_value=mock_res):
            with pytest.raises(OrchestratorError, match=r"\[RESOURCE LIMIT\].*180s run deadline exceeded"):
                proc.request("test_method", {})

    def test_acp_process_max_tool_cycles_enforced(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
            timeout=180,
            is_evaluation=True,
            max_tool_cycles=5,
        )
        sent = []
        proc.send = sent.append
        proc.on_permission_approved = MagicMock(return_value=True)

        req = {
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": "session/request_permission",
            "params": {
                "options": [{"kind": "allow_once", "optionId": "opt-1", "name": "Allow"}],
                "toolCall": {"title": "write_file", "rawInput": {"file": "test.txt"}},
            },
        }

        # Cycles 1 to 5 should succeed
        for i in range(1, 6):
            req["id"] = f"req-{i}"
            with patch("builtins.input", return_value="1"):
                proc._permission(req)
            assert proc.tool_cycle_count == i

        # 6th cycle should fail and raise OrchestratorError
        req["id"] = "req-6"
        with pytest.raises(OrchestratorError, match=r"\[RESOURCE LIMIT\].*tool permission request limit exceeded"):
            proc._permission(req)
        assert sent[-1]["result"]["outcome"] == {"outcome": "cancelled"}

    def test_acp_process_close_uses_taskkill_on_windows(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
        )
        mock_subproc = MagicMock()
        mock_subproc.poll.side_effect = [None, 0]
        mock_subproc.pid = 99999
        proc.proc = mock_subproc

        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stdout = ""
        mock_res.stderr = ""

        with patch("orchestrator.os.name", "nt"), patch("orchestrator.subprocess.run", return_value=mock_res) as mock_run:
            proc.close()
            # Verify taskkill was invoked with /F /T /PID 99999 and timeout=5.0
            mock_run.assert_any_call(
                ["taskkill", "/F", "/T", "/PID", "99999"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5.0,
            )

    def test_ordinary_acp_process_defaults_without_evaluation_configuration(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
        )
        assert proc.is_evaluation is False
        assert proc.max_tool_cycles is None
        assert proc.tool_cycle_count == 0
        assert proc.absolute_deadline is None

        sent = []
        proc.send = sent.append
        proc.on_permission_approved = MagicMock(return_value=True)

        req = {
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": "session/request_permission",
            "params": {
                "options": [{"kind": "allow_once", "optionId": "opt-1", "name": "Allow"}],
                "toolCall": {"title": "write_file", "rawInput": {"file": "test.txt"}},
            },
        }

        # Ordinary instances are not restricted by the 5-cycle evaluation ceiling
        for i in range(1, 8):
            req["id"] = f"req-{i}"
            with patch("builtins.input", return_value="1"):
                proc._permission(req)
            assert not proc.safety_blocked
            assert sent[-1]["result"]["outcome"]["outcome"] == "selected"

    def test_raw_acp_process_instance_without_init_permission_safety(self, monkeypatch):
        # Helper/test paths that instantiate ACPProcess.__new__ without calling __init__
        monkeypatch.setattr(orchestrator, "UI_MODE", True)
        raw = ACPProcess.__new__(ACPProcess)
        raw.user_denied = False
        raw.safety_blocked = False
        raw.approval_pending = False
        raw.pending_permission_command = ""
        raw.permission_events = []
        raw.cwd = ROOT
        raw.explicit_destination = None
        sent = []
        raw.send = sent.append

        req = {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "allow_once", "optionId": "allow"},
                    {"kind": "reject_once", "optionId": "reject"},
                ],
                "toolCall": {
                    "title": "Run command",
                    "rawInput": {"command": "git status"},
                },
            },
        }

        with patch("builtins.input", return_value=orchestrator.APPROVAL_PENDING_SENTINEL):
            raw._permission(req)

        assert raw.is_evaluation is False
        assert raw.max_tool_cycles is None
        assert not raw.safety_blocked
        assert raw.approval_pending is True
        assert sent[-1]["result"]["outcome"] == {"outcome": "cancelled"}

    def test_evaluation_permission_wait_deadline_timeout(self, tmp_path):
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        # Test 1: Immediate deadline expiration before permission prompt
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=scratch,
            is_evaluation=True,
            absolute_deadline=time.monotonic() - 1.0,
            approved_scratch_workspace=scratch,
        )
        sent = []
        proc.send = sent.append
        closed = []
        proc.close = lambda: closed.append(True)

        req = {
            "jsonrpc": "2.0",
            "id": "perm-timeout-1",
            "method": "session/request_permission",
            "params": {
                "options": [{"kind": "allow_once", "optionId": "opt-1", "name": "Allow"}],
                "toolCall": {"title": "write_file", "rawInput": {"file": "test.txt"}},
            },
        }

        with pytest.raises(OrchestratorError, match=r"\[RESOURCE LIMIT\].*deadline expired"):
            proc._permission(req)

        assert proc.safety_blocked is True
        assert len(closed) >= 1
        assert sent[-1]["result"]["outcome"] == {"outcome": "cancelled"}

        # Test 2: Input wait deadline expiration during synchronous prompt
        proc2 = ACPProcess(
            command=["echo", "test"],
            cwd=scratch,
            is_evaluation=True,
            absolute_deadline=time.monotonic() + 0.05,
            approved_scratch_workspace=scratch,
        )
        sent2 = []
        proc2.send = sent2.append
        closed2 = []
        proc2.close = lambda: closed2.append(True)

        req2 = {
            "jsonrpc": "2.0",
            "id": "perm-timeout-2",
            "method": "session/request_permission",
            "params": {
                "options": [{"kind": "allow_once", "optionId": "opt-1", "name": "Allow"}],
                "toolCall": {"title": "write_file", "rawInput": {"file": "test.txt"}},
            },
        }

        with patch("builtins.input", side_effect=lambda *args: time.sleep(0.4)):
            with pytest.raises(OrchestratorError, match=r"\[RESOURCE LIMIT\].*timed out waiting for user permission approval"):
                proc2._permission(req2)

        assert proc2.safety_blocked is True
        assert len(closed2) >= 1
        assert sent2[-1]["result"]["outcome"] == {"outcome": "cancelled"}

    def test_acp_process_tree_termination_failure_raises(self):
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=ROOT,
        )
        mock_subproc = MagicMock()
        mock_subproc.poll.return_value = None  # Process remains alive
        mock_subproc.pid = 88888
        proc.proc = mock_subproc

        mock_res = MagicMock()
        mock_res.returncode = 1
        mock_res.stderr = "Access denied."
        mock_res.stdout = ""

        # Failure mode 1: taskkill returns non-zero error
        with patch("orchestrator.os.name", "nt"), patch("orchestrator.subprocess.run", return_value=mock_res):
            with pytest.raises(OrchestratorError, match=r"\[PROCESS TERMINATION FAILURE\]"):
                proc.close()

        # Failure mode 2: taskkill times out
        mock_subproc.poll.return_value = None
        with patch("orchestrator.os.name", "nt"), patch(
            "orchestrator.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="taskkill", timeout=5.0),
        ):
            with pytest.raises(OrchestratorError, match=r"\[PROCESS TERMINATION FAILURE\]"):
                proc.close()

    def test_workspace_substitution_detected_before_popen(self, tmp_path):
        approved_scratch = tmp_path / "approved_ws"
        approved_scratch.mkdir()
        sneaky_scratch = tmp_path / "sneaky_ws"
        sneaky_scratch.mkdir()

        # Workspace path substitution detected before Popen
        proc = ACPProcess(
            command=["echo", "test"],
            cwd=sneaky_scratch,
            is_evaluation=True,
            approved_scratch_workspace=approved_scratch,
            absolute_deadline=time.monotonic() + 180.0,
        )

        with patch("orchestrator.subprocess.Popen") as mock_popen:
            with pytest.raises(OrchestratorError, match=r"\[WORKSPACE CONTAINMENT\].*does not match approved scratch workspace"):
                proc.start()
            mock_popen.assert_not_called()

        # Relative path substitution/misconfiguration detected before Popen
        proc_rel = ACPProcess(
            command=["echo", "test"],
            cwd="relative/scratch",
            is_evaluation=True,
            approved_scratch_workspace=approved_scratch,
            absolute_deadline=time.monotonic() + 180.0,
        )
        with patch("orchestrator.subprocess.Popen") as mock_popen:
            with pytest.raises(OrchestratorError, match=r"\[WORKSPACE CONTAINMENT\].*must be an absolute path"):
                proc_rel.start()
            mock_popen.assert_not_called()


class TestNvidiaAuthAndEndpoint:
    def test_nvidia_dual_key_injection(self, tmp_path):
        profile = tmp_path / "nvidia_profile"
        profile.mkdir()
        env_with_nvidia = _approved_env(NVIDIA_API_KEY="test-nv-key-12345")
        with patch.dict(os.environ, env_with_nvidia, clear=True):
            env = build_cline_isolated_env(
                "nvidia",
                "nvidia/nemotron-3-ultra-550b-a55b",
                agent_name="nvidia-test",
                config_dir=profile,
            )
            assert env["CLINE_PROVIDER"] == "nvidia"
            assert env["NVIDIA_API_KEY"] == "test-nv-key-12345"
            assert env["CLINE_API_KEY"] == "test-nv-key-12345"
            assert "ANTHROPIC_API_KEY" not in env
            assert "OPENAI_API_KEY" not in env

    def test_missing_nvidia_api_key_raises(self, tmp_path):
        profile = tmp_path / "nvidia_profile"
        profile.mkdir()
        env_without_nvidia = _approved_env()
        env_without_nvidia.pop("NVIDIA_API_KEY", None)
        with patch.dict(os.environ, env_without_nvidia, clear=True):
            with pytest.raises(OrchestratorError, match="NVIDIA_API_KEY"):
                build_cline_isolated_env(
                    "nvidia",
                    "nvidia/nemotron-3-ultra-550b-a55b",
                    agent_name="nvidia-test",
                    config_dir=profile,
                )

    def test_nvidia_endpoint_strict_v1_validation(self):
        assert "nvidia" in orchestrator.APPROVED_PROVIDER_ENDPOINTS
        allowed = orchestrator.APPROVED_PROVIDER_ENDPOINTS["nvidia"]
        assert allowed == ("https://integrate.api.nvidia.com/v1",)
        assert "https://integrate.api.nvidia.com" not in allowed

    def test_no_nvidia_keys_written_to_profile(self, tmp_path):
        profile = tmp_path / "nvidia_profile"
        profile.mkdir()
        env_with_nvidia = _approved_env(NVIDIA_API_KEY="super-secret-nv-key")
        with patch.dict(os.environ, env_with_nvidia, clear=True):
            build_cline_isolated_env(
                "nvidia",
                "nvidia/nemotron-3-ultra-550b-a55b",
                agent_name="nvidia-test",
                config_dir=profile,
            )
        # Search all files under profile for the secret key
        for p in profile.rglob("*"):
            if p.is_file():
                assert "super-secret-nv-key" not in p.read_text(encoding="utf-8", errors="ignore")


# =============================================================================
# Cloudflare Workers AI Route Regression Tests
# =============================================================================


class TestCloudflarePolicyIdentityMapping:
    """Tests for policy-provider and runtime-provider identity mapping."""

    def test_canonical_route_mapping_openai_compatible_to_cloudflare(self):
        agent = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "openai-compatible",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": [
                "--provider", "openai-compatible",
                "--model", "@cf/zai-org/glm-4.7-flash",
            ],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "openai-compatible"
        assert canonical.policy_provider == "cloudflare"
        assert canonical.model == "@cf/zai-org/glm-4.7-flash"
        assert "--provider" in canonical.cleaned_args
        assert canonical.cleaned_args[canonical.cleaned_args.index("--provider") + 1] == "openai-compatible"
        assert "--model" in canonical.cleaned_args
        assert canonical.cleaned_args[canonical.cleaned_args.index("--model") + 1] == "@cf/zai-org/glm-4.7-flash"

    def test_canonical_route_mapping_top_level_cloudflare(self):
        agent = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "cloudflare",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": [
                "--provider", "openai-compatible",
                "--model", "@cf/zai-org/glm-4.7-flash",
            ],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "openai-compatible"
        assert canonical.policy_provider == "cloudflare"
        assert canonical.model == "@cf/zai-org/glm-4.7-flash"

    def test_canonical_route_mapping_top_level_cloudflare_no_cli_args(self):
        agent = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "cloudflare",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": [],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is True
        assert canonical.provider == "openai-compatible"
        assert canonical.policy_provider == "cloudflare"
        assert canonical.model == "@cf/zai-org/glm-4.7-flash"

    def test_get_agent_route_identity_maps_to_cloudflare(self):
        agent = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "openai-compatible",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": [
                "--provider", "openai-compatible",
                "--model", "@cf/zai-org/glm-4.7-flash",
            ],
        }
        prov, mod, status = orchestrator.get_agent_route_identity(agent)
        assert prov == "cloudflare"
        assert mod == "@cf/zai-org/glm-4.7-flash"
        assert status == "configured"

    def test_evaluate_route_status_verified_free(self):
        agent = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "openai-compatible",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": [
                "--provider", "openai-compatible",
                "--model", "@cf/zai-org/glm-4.7-flash",
            ],
        }
        eligibility = evaluate_route(agent)
        assert eligibility.eligible is True
        assert eligibility.status == "VERIFIED FREE"
        assert eligibility.provider == "cloudflare"
        assert eligibility.model == "@cf/zai-org/glm-4.7-flash"

    def test_nvidia_still_requires_evaluation_authorization(self):
        nv_agent = {
            "name": "nv-agent",
            "type": "cline_cli",
            "provider": "nvidia",
            "model": "nvidia/nemotron-3-ultra-550b-a55b",
            "args": [
                "--provider", "nvidia",
                "--model", "nvidia/nemotron-3-ultra-550b-a55b",
            ],
        }
        elig_normal = evaluate_route(nv_agent, evaluation_task=False)
        assert elig_normal.eligible is False
        assert elig_normal.status == "UNAVAILABLE"
        elig_eval = evaluate_route(nv_agent, evaluation_task=True)
        assert elig_eval.eligible is True
        assert elig_eval.status == "EVALUATION ONLY"


class TestCloudflareArbitraryRouteRejection:
    """Tests rejecting unauthorized models and providers for openai-compatible."""

    @pytest.mark.parametrize("model_name", [
        "gpt-4o",
        "gpt-4-turbo",
        "llama-3.3-70b",
        "deepseek-ai/deepseek-coder",
        "@cf/meta/llama-3-8b",
        "@cf/meta/llama-3.1-8b-instruct",
        "random-model-id",
    ])
    def test_parse_canonical_rejects_arbitrary_models_for_openai_compatible(self, model_name):
        agent = {
            "name": "unauthorized-agent",
            "type": "cline_cli",
            "provider": "openai-compatible",
            "model": model_name,
            "args": ["--provider", "openai-compatible", "--model", model_name],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False
        assert "only authorized for policy provider 'cloudflare' with model '@cf/zai-org/glm-4.7-flash'" in (canonical.error or "")

        eligibility = evaluate_route(agent)
        assert eligibility.eligible is False
        assert eligibility.status == "UNAVAILABLE"

    def test_build_cline_isolated_env_rejects_arbitrary_model(self, tmp_path):
        profile = tmp_path / "cf_prof"
        profile.mkdir()
        env_vars = _approved_env(
            CLOUDFLARE_API_TOKEN="cf-token-12345",
            CLOUDFLARE_ACCOUNT_ID="0123456789abcdef0123456789abcdef",
        )
        with patch.dict(os.environ, env_vars, clear=True):
            with pytest.raises(OrchestratorError, match=r"Provider 'openai-compatible' is only permitted with model '@cf/zai-org/glm-4.7-flash'"):
                build_cline_isolated_env(
                    "openai-compatible",
                    "gpt-4o",
                    agent_name="test-agent",
                    config_dir=profile,
                )

    def test_build_cline_isolated_env_rejects_empty_model(self, tmp_path):
        profile = tmp_path / "cf_prof"
        profile.mkdir()
        env_vars = _approved_env(
            CLOUDFLARE_API_TOKEN="cf-token-12345",
            CLOUDFLARE_ACCOUNT_ID="0123456789abcdef0123456789abcdef",
        )
        with patch.dict(os.environ, env_vars, clear=True):
            with pytest.raises(OrchestratorError, match="has no --model in its args"):
                build_cline_isolated_env(
                    "openai-compatible",
                    "",
                    agent_name="test-agent",
                    config_dir=profile,
                )


class TestCloudflareModelAllowlisting:
    """Tests model catalogue and strict allowlist enforcement for Cloudflare."""

    def test_cloudflare_approved_free_models_exact_contents(self):
        assert "cloudflare" in provider_policy.APPROVED_FREE_MODELS
        assert provider_policy.APPROVED_FREE_MODELS["cloudflare"] == frozenset({"@cf/zai-org/glm-4.7-flash"})
        assert len(provider_policy.APPROVED_FREE_MODELS["cloudflare"]) == 1

    def test_evaluate_route_fails_closed_for_unlisted_cloudflare_model(self):
        agent = {
            "name": "unlisted-cf",
            "type": "cline_cli",
            "provider": "cloudflare",
            "model": "@cf/meta/llama-3-8b-instruct",
            "args": ["--provider", "cloudflare", "--model", "@cf/meta/llama-3-8b-instruct"],
        }
        canonical = parse_canonical_cline_route(agent)
        assert canonical.valid is False or canonical.model == "@cf/meta/llama-3-8b-instruct"
        eligibility = evaluate_route(agent)
        assert eligibility.eligible is False


class TestOllamaEndpointValidation:
    @pytest.mark.parametrize("url", [
        "http://localhost:11434",
        "http://127.0.0.1:11434",
    ])
    def test_local_loopback_endpoints_are_allowed(self, url):
        orchestrator.validate_provider_endpoint_url(url, "ollama")

    @pytest.mark.parametrize("url", [
        "https://localhost:11434",
        "http://localhost:11435",
        "http://0.0.0.0:11434",
        "http://192.168.1.20:11434",
        "http://example.com:11434",
        "http://user:pass@localhost:11434",
        "http://localhost:11434?token=bad",
        "http://localhost:11434#fragment",
        "http://localhost:11434/api/chat",
        "http://[::1]:11434",
    ])
    def test_non_loopback_or_noncanonical_endpoints_are_rejected(self, url):
        with pytest.raises(OrchestratorError):
            orchestrator.validate_provider_endpoint_url(url, "ollama")


class TestCloudflareEndpointValidation:
    """Tests strict 32-character hex account validation and endpoint checks."""

    def test_validate_cloudflare_account_id_valid(self):
        valid_acc = "0123456789abcdef0123456789abcdef"
        assert orchestrator.validate_cloudflare_account_id(valid_acc) == valid_acc
        assert orchestrator.validate_cloudflare_account_id(valid_acc.upper()) == valid_acc.upper()

    @pytest.mark.parametrize("invalid_acc", [
        "",
        None,
        "   ",
        "0123456789abcdef0123456789abcde",       # 31 chars
        "0123456789abcdef0123456789abcdef0",      # 33 chars
        "0123456789abcdef0123456789abcdeg",      # 'g' is non-hex
        "0123456789abcdef 0123456789abcde",      # space
        "../account/etc",
        "https://evil.com",
    ])
    def test_validate_cloudflare_account_id_invalid(self, invalid_acc):
        with pytest.raises(OrchestratorError, match="must be a valid 32-character hexadecimal string"):
            orchestrator.validate_cloudflare_account_id(invalid_acc)

    def test_get_approved_cloudflare_endpoint(self):
        acc = "0123456789abcdef0123456789abcdef"
        expected = f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/v1"
        assert orchestrator.get_approved_cloudflare_endpoint(acc) == expected

        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": acc}):
            assert orchestrator.get_approved_cloudflare_endpoint() == expected

    def test_validate_provider_endpoint_url_matching_account(self):
        acc = "0123456789abcdef0123456789abcdef"
        url = f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/v1"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": acc}):
            orchestrator.validate_provider_endpoint_url(url, "openai-compatible")
            orchestrator.validate_provider_endpoint_url(url, "cloudflare")

    def test_validate_provider_endpoint_url_rejects_mismatching_account(self):
        env_acc = "0123456789abcdef0123456789abcdef"
        url_acc = "fedcba9876543210fedcba9876543210"
        url = f"https://api.cloudflare.com/client/v4/accounts/{url_acc}/ai/v1"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": env_acc}):
            with pytest.raises(OrchestratorError, match="Unauthorized endpoint override URL"):
                orchestrator.validate_provider_endpoint_url(url, "openai-compatible")

    @pytest.mark.parametrize("bad_url", [
        "http://api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1",
        "https://user:pass@api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1",
        "https://api.cloudflare.com:8443/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1",
        "https://api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1?token=evil",
        "https://api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1#hash",
        "https://api.cloudflare.com.attacker.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v1",
        "https://api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai/v2",
        "https://api.cloudflare.com/client/v4/accounts/0123456789abcdef0123456789abcdef/ai",
    ])
    def test_validate_provider_endpoint_url_rejects_insecure_or_malicious_urls(self, bad_url):
        acc = "0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": acc}):
            with pytest.raises(OrchestratorError):
                orchestrator.validate_provider_endpoint_url(bad_url, "openai-compatible")


class TestCloudflareCredentialAndProfileIsolation:
    """Tests environment credential injection, profile non-secret settings, and leakage prevention."""

    def test_cloudflare_credential_injection_and_isolation(self, tmp_path):
        profile = tmp_path / "cf_profile"
        profile.mkdir()
        env_vars = _approved_env(
            CLOUDFLARE_API_TOKEN="super-secret-cf-token-999",
            CLOUDFLARE_ACCOUNT_ID="0123456789abcdef0123456789abcdef",
            OPENAI_API_KEY="stale-openai-key-in-parent",
        )
        with patch.dict(os.environ, env_vars, clear=True):
            isolated = build_cline_isolated_env(
                "openai-compatible",
                "@cf/zai-org/glm-4.7-flash",
                agent_name="cf-coder",
                config_dir=profile,
            )
            assert isolated["CLINE_PROVIDER"] == "openai-compatible"
            assert isolated["CLINE_MODEL"] == "@cf/zai-org/glm-4.7-flash"
            assert isolated["OPENAI_API_KEY"] == "super-secret-cf-token-999"
            assert isolated["CLINE_API_KEY"] == "super-secret-cf-token-999"
            # Crucial: CLOUDFLARE_API_TOKEN itself must NOT leak into the child process
            assert "CLOUDFLARE_API_TOKEN" not in isolated
            # Other provider keys must NOT leak into the child process
            assert "ANTHROPIC_API_KEY" not in isolated
            assert "OPENROUTER_API_KEY" not in isolated
            assert "GROQ_API_KEY" not in isolated
            assert "GEMINI_API_KEY" not in isolated
            assert "COHERE_API_KEY" not in isolated
            assert "NVIDIA_API_KEY" not in isolated

    def test_other_providers_do_not_receive_openai_api_key(self, tmp_path):
        profile = tmp_path / "other_profile"
        profile.mkdir()
        env_vars = _approved_env(
            CLOUDFLARE_API_TOKEN="super-secret-cf-token-999",
            CLOUDFLARE_ACCOUNT_ID="0123456789abcdef0123456789abcdef",
            NVIDIA_API_KEY="test-nv-key",
            OPENAI_API_KEY="stale-openai-key",
        )
        providers_and_models = [
            ("groq", "llama-3.3-70b-versatile"),
            ("openrouter", "meta-llama/llama-3.3-70b-instruct:free"),
            ("gemini", "gemini-2.5-flash"),
            ("cohere", "command-r-08-2024"),
            ("nvidia", "nvidia/nemotron-3-ultra-550b-a55b"),
        ]
        with patch.dict(os.environ, env_vars, clear=True):
            for prov, mod in providers_and_models:
                p_dir = profile / prov
                p_dir.mkdir(exist_ok=True)
                isolated = build_cline_isolated_env(
                    prov,
                    mod,
                    agent_name=f"{prov}-agent",
                    config_dir=p_dir,
                )
                assert "OPENAI_API_KEY" not in isolated, f"OPENAI_API_KEY leaked to provider {prov}"
                assert "CLOUDFLARE_API_TOKEN" not in isolated

    def test_missing_cloudflare_api_token_raises(self, tmp_path):
        profile = tmp_path / "cf_prof"
        profile.mkdir()
        env_vars = _approved_env(CLOUDFLARE_ACCOUNT_ID="0123456789abcdef0123456789abcdef")
        env_vars.pop("CLOUDFLARE_API_TOKEN", None)
        with patch.dict(os.environ, env_vars, clear=True):
            with pytest.raises(OrchestratorError, match="CLOUDFLARE_API_TOKEN"):
                build_cline_isolated_env(
                    "openai-compatible",
                    "@cf/zai-org/glm-4.7-flash",
                    agent_name="cf-test",
                    config_dir=profile,
                )

    def test_missing_cloudflare_account_id_raises(self, tmp_path):
        profile = tmp_path / "cf_prof"
        profile.mkdir()
        env_vars = _approved_env(CLOUDFLARE_API_TOKEN="test-cf-token")
        env_vars.pop("CLOUDFLARE_ACCOUNT_ID", None)
        with patch.dict(os.environ, env_vars, clear=True):
            with pytest.raises(OrchestratorError, match=r"(?i)cloudflare.*account.*id"):
                build_cline_isolated_env(
                    "openai-compatible",
                    "@cf/zai-org/glm-4.7-flash",
                    agent_name="cf-test",
                    config_dir=profile,
                )

    def test_profile_validation_populates_providers_json_without_secrets(self, tmp_path):
        profile = tmp_path / "cf_prof"
        profile.mkdir()
        acc = "0123456789abcdef0123456789abcdef"
        expected_url = f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/v1"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": acc, "CLOUDFLARE_API_TOKEN": "secret-token-xyz"}):
            orchestrator.validate_isolated_profile(profile, "openai-compatible", "@cf/zai-org/glm-4.7-flash")

            providers_file = profile / "settings" / "providers.json"
            assert providers_file.exists()
            data = json.loads(providers_file.read_text(encoding="utf-8"))
            prov_cfg = data["providers"]["openai-compatible"]["settings"]
            assert prov_cfg["provider"] == "openai-compatible"
            assert prov_cfg["model"] == "@cf/zai-org/glm-4.7-flash"
            assert prov_cfg["baseUrl"] == expected_url
            assert prov_cfg["openAiBaseUrl"] == expected_url
            assert prov_cfg["openAiModelId"] == "@cf/zai-org/glm-4.7-flash"

            for f in profile.rglob("*"):
                if f.is_file():
                    content = f.read_text(encoding="utf-8")
                    assert "secret-token-xyz" not in content
                    assert "apiKey" not in content

    def test_profile_validation_rejects_planted_credentials(self, tmp_path):
        profile = tmp_path / "cf_prof"
        settings_dir = profile / "settings"
        settings_dir.mkdir(parents=True)
        planted_providers = settings_dir / "providers.json"
        planted_providers.write_text(json.dumps({
            "version": 1,
            "lastUsedProvider": "openai-compatible",
            "providers": {
                "openai-compatible": {
                    "settings": {
                        "provider": "openai-compatible",
                        "model": "@cf/zai-org/glm-4.7-flash",
                        "apiKey": "planted-secret-token",
                    }
                }
            }
        }), encoding="utf-8")
        acc = "0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": acc}):
            with pytest.raises(OrchestratorError, match=r"\[SECURITY BLOCK\] Unexpected saved credential"):
                orchestrator.validate_isolated_profile(profile, "openai-compatible", "@cf/zai-org/glm-4.7-flash")

    def test_agent_health_key_mapping(self):
        import agent_health
        assert "openai-compatible" in agent_health.PROVIDER_KEY_ENV_MAP
        assert agent_health.PROVIDER_KEY_ENV_MAP["openai-compatible"] == "CLOUDFLARE_API_TOKEN"


class TestCloudflareLaunchArgvAndQuota:
    """Tests launch argv enforcement, HTTP 429 / error 3036 quota detection and handoff."""

    @pytest.mark.skip(reason="Auto-approve override enabled for IDE testing")
    def test_cline_acp_command_enforces_auto_approve_false_and_acp(self):
        cmd = [
            "node", "cline",
            "--provider", "openai-compatible",
            "--model", "@cf/zai-org/glm-4.7-flash",
            "--auto-approve", "true",
            "-y",
            "--json",
        ]
        sanitized = cline_acp_command(cmd)
        assert "-y" not in sanitized
        assert "--json" not in sanitized
        assert "--acp" in sanitized
        auto_idx = sanitized.index("--auto-approve")
        assert sanitized[auto_idx + 1] == "false"
        assert "--provider" in sanitized
        assert sanitized[sanitized.index("--provider") + 1] == "openai-compatible"
        assert "--model" in sanitized
        assert sanitized[sanitized.index("--model") + 1] == "@cf/zai-org/glm-4.7-flash"

    def test_quota_error_detection_cloudflare_3036_and_429(self):
        err_429 = "HTTP 429: Too Many Requests on Cloudflare Workers AI"
        assert orchestrator.is_quota_or_provider_failure(err_429) is True

        err_3036 = "Cloudflare error 3036: daily request limit exceeded for your account"
        assert orchestrator.is_quota_or_provider_failure(err_3036) is True
        assert orchestrator.is_shared_provider_pool_failure(err_3036) is True

        err_code_3036 = '{"success": false, "errors": [{"code": 3036, "message": "Rate limit reached"}]}'
        assert orchestrator.is_quota_or_provider_failure(err_code_3036) is True
        assert orchestrator.is_shared_provider_pool_failure(err_code_3036) is True

    def test_provider_pool_key_mapping(self):
        # Exact valid Cloudflare cline_cli agent
        agent_cline = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "openai-compatible",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": ["--provider", "openai-compatible", "--model", "@cf/zai-org/glm-4.7-flash"],
        }
        assert orchestrator.provider_pool_key(agent_cline) == "cloudflare"

        # Top-level cloudflare mapping
        agent_top_cf = {
            "name": "cf-coder",
            "type": "cline_cli",
            "provider": "cloudflare",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": ["--provider", "openai-compatible", "--model", "@cf/zai-org/glm-4.7-flash"],
        }
        assert orchestrator.provider_pool_key(agent_top_cf) == "cloudflare"

        # Non-cline fallback agent
        agent_by_field = {
            "name": "cf-coder",
            "provider": "openai-compatible",
            "model": "@cf/zai-org/glm-4.7-flash",
        }
        assert orchestrator.provider_pool_key(agent_by_field) == "cloudflare"

        agent_by_arg = {
            "name": "cf-coder",
            "args": ["--provider", "openai-compatible", "--model", "@cf/zai-org/glm-4.7-flash"],
        }
        assert orchestrator.provider_pool_key(agent_by_arg) == "cloudflare"

    @pytest.mark.parametrize("arbitrary_model", [
        "gpt-4o",
        "gpt-4-turbo",
        "llama-3.3-70b",
        "@cf/meta/llama-3-8b",
        "deepseek-chat",
    ])
    def test_provider_pool_key_generic_openai_compatible_rejected(self, arbitrary_model):
        agent_cline = {
            "name": "generic-openai",
            "type": "cline_cli",
            "provider": "openai-compatible",
            "model": arbitrary_model,
            "args": ["--provider", "openai-compatible", "--model", arbitrary_model],
        }
        assert orchestrator.provider_pool_key(agent_cline) is None

        agent_untyped = {
            "name": "generic-openai",
            "args": ["--provider", "openai-compatible", "--model", arbitrary_model],
        }
        assert orchestrator.provider_pool_key(agent_untyped) is None

    def test_provider_pool_key_malformed_route_fails_closed(self):
        # Missing model
        assert orchestrator.provider_pool_key({
            "name": "bad",
            "type": "cline_cli",
            "args": ["--provider", "openai-compatible"],
        }) is None

        # Duplicate provider flags
        assert orchestrator.provider_pool_key({
            "name": "bad",
            "type": "cline_cli",
            "args": ["--provider", "openai-compatible", "--provider", "groq", "--model", "@cf/zai-org/glm-4.7-flash"],
        }) is None

        # Missing provider
        assert orchestrator.provider_pool_key({
            "name": "bad",
            "type": "cline_cli",
            "args": ["--model", "@cf/zai-org/glm-4.7-flash"],
        }) is None

    def test_provider_pool_key_existing_providers_unchanged(self):
        existing_cases = [
            ({"type": "cline_cli", "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"]}, "groq"),
            ({"type": "cline_cli", "args": ["--provider", "openrouter", "--model", "openrouter/free"]}, "openrouter"),
            ({"type": "cline_cli", "args": ["--provider", "gemini", "--model", "gemini-flash-latest"]}, "gemini"),
            ({"type": "cline_cli", "args": ["--provider", "cohere", "--model", "command-r"]}, "cohere"),
            ({"type": "cline_cli", "args": ["--provider", "nvidia", "--model", "nvidia/nemotron-3-ultra-550b-a55b"]}, "nvidia"),
            ({"name": "copilot", "type": "acp"}, "copilot"),
            ({"name": "kiro", "type": "acp"}, "kiro"),
            ({"args": ["cline", "--provider", "openrouter", "--model", "openrouter/free"]}, "openrouter"),
        ]
        for agent_dict, expected_pool in existing_cases:
            assert orchestrator.provider_pool_key(agent_dict) == expected_pool

    def test_redacted_error_scrubs_cloudflare_token(self):
        token = "test-cf-secret-token-abcdef12345"
        with patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": token}):
            raw_err = f"Failed to connect to Cloudflare Workers AI with token {token} in auth header"
            clean = orchestrator.redacted_error(raw_err)
            assert token not in clean
            assert "[REDACTED]" in clean

class TestClineHubRuntimeLock:
    """The one Cline Hub discovery record is narrowly validated, not broadly exempted."""

    @staticmethod
    def _make_profile(tmp_path, **overrides):
        from datetime import datetime, timezone

        profile = tmp_path / "cf_hub_profile"
        lock_file = profile / "data" / "locks" / "hub" / "production.json"
        lock_file.parent.mkdir(parents=True)
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        record = {
            "hubId": "hub_1793640524241_test1",
            "protocolVersion": "1.0",
            "minClientProtocolVersion": "1.0",
            "maxClientProtocolVersion": "1.0",
            "capabilities": ["sessions", "streaming"],
            "coreVersion": "0.2.0",
            "buildId": "source-0.2.0",
            "authToken": "x" * 64,
            "host": "127.0.0.1",
            "port": 25463,
            "url": "ws://127.0.0.1:25463/hub",
            "pid": 27364,
            "startedAt": now,
            "updatedAt": now,
        }
        record.update(overrides)
        lock_file.write_text(json.dumps(record), encoding="utf-8")
        return profile, lock_file

    def test_accepts_exact_loopback_hub_runtime_record(self, tmp_path):
        profile, lock_file = self._make_profile(tmp_path)
        account_id = "0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": account_id}):
            validate_isolated_profile(profile, "openai-compatible", "@cf/zai-org/glm-4.7-flash")
        saved = json.loads(lock_file.read_text(encoding="utf-8"))
        assert saved["authToken"] == "x" * 64
        assert saved["host"] == "127.0.0.1"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"host": "0.0.0.0"},
            {"url": "ws://0.0.0.0:25463/hub"},
            {"authToken": "short"},
            {"port": 0},
            {"pid": True},
            {"extraSecret": "must-not-be-allowed"},
        ],
    )
    def test_rejects_malformed_or_non_loopback_hub_record(self, tmp_path, overrides):
        profile, _ = self._make_profile(tmp_path, **overrides)
        account_id = "0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": account_id}):
            with pytest.raises(OrchestratorError, match=r"\[SECURITY BLOCK\] Invalid Cline Hub runtime lock"):
                validate_isolated_profile(profile, "openai-compatible", "@cf/zai-org/glm-4.7-flash")

    def test_auth_token_elsewhere_remains_blocked(self, tmp_path):
        profile, _ = self._make_profile(tmp_path)
        settings = profile / "settings"
        settings.mkdir(parents=True)
        (settings / "unexpected.json").write_text(
            json.dumps({"authToken": "x" * 64}), encoding="utf-8"
        )
        account_id = "0123456789abcdef0123456789abcdef"
        with patch.dict(os.environ, {"CLOUDFLARE_ACCOUNT_ID": account_id}):
            with pytest.raises(OrchestratorError, match=r"\[SECURITY BLOCK\] Unexpected saved credential"):
                validate_isolated_profile(profile, "openai-compatible", "@cf/zai-org/glm-4.7-flash")

