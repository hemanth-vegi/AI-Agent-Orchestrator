import ast
from pathlib import Path

source_path = Path(__file__).with_name("orchestrator.py")
source = source_path.read_text(encoding="utf-8-sig")
tree = ast.parse(source)

def find_result_flag_branch(flag):
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not isinstance(test, ast.Call):
            continue
        if not isinstance(test.func, ast.Attribute):
            continue
        if test.func.attr != "get":
            continue
        if not isinstance(test.func.value, ast.Name):
            continue
        if test.func.value.id != "result":
            continue
        if test.args and isinstance(test.args[0], ast.Constant):
            if test.args[0].value == flag:
                found.append(node)
    return found

def has_status_assignment(branch, expected):
    for node in ast.walk(branch):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue

        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        value = node.value
        if not isinstance(value, ast.Constant) or value.value != expected:
            continue

        for target in targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and target.value.id == "state"
                and isinstance(target.slice, ast.Constant)
                and target.slice.value == "status"
            ):
                return True
    return False

def calls_save_state(branch):
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "save_state"
        for node in ast.walk(branch)
    )

def direct_return_two(branch):
    return [
        statement
        for statement in branch.body
        if isinstance(statement, ast.Return)
        and isinstance(statement.value, ast.Constant)
        and statement.value.value == 2
    ]

def classifier_line_after_branch(branch):
    owners = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.end_lineno is not None
        and node.lineno <= branch.lineno
        and node.end_lineno >= branch.end_lineno
    ]
    if not owners:
        return None

    owner = min(owners, key=lambda node: node.end_lineno - node.lineno)
    candidates = [
        node.lineno
        for node in ast.walk(owner)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "classify_agent_response"
        and node.lineno > branch.lineno
    ]
    return min(candidates, default=None)

checks = [
    ("safety_blocked", "stopped_by_safety_guard"),
    ("user_denied", "stopped_by_user_denial"),
]

for flag, expected_status in checks:
    matches = find_result_flag_branch(flag)
    assert matches, f"No if result.get({flag!r}) branch found."

    valid = []
    for branch in matches:
        returns = direct_return_two(branch)
        if not returns:
            continue

        return_line = returns[0].lineno
        classifier_line = classifier_line_after_branch(branch)
        if classifier_line is None or return_line >= classifier_line:
            continue

        if not has_status_assignment(branch, expected_status):
            continue

        if not calls_save_state(branch):
            continue

        save_lines = [
            node.lineno
            for node in ast.walk(branch)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "save_state"
        ]
        if not save_lines or min(save_lines) >= return_line:
            continue

        valid.append((branch.lineno, return_line))

    assert valid, (
        f"{flag}: expected status assignment, saved state, and direct "
        f"return 2 before response classification."
    )
    print(
        f"PASS: {flag} persists {expected_status} and returns 2 "
        "before normal response classification."
    )

print(
    "\nFOCUSED SOURCE REGRESSION PASSED. "
    "This checks control-flow structure, not a full simulated agent run."
)
