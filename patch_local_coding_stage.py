import copy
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

guard_anchor = '    if "openrouter" not in args:\n'
sort_marker = "def sort_agents_for_intent(agents: list[dict[str, Any]], intent: str) -> list[dict[str, Any]]:\n"
order_anchor = (
    "    task_intent = classify_task_intent(task)\n"
    "    agents = sort_agents_for_intent(agents, task_intent)\n"
    '    lineup_names = " -> ".join(a.get("name") for a in agents)\n'
)
test_anchor = '    assert is_quota_or_provider_failure("Usage limit reached for all Pro models")\n'

anchors = {
    "OpenRouter guard": guard_anchor,
    "agent sorting function": sort_marker,
    "post-sort router sequence": order_anchor,
    "self-test insertion point": test_anchor,
}
for label, needle in anchors.items():
    if source.count(needle) != 1:
        raise SystemExit(
            f"Expected one {label} insertion point, found {source.count(needle)}. No changes made."
        )

if "def put_local_coding_agent_last(" in source:
    raise SystemExit("Local-agent ordering helper already exists. No changes made.")

safety = config.get("safety")
if not isinstance(safety, dict):
    raise SystemExit("Missing safety configuration. No changes made.")

expected_safety = {
    "paid_fallback": False,
    "auto_approve_tools": False,
    "persist_tool_approvals": False,
    "continue_after_user_denial": False,
    "project_mutation_requires_confirmation": True,
}
for key, value in expected_safety.items():
    if type(safety.get(key)) is not bool or safety[key] is not value:
        raise SystemExit(f"Unsafe config: safety.{key} must be {value!r}. No changes made.")

agents = config.get("agents")
if not isinstance(agents, list):
    raise SystemExit("Invalid config: agents must be a list.")

local_name = "cline-ollama-local"
local_model = "qwen2.5-coder:3b"
local_config_dir = (root / "cline-ollama-config").resolve()

matches = [a for a in agents if a.get("name") == local_name]
if len(matches) > 1:
    raise SystemExit("Duplicate local coding-agent entries found. No changes made.")

def arg_value(args, flag):
    positions = [
        i for i, item in enumerate(args)
        if str(item).strip().lower() == flag
    ]
    if len(positions) != 1 or positions[0] + 1 >= len(args):
        return None
    return str(args[positions[0] + 1]).strip()

if matches:
    local_agent = matches[0]
    local_args = local_agent.get("args", [])
    if (
        local_agent.get("type") != "cline_cli"
        or local_agent.get("provider") != "ollama"
        or local_agent.get("model") != local_model
        or arg_value(local_args, "--provider") != "ollama"
        or arg_value(local_args, "--model") != local_model
    ):
        raise SystemExit(
            "An existing cline-ollama-local entry has unexpected settings. No changes made."
        )
    raise SystemExit(
        "The local coding-agent entry already exists. No changes made."
    )

templates = [a for a in agents if a.get("name") == "cline-nemotron-3.5"]
if len(templates) != 1:
    raise SystemExit("Expected one Cline CLI template. No changes made.")

template = templates[0]
if template.get("type") != "cline_cli":
    raise SystemExit("Cline template has the wrong agent type. No changes made.")

args = list(template.get("args", []))
if not args:
    raise SystemExit("Cline template arguments are empty. No changes made.")

provider_positions = [
    i for i, item in enumerate(args)
    if str(item).strip().lower() == "--provider"
]
model_positions = [
    i for i, item in enumerate(args)
    if str(item).strip().lower() == "--model"
]
approval_positions = [
    i for i, item in enumerate(args)
    if str(item).strip().lower() == "--auto-approve"
]

if (
    len(provider_positions) != 1
    or len(model_positions) != 1
    or len(approval_positions) != 1
):
    raise SystemExit(
        "Cline template must have exactly one provider, model and auto-approve flag."
    )

args[provider_positions[0] + 1] = "ollama"
args[model_positions[0] + 1] = local_model
args[approval_positions[0] + 1] = "false"

config_positions = [
    i for i, item in enumerate(args)
    if str(item).strip().lower() == "--config"
]
if config_positions:
    if len(config_positions) != 1 or config_positions[0] + 1 >= len(args):
        raise SystemExit("Invalid existing Cline --config arguments.")
    args[config_positions[0] + 1] = str(local_config_dir)
else:
    # args[0] is the Cline executable/script path. Insert the isolated
    # configuration directory immediately after it.
    args[1:1] = ["--config", str(local_config_dir)]

local_agent = copy.deepcopy(template)
local_agent.update({
    "name": local_name,
    "label": "Local Ollama coding agent (last coding stage)",
    "args": args,
    "tier": "local_last_resort",
    "enabled": True,
    "zero_cost_only": True,
    "local_only": True,
    "provider": "ollama",
    "model": local_model,
    "tags": ["local", "ollama", "coding", "last_resort"],
})
agents.append(local_agent)

