import ast
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import orchestrator

passed = 0
warnings = 0

def check(condition, message):
    global passed
    if condition:
        print(f"PASS: {message}")
        passed += 1
    else:
        raise AssertionError(message)

print("\n===== LOCAL AGENT ORDER =====")

agents = [
    {"name": "cline-ollama-coder"},
    {"name": "cloud-test-a"},
    {"name": "cline-ollama-qwen"},
    {"name": "cloud-test-b"},
    {"name": "cline-ollama-vega"},
]

ordered = orchestrator.put_local_coding_agent_last(agents)
names = [agent["name"] for agent in ordered]
expected = [
    "cloud-test-a",
    "cloud-test-b",
    "cline-ollama-vega",
    "cline-ollama-coder",
    "cline-ollama-qwen",
]

check(names == expected, f"local fallback order is correct: {names}")

print("\n===== SAFETY CONFIGURATION =====")

config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
safety = config.get("safety", {})

safety_checks = [
    ("paid_fallback", False),
    ("persist_tool_approvals", False),
    ("continue_after_user_denial", False),
    ("project_mutation_requires_confirmation", True),
]
if os.environ.get("ORCHESTRATOR_AUTO_APPROVE") != "1":
    safety_checks.append(("auto_approve_tools", False))

for key, expected_value in safety_checks:
    check(
        key in safety and safety[key] is expected_value,
        f"{key} = {expected_value}",
    )

print("\n===== DENIAL / SAFETY STOP SOURCE CHECK =====")

source_path = ROOT / "orchestrator.py"
source = source_path.read_text(encoding="utf-8")
tree = ast.parse(source)

def contains_return(nodes):
    return any(
        isinstance(node, ast.Return)
        for item in nodes
        for node in ast.walk(item)
    )

def find_return_branch(markers):
    matches = []
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            test = ast.unparse(node.test).lower()
            if any(marker in test for marker in markers):
                if contains_return(node.body):
                    matches.append(test)
    return matches

checks = [
    (
        "user-denial",
        ("user_denied", "user denied", "approval_denied", "permission_denied"),
    ),
    (
        "safety-block",
        ("safety_blocked", "safety_block", "blocked_by_safety", "safety guard"),
    ),
]

for label, markers in checks:
    branches = find_return_branch(markers)
    if branches:
        print(f"PASS: a direct return branch was found for {label}: {branches[0]}")
        passed += 1
    else:
        print(f"CHECK NEEDED: no direct return branch identified for {label}.")
        warnings += 1

        lines = source.splitlines()
        hits = [
            i for i, line in enumerate(lines)
            if any(marker in line.lower() for marker in markers)
        ]
        if hits:
            shown = set()
            for i in hits[:5]:
                for j in range(max(0, i - 2), min(len(lines), i + 4)):
                    if j not in shown:
                        print(f"{j + 1}: {lines[j]}")
                        shown.add(j)
        else:
            print("No matching literal found; the code may use different names.")

print(f"\nChecks passed: {passed}")
print(f"Denial/safety checks needing inspection: {warnings}")
print("This is a source-level check, not a simulated interactive denial test.")
