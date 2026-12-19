import py_compile
from pathlib import Path

orch_path = Path(r"C:\Users\heman\AI-Agent-Orchestrator\orchestrator.py")
content = orch_path.read_text(encoding="utf-8")

# 1. Update ACPProcess.__init__
target_init = """class ACPProcess:
    \"\"\"Minimal ACP stdio client for line-delimited JSON-RPC 2.0 servers.\"\"\"
    def __init__(self, command: list[str], cwd: Path, timeout: int = 900):
        self.command = command
        self.cwd = cwd
        self.timeout = timeout
        self.proc: subprocess.Popen[str] | None = None"""

replacement_init = """class ACPProcess:
    \"\"\"Minimal ACP stdio client for line-delimited JSON-RPC 2.0 servers.\"\"\"
    def __init__(
        self,
        command: list[str],
        cwd: Path,
        timeout: int = 900,
        env: dict[str, str] | None = None,
        model: str | None = None,
        provider: str | None = None,
    ):
        self.command = command
        self.cwd = cwd
        self.timeout = timeout
        self.env = env
        self.model = model
        self.provider = provider
        self.proc: subprocess.Popen[str] | None = None"""

assert target_init in content, "target_init not found"
content = content.replace(target_init, replacement_init, 1)

# 2. Update ACPProcess.start
target_start = """    def start(self) -> None:
        if not UI_MODE:
            print("\\nLaunching:", subprocess.list2cmdline(self.command))
        self.proc = subprocess.Popen(
            self.command,
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            close_fds=(os.name != "nt"),
        )"""

replacement_start = """    def start(self) -> None:
        if not UI_MODE:
            print("\\nLaunching:", subprocess.list2cmdline(self.command))
        proc_env = os.environ.copy()
        if self.env:
            proc_env.update(self.env)
        self.proc = subprocess.Popen(
            self.command,
            cwd=str(self.cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            close_fds=(os.name != "nt"),
            env=proc_env,
        )"""

assert target_start in content, "target_start not found"
content = content.replace(target_start, replacement_start, 1)

# 3. Update ACPProcess.run_task
target_run_task = """            self.session_id = session_id
            prompt_result = self.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": task_prompt}],
            })
            text = "".join(self.text_chunks).strip()
            return {"""

replacement_run_task = """            self.session_id = session_id
            if self.model:
                try:
                    self.request("session/set_config_option", {
                        "sessionId": session_id,
                        "configId": "model",
                        "value": self.model,
                    })
                except Exception:
                    pass
            if self.provider:
                try:
                    self.request("session/set_config_option", {
                        "sessionId": session_id,
                        "configId": "provider",
                        "value": self.provider,
                    })
                except Exception:
                    pass

            prompt_result = self.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": task_prompt}],
            })
            text = "".join(self.text_chunks).strip()
            if not text and session_id:
                try:
                    sess_msg_file = Path.home() / ".cline" / "data" / "sessions" / session_id / f"{session_id}.messages.json"
                    if sess_msg_file.exists():
                        m_data = json.loads(sess_msg_file.read_text(encoding="utf-8"))
                        for msg in m_data.get("messages", []):
                            if msg.get("role") == "assistant" and msg.get("metadata", {}).get("displayRole") == "error":
                                for ec in msg.get("content", []):
                                    if ec.get("text"):
                                        self.stderr_lines.append(ec["text"])
                except Exception:
                    pass
            return {"""

assert target_run_task in content, "target_run_task not found"
content = content.replace(target_run_task, replacement_run_task, 1)

# 4. Update client creation in run()
target_client = """        try:
            if agent.get("type") == "cline_cli":
                client = ACPProcess(
                    cline_acp_command(cmd),
                    project,
                    timeout=int(agent.get("timeout_seconds", 900)),
                )
            else:
                client = ACPProcess(cmd, project, timeout=int(agent.get("timeout_seconds", 900)))"""

replacement_client = """        try:
            if agent.get("type") == "cline_cli":
                agent_args = agent.get("args", [])
                agent_prov = None
                agent_mod = None
                if "--provider" in agent_args:
                    idx_p = agent_args.index("--provider")
                    if idx_p + 1 < len(agent_args):
                        agent_prov = agent_args[idx_p + 1]
                if "--model" in agent_args:
                    idx_m = agent_args.index("--model")
                    if idx_m + 1 < len(agent_args):
                        agent_mod = agent_args[idx_m + 1]

                cline_env = {}
                if agent_prov == "gemini":
                    cline_env["CLINE_PROVIDER"] = "gemini"
                    cline_env["CLINE_API_KEY"] = os.environ.get("GEMINI_API_KEY", "")
                elif agent_prov == "groq":
                    cline_env["CLINE_PROVIDER"] = "groq"
                    cline_env["CLINE_API_KEY"] = os.environ.get("GROQ_API_KEY", "")
                elif agent_prov == "openrouter":
                    cline_env["CLINE_PROVIDER"] = "openrouter"
                    cline_env["CLINE_API_KEY"] = os.environ.get("OPENROUTER_API_KEY", "")
                elif agent_prov == "cohere":
                    cline_env["CLINE_PROVIDER"] = "cohere"
                    cline_env["CLINE_API_KEY"] = os.environ.get("COHERE_API_KEY", "")
                elif agent_prov == "ollama":
                    cline_env["CLINE_PROVIDER"] = "ollama"

                if agent_mod:
                    cline_env["CLINE_MODEL"] = agent_mod

                client = ACPProcess(
                    cline_acp_command(cmd),
                    project,
                    timeout=int(agent.get("timeout_seconds", 900)),
                    env=cline_env,
                    model=agent_mod,
                    provider=agent_prov,
                )
            else:
                client = ACPProcess(cmd, project, timeout=int(agent.get("timeout_seconds", 900)))"""

assert target_client in content, "target_client not found"
content = content.replace(target_client, replacement_client, 1)

orch_path.write_text(content, encoding="utf-8")
py_compile.compile(str(orch_path), doraise=True)
print("Successfully patched orchestrator.py and verified compilation!")

