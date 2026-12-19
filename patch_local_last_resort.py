import json
from datetime import datetime
from pathlib import Path

root = Path.cwd()
orch_path = root / "orchestrator.py"
config_path = root / "config.json"

original_orch = orch_path.read_bytes()
original_config = config_path.read_bytes()
source = original_orch.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
config = json.loads(original_config.decode("utf-8-sig"))

doc_anchor = (
    'def is_zero_cost_agent(agent: dict[str, Any]) -> tuple[bool, str]:\n'
    '    """Fail closed unless the agent explicitly uses an OpenRouter free-model route."""\n'
)
sort_anchor = (
    "def sort_agents_for_intent(agents: list[dict[str, Any]], intent: str) -> list[dict[str, Any]]:\n"
)
order_anchor = (
    "    task_intent = classify_task_intent(task)\n"
    "    agents = sort_agents_for_intent(agents, task_intent)\n"
    '    lineup_names = " -> ".join(a.get("name") for a in agents)\n'
)
test_anchor = '    assert is_quota_or_provider_failure("Usage limit reached for all Pro models")\n'

for label, needle in (
    ("cost guard", doc_anchor),
    ("agent sorter", sort_anchor),
    ("post-sort queue", order_anchor),
    ("self-test insertion point", test_anchor),
):
    if source.count(needle) != 1:
        raise SystemExit(
            f"Expected one {label} insertion point; found {source.count(needle)}. "
            "No changes made."
        )

agents = config.get("agents")
if not isinstance(agents, list):
    raise SystemExit("config.json has no valid agents list. No changes made.")

name = "cline-ollama-local"
existing = [a for a in agents if a.get("name") == name]
if existing:
    raise SystemExit(
        f"{name} already exists. No changes made; inspect its configuration first."
    )

safety = config.get("safety")
expected_safety = {
    "paid_fallback": False,
    "auto_approve_tools": False,
    "persist_tool_approvals": False,
    "continue_after_user_denial": False,
    "project_mutation_requires_confirmation": True,
}
if not isinstance(safety, dict):
    raise SystemExit("Safety configuration is missing. No changes made.")
for key, expected in expected_safety.items():
    if type(safety.get(key)) is not bool or safety[key] is not expected:
        raise SystemExit(f"Unsafe setting safety.{key}; no changes made.")

templates = [a for a in agents if a.get("name") == "cline-nemotron-3.5"]
if len(templates) != 1:
    raise SystemExit("Expected exactly one Cline CLI template. No changes made.")

template = templates[0]
if template.get("type") != "cline_cli":
    raise SystemExit("The Cline template has an unexpected type. No changes made.")

args = list(template.get("args", []))
if not args:
    raise SystemExit("The Cline template has no arguments. No changes made.")

def positions(flag):
    return [
        i for i, item in enumerate(args)
        if str(item).strip().lower() == flag
    ]

provider_pos = positions("--provider")
model_pos = positions("--model")
approval_pos = positions("--auto-approve")
if any(len(p) != 1 or p[0] + 1 >= len(args)
       for p in (provider_pos, model_pos, approval_pos)):
    raise SystemExit(
        "Expected one provider/model/auto-approve value in the Cline template. "
        "No changes made."
    )

# Use Ollama explicitly, not OpenRouter.
args[provider_pos[0] + 1] = "ollama"
args[model_pos[0] + 1] = "qwen2.5-coder:3b"
args[approval_pos[0] + 1] = "false"

local_config_dir = (root / "cline-ollama-config").resolve()
config_pos = positions("--config")
if len(config_pos) > 1:
    raise SystemExit("Ambiguous --config options in template. No changes made.")
if config_pos:
    if config_pos[0] + 1 >= len(args):
        raise SystemExit("The existing --config value is missing. No changes made.")
    args[config_pos[0] + 1] = str(local_config_dir)
else:
    # args[0] is the Cline CLI entry script; insert the profile option after it.
    args[1:1] = ["--config", str(local_config_dir)]

local_agent = dict(template)
local_agent.update({
    "name": name,
    "label": "Local Ollama coding agent (last resort)",
    "args": args,
    "tier": "local_last_resort",
    "enabled": True,
    "zero_cost_only": True,
    "local_only": True,
    "provider": "ollama",
    "model": "qwen2.5-coder:3b",
    "tags": ["local", "ollama", "coding", "last_resort"],
})
agents.append(local_agent)

