import ast
from pathlib import Path

ORCH = Path("orchestrator.py")
src = ORCH.read_text("utf-8-sig")

# The exact line causing the crash is in the run() function's startup banner
bad_line_part = "Agent order: Kiro CLI"
new_line = '        print("Agent order: Curated OpenRouter free -> Direct free providers (Groq/Gemini/Cohere) -> Copilot CLI -> Local Ollama (Vega -> Qwen 2.5 -> Qwen Coder) -> Ollama text-only recovery")'

lines = src.splitlines()
for i, line in enumerate(lines):
    if bad_line_part in line and "print(" in line:
        lines[i] = new_line
        break

ORCH.write_text("\n".join(lines) + "\n", "utf-8")
print("Banner fixed.")