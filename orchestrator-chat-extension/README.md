# Orchestrator Chat

This VS Code sidebar starts the repository's existing `orchestrator.py`. It
does not call providers directly or implement a second router. The orchestrator
retains its configured routing, failover, handoff, safety checks, run history,
and final local Ollama recovery behavior.

## Launch the extension

From PowerShell:

```powershell
cd C:\Users\heman\AI-Agent-Orchestrator\orchestrator-chat-extension
npm install
npm test
code .
```

In the extension project window, press **F5** and select **Run Orchestrator
Chat Extension** if asked. In the Extension Development Host, select
**Orchestrator Chat** from the Activity Bar.

## Configure and run a task

The defaults point to:

- Orchestrator script: `C:\Users\heman\AI-Agent-Orchestrator\orchestrator.py`
- Target project: `C:\Users\heman\AI-Agent-Workspace`
- Python executable: `python`

Change **Orchestrator Chat: Python Path**, **Orchestrator Chat: Orchestrator
Path**, or **Orchestrator Chat: Project Path** in VS Code Settings if your paths
differ. Type a task in the sidebar and send it. The extension starts the Python
CLI using an argument array, without a shell and without `--confirm`. It waits
for the CLI's actual `APPLY` prompt and asks you to confirm the target
workspace before starting.

The active file is not sent unless you turn on the **+ Active file** chip above
the message box. While it is on, each message includes the full buffer, with
unsaved edits. The text is bounded and redacted before it reaches the backend.
Credential and private-key paths are excluded. If the task fails over to a
different agent after the buffer was sent, **Auto-Approve Safe** passes it on.
**Ask First** asks in the chat for that specific agent: send the buffer once,
continue without it, or stop the task.

Use the **+** attachment menu for workspace files, files selected from anywhere
on the computer, read-only folder context, opening an external file, or opening
a folder as a workspace. The folder action asks whether VS Code should open a
new window or replace the current one. These selections are explicit; the
extension does not scan the computer.

Command Palette commands **Orchestrator Chat: Open File** and **Orchestrator
Chat: Open Folder as Workspace** provide the same native dialogs.

PDFs and images open through VS Code's registered editor. Text and source files
open as text documents. Attachments are limited to bounded UTF-8 text and
supported images; binary files are skipped instead of being sent as garbled
text.

Code blocks provide Copy, Insert, Apply, and Run actions. Apply always asks
where the code should go: replace the current selection, replace the active
buffer, open a separate unsaved document, or save a new file. Replacements
change the editor buffer without saving it and open a before/after diff; review
the diff and save in VS Code when ready. Run shows the command and asks for
one-time approval before sending it to the integrated terminal.
`@terminal` includes bounded, redacted output only from the latest command run
through that approved action when VS Code shell integration is available; it
does not read unrelated terminal history.

While a run is active, the activity card above the answer lists each step as it
happens, and the strip above the message box shows the model and the tokens used
by this turn and this chat. A `~` marks a count that is still an estimate. When
the run ends, the card collapses to one line; click it to see the steps again.
Raw output is behind **Logs** in the footer.

The **Files Changed** card opens each file or its diff. Files that were held for
review also offer **Accept** and **Revert**. An accepted file can be reverted
until the next message is sent, unless it was edited in the meantime. Native CLI
agents write to disk directly, so their files offer only **Open** and **Diff**.

Each tool request appears inline in the chat with the orchestrator-provided
details and one-time choices. Choose one action or deny it; the buttons disable
after a choice. Persistent approvals are excluded. Safety blocks and user
denials keep the orchestrator's existing stop-without-failover behavior.

The orchestrator emits a flushed `ORCHESTRATOR_EVENT` JSON marker immediately
before its permission `input()` call. The extension matches that marker to the
following prompt, bridges the selected response to stdin, and denies any
unmarked tool prompt rather than guessing that approval was requested.

Live orchestrator output and actual status messages are visible in the
sidebar. On completion, it displays the saved run status, agent outcomes,
final agent response, workspace status, and diff summary. The underlying run
continues to use `state/latest.json` and `logs/`.

Sessions are saved in VS Code workspace state and can be restored, renamed,
deleted with confirmation, and exported. Each sent message starts a new
orchestrator run. For continuity, the most recent eight user and assistant
turns are passed as context, with each turn capped at 3,000 characters. Within
an individual run, the existing orchestrator preserves the original task and
handoff context across agent failover.

## Cost and safety

The current `config.json` has `paid_fallback: false`; the orchestrator's
zero-cost route guard remains authoritative. Its cloud routes still depend on
the provider account being eligible for free/included usage. Verify your
provider entitlements before starting a task. The extension neither reads nor
displays API keys and rejects credential-like chat text.

Configured Cline CLI routes are launched through Cline's ACP interface with
`--auto-approve false`, so tool requests use the same one-time ACP approval
flow as other agents rather than the previous JSON runner's `-y` option. The
orchestrator serializes CLI runs with an OS-level lock so concurrent invocations
cannot overwrite the shared `latest.json`.

The Stop button terminates the Orchestrator process tree on Windows and falls
back to the direct process handle if tree termination is unavailable. An
approved action may already have changed files before cancellation takes
effect; inspect the final run state and diff.

## Offline validation

```powershell
npx tsc --noEmit -p .
$env:PYTHONDONTWRITEBYTECODE = '1'
python ..\orchestrator.py --self-test
```

The extension integration tests copy the orchestrator into temporary
directories and use local ACP fixtures with no network/provider access. Run
them from a temporary TypeScript output directory to avoid replacing the
extension's existing `out` files. The legacy `mock_orchestrator.py` file is
retained from the earlier UI demo and is not used for production execution.