config["agents"] = agents
ollama_settings = config.setdefault("ollama", {})
ollama_settings["role"] = (
    "Local Ollama coding is handled by cline-ollama-local after eligible cloud routes; "
    "the direct Ollama API remains the final text-only recovery-plan fallback."
)

local_guard = '''    if str(agent.get("name", "")).strip().lower() == "cline-ollama-local":
        if agent.get("zero_cost_only") is not True or agent.get("local_only") is not True:
            return False, "local route is missing explicit local-only policy"

        provider = arg_value = args
        provider_positions = [i for i, value in enumerate(provider) if value == "--provider"]
        model_positions = [i for i, value in enumerate(provider) if value == "--model"]
        config_positions = [i for i, value in enumerate(provider) if value == "--config"]
        approval_positions = [i for i, value in enumerate(provider) if value == "--auto-approve"]

        if any(len(items) != 1 for items in (
            provider_positions, model_positions, config_positions, approval_positions
        )):
            return False, "local route flags are missing or ambiguous"

        indexes = [
            provider_positions[0], model_positions[0],
            config_positions[0], approval_positions[0],
        ]
        if any(index + 1 >= len(provider) for index in indexes):
            return False, "local route flag value is missing"

        if (
            provider[provider_positions[0] + 1] != "ollama"
            or provider[model_positions[0] + 1] != "qwen2.5-coder:3b"
            or provider[approval_positions[0] + 1] != "false"
        ):
            return False, "local route must use Ollama qwen2.5-coder:3b with approvals enabled"

        configured_dir = Path(
            expand_env(str(raw_args[config_positions[0] + 1]))
        ).resolve()
        expected_dir = (APP_DIR / "cline-ollama-config").resolve()
        if configured_dir != expected_dir:
            return False, "local route is not using its isolated Cline configuration"

        return True, "explicit local Ollama route: qwen2.5-coder:3b"

'''

# Insert the dedicated local guard before the generic OpenRouter-only check.
updated_source = source.replace(guard_anchor, local_guard + guard_anchor, 1)

ordering_helper = '''def put_local_coding_agent_last(
    agents: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep the local Ollama coding agent after all eligible cloud agents."""
    local = [agent for agent in agents if agent.get("name") == "cline-ollama-local"]
    others = [agent for agent in agents if agent.get("name") != "cline-ollama-local"]
    return others + local


'''
updated_source = updated_source.replace(sort_marker, ordering_helper + sort_marker, 1)

updated_source = updated_source.replace(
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
            "cline",
            "--config", str(APP_DIR / "cline-ollama-config"),
            "--json", "--provider", "ollama",
            "--model", "qwen2.5-coder:3b",
            "--auto-approve", "false",
        ],
    }
    assert is_zero_cost_agent(local_test_agent)[0]
    wrong_local_agent = copy.deepcopy(local_test_agent)
    wrong_local_agent["args"] = [
        "cline", "--config", str(APP_DIR / "cline-ollama-config"),
        "--json", "--provider", "openrouter",
        "--model", "qwen2.5-coder:3b",
        "--auto-approve", "false",
    ]
    assert not is_zero_cost_agent(wrong_local_agent)[0]
    assert [
        agent["name"] for agent in put_local_coding_agent_last([
            {"name": "cline-ollama-local"}, {"name": "cloud-agent"}
        ])
    ] == ["cloud-agent", "cline-ollama-local"]

'''
updated_source = updated_source.replace(test_anchor, self_tests + test_anchor, 1)

# A local test uses copy.deepcopy; ensure copy is imported in the orchestrator.
if "import copy\n" not in updated_source:
    import_anchor = "import argparse\n"
    if updated_source.count(import_anchor) != 1:
        raise SystemExit("Could not safely add the copy import. No changes made.")
    updated_source = updated_source.replace(import_anchor, import_anchor + "import copy\n", 1)

compile(updated_source, str(orch_path), "exec")
updated_config = (
    json.dumps(config, indent=2, ensure_ascii=False) + "\n"
).encode("utf-8")
json.loads(updated_config.decode("utf-8"))

stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
orch_backup = root / f"orchestrator.py.pre-local-cline-stage-{stamp}.bak"
config_backup = root / f"config.json.pre-local-cline-stage-{stamp}.bak"
orch_backup.write_bytes(original_orch)
config_backup.write_bytes(original_config)

try:
    orch_path.write_text(updated_source, encoding="utf-8", newline="\n")
    config_path.write_bytes(updated_config)
    compile(orch_path.read_text(encoding="utf-8"), str(orch_path), "exec")
    json.loads(config_path.read_text(encoding="utf-8"))
except Exception:
    orch_path.write_bytes(original_orch)
    config_path.write_bytes(original_config)
    raise

print("PATCH APPLIED. Python syntax and JSON validation passed.")
print("Added cline-ollama-local as the final coding-agent route.")
print("The existing Ollama text-only recovery remains the final fallback.")
print(f"Orchestrator backup: {orch_backup}")
print(f"Config backup: {config_backup}")
print("No AI agent was launched and no model request was made.")