# Keep this local route explicit; all other agents retain their settings.
config["agents"] = agents

local_branch = '''    if str(agent.get("name", "")).strip().lower() == "cline-ollama-local":
        if agent.get("zero_cost_only") is not True or agent.get("local_only") is not True:
            return False, "local route is missing its local-only policy"

        raw_args = agent.get("args")
        if not isinstance(raw_args, list):
            return False, "local route arguments are missing"

        def local_flag_value(flag: str) -> str | None:
            indexes = [
                i for i, item in enumerate(raw_args)
                if str(item).strip().lower() == flag
            ]
            if len(indexes) != 1 or indexes[0] + 1 >= len(raw_args):
                return None
            return str(raw_args[indexes[0] + 1]).strip()

        if (
            local_flag_value("--provider") != "ollama"
            or local_flag_value("--model") != "qwen2.5-coder:3b"
            or local_flag_value("--auto-approve") != "false"
        ):
            return False, "local agent must use Ollama qwen2.5-coder:3b with auto-approval disabled"

        local_dir = local_flag_value("--config")
        if not local_dir:
            return False, "isolated local Cline configuration is required"
        if Path(expand_env(local_dir)).resolve() != (APP_DIR / "cline-ollama-config").resolve():
            return False, "local Cline configuration directory does not match the allowlist"

        return True, "local-only Ollama coding route: qwen2.5-coder:3b"

'''

updated = source.replace(doc_anchor, doc_anchor + local_branch, 1)

ordering_helper = '''def put_local_coding_agent_last(
    agents: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Place the local Ollama coding route after all other eligible agents."""
    local = [a for a in agents if a.get("name") == "cline-ollama-local"]
    other = [a for a in agents if a.get("name") != "cline-ollama-local"]
    return other + local


'''
updated = updated.replace(sort_anchor, ordering_helper + sort_anchor, 1)
updated = updated.replace(
    order_anchor,
    "    task_intent = classify_task_intent(task)\n"
    "    agents = sort_agents_for_intent(agents, task_intent)\n"
    "    agents = put_local_coding_agent_last(agents)\n"
    '    lineup_names = " -> ".join(a.get("name") for a in agents)\n',
    1,
)

self_tests = '''    local_test_agent = {
        "name": "cline-ollama-local",
        "type": "cline_cli",
        "zero_cost_only": True,
        "local_only": True,
        "args": [
            "cline", "--config", str(APP_DIR / "cline-ollama-config"),
            "--json", "--provider", "ollama",
            "--model", "qwen2.5-coder:3b",
            "--auto-approve", "false",
        ],
    }
    assert is_zero_cost_agent(local_test_agent)[0]
    local_test_agent["args"] = [
        "cline", "--config", str(APP_DIR / "cline-ollama-config"),
        "--json", "--provider", "openrouter",
        "--model", "qwen2.5-coder:3b",
        "--auto-approve", "false",
    ]
    assert not is_zero_cost_agent(local_test_agent)[0]
    assert [
        agent["name"] for agent in put_local_coding_agent_last([
            {"name": "cline-ollama-local"}, {"name": "cloud-agent"}
        ])
    ] == ["cloud-agent", "cline-ollama-local"]

'''
updated = updated.replace(test_anchor, self_tests + test_anchor, 1)

updated_config = (
    json.dumps(config, indent=2, ensure_ascii=False) + "\n"
).encode("utf-8")
compile(updated, str(orch_path), "exec")
json.loads(updated_config.decode("utf-8"))

stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
orch_backup = root / f"orchestrator.py.pre-local-last-resort-{stamp}.bak"
config_backup = root / f"config.json.pre-local-last-resort-{stamp}.bak"
orch_backup.write_bytes(original_orch)
config_backup.write_bytes(original_config)

try:
    orch_path.write_text(updated, encoding="utf-8", newline="\n")
    config_path.write_bytes(updated_config)
    compile(orch_path.read_text(encoding="utf-8"), str(orch_path), "exec")
    json.loads(config_path.read_text(encoding="utf-8"))
except Exception:
    orch_path.write_bytes(original_orch)
    config_path.write_bytes(original_config)
    raise

print("PATCH APPLIED. Python syntax and JSON validation passed.")
print("Added cline-ollama-local as the last coding-agent route.")
print("Existing direct Ollama text-only recovery remains the final fallback.")
print(f"Orchestrator backup: {orch_backup}")
print(f"Config backup: {config_backup}")
print("No model was launched and no API request was made.")
