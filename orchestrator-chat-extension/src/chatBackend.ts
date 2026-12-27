import { spawn, type ChildProcess } from "node:child_process";
import { mkdir, readFile, rename, stat, writeFile, unlink } from "node:fs/promises";
import * as fsSync from "node:fs";
import * as path from "node:path";
import * as os from "node:os";
import * as crypto from "node:crypto";
import { describeAgentStep, describeTarget, STARTING_STEP_ID } from "./liveTurn";
import { terminateChildProcessTree } from "./processControl";

const MAX_OUTPUT_CHARS = 1_000_000;
const TELEMETRY_LINES = /^\{"type": ?"(?:agent_step|text_delta|token_usage|answer_reset)"[^\n]*\n/gm;
const SECRET_PATTERNS = [
  /(--?(?:api[_-]?key|access[_-]?token|secret|password|authorization)\s+)\S+/gi,
  /\bsk-or-v1-[A-Za-z0-9_-]{10,}\b/gi,
  /\bsk-[A-Za-z0-9_-]{16,}\b/gi,
  /\bgh[pousr]_[A-Za-z0-9]{20,}\b/gi,
  /\bgithub_pat_[A-Za-z0-9_]{20,}\b/gi,
  /\bAIza[0-9A-Za-z_-]{20,}\b/g,
  /\bAKIA[0-9A-Z]{16}\b/gi,
  /\bya29\.[0-9A-Za-z_-]{20,}\b/g,
  /\bxox[baprs]-[0-9A-Za-z-]{10,}\b/gi,
  /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
  /\b[A-Z0-9_]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|AUTHORIZATION|SECRET[_-]?KEY|PASSWORD)\s*[:=]\s*["']?[\w./+=-]{8,}["']?/gi,
  /\b(?:api[_-]?key|access[_-]?token|authorization)\s*[:=]\s*["']?[\w./+=-]{8,}["']?/gi,
  /\bBearer\s+[A-Za-z0-9._~+/-]{12,}/gi,
];

const INPUT_PROMPTS = [
  { type: "start" as const, expression: /Type APPLY to (?:start|resume)[^\r\n]*:/ },
  { type: "tool" as const, expression: /Choose a one-time approval number, or press Enter to deny:/ },
  { type: "legacy-tool" as const, expression: /Approve\? \[y\/N\]:/ },
];
const PERMISSION_EVENT_PREFIX = "ORCHESTRATOR_EVENT:";

export type ApprovalChoice = {
  index: number;
  label: string;
  kind: string;
};

export type ApprovalRequest = {
  kind: "start" | "tool";
  title: string;
  detail: string;
  choices: ApprovalChoice[];
};

export type ActivityStepKind =
  | "thinking"
  | "read"
  | "create"
  | "edit"
  | "delete"
  | "run"
  | "progress"
  | "route"
  | "failover"
  | "info";

export interface ActivityStep {
  id: string;
  kind: ActivityStepKind;
  label: string;
  /** Short secondary text, such as the model id or the failure reason. */
  detail?: string;
  path?: string;
  outsideWorkspace?: boolean;
  command?: string;
  exitCode?: number;
  outputPreview?: string;
  status: "running" | "done" | "error" | "warning";
  elapsedMs?: number;
  timestamp?: string;
}

export type DerivedStatusKind =
  | "idle"
  | "running"
  | "approval_needed"
  | "review_pending"
  | "stale_lock"
  | "stopped_by_safety_guard"
  | "stopped_by_user_denial"
  | "cancelled"
  | "failed";

export interface DerivedDiagnosticBanner {
  severity: "warning" | "error";
  title: string;
  reason: string;
  detail?: string;
  runId?: string;
  timestamp?: string;
  canReset: boolean;
}

export interface DerivedOrchestratorState {
  kind: DerivedStatusKind;
  rawStatus: string;
  statusBarText: string;
  statusBarBg?: "warning" | "error";
  footerText: string;
  tooltip: string;
  isStale: boolean;
  banner?: DerivedDiagnosticBanner;
}

export interface ActiveModelEvent {
  agent: string;
  label: string;
  provider: string;
  model: string;
}

export interface FailoverEvent {
  fromAgent: string;
  fromProvider: string;
  fromModel: string;
  toAgent: string;
  toProvider: string;
  toModel: string;
  toLabel: string;
  statusCode?: number;
  reason: string;
}

export interface TokenUsageEvent {
  agent: string;
  provider: string;
  model: string;
  promptTokens: number;
  completionTokens: number;
  totalTokens: number;
  /** Only a "final" event is a finished request; the others are running estimates of the same request. */
  phase: "preflight" | "streaming" | "final";
  estimated: boolean;
}

export interface ProviderErrorEvent {
  agent: string;
  provider: string;
  model: string;
  statusCode?: number;
  category: string;
  reason: string;
}

export interface ConfigModelOption {
  id: string;
  label: string;
  provider: string;
  model: string;
  tier?: string;
}

export function loadEnabledModelsFromConfig(orchestratorScript: string): ConfigModelOption[] {
  try {
    const configPath = path.join(path.dirname(path.resolve(orchestratorScript)), "config.json");
    const raw = fsSync.readFileSync(configPath, "utf8").replace(/^\uFEFF/, "");
    const parsed = JSON.parse(raw) as { agents?: unknown };
    if (!parsed || !Array.isArray(parsed.agents)) {
      return [];
    }
    const models: ConfigModelOption[] = [];
    for (const entry of parsed.agents) {
      if (!entry || typeof entry !== "object") continue;
      const agent = entry as Record<string, unknown>;
      if (agent.enabled !== true) continue;
      const id = String(agent.name || "").trim();
      if (!id) continue;
      const label = String(agent.label || id).trim();
      let provider = typeof agent.provider === "string" ? agent.provider.trim() : "";
      let model = typeof agent.model === "string" ? agent.model.trim() : "";
      if (Array.isArray(agent.args)) {
        for (let i = 0; i < agent.args.length - 1; i++) {
          const arg = String(agent.args[i]);
          const next = String(agent.args[i + 1]).trim();
          if (!provider && arg === "--provider") provider = next;
          if (!model && arg === "--model") model = next;
        }
      }
      models.push({
        id,
        label,
        provider,
        model,
        ...(typeof agent.tier === "string" && agent.tier.trim() ? { tier: agent.tier.trim() } : {}),
      });
    }
    return models;
  } catch {
    return [];
  }
}

export interface OrchestratorRunOptions {
  pythonExecutable: string;
  orchestratorScript: string;
  projectPath: string;
  task: string;
  autoApprove?: boolean;
  confirm?: boolean;
  projectDir?: string;
  chatMode?: "agent" | "ask";
  executionMode?: "interactive" | "plan";
  optimizeTier?: "standard" | "high" | "max";
  preferredAgent?: string;
  permissions?: "manual" | "auto" | "safe_auto";
  contextFiles?: string;
  activeFile?: unknown;
  activeEditorBufferIncluded?: boolean;
  attachedFiles?: unknown[];
  conversationHistory?: Array<{ role: "user" | "assistant"; content: string }>;
  uiMode?: boolean;
  stagedReview?: boolean;
  wasCancelled?: () => boolean;
  processRef?: (process: ChildProcess) => void;
  onBackendInfo?: (info: { backendPath: string; sha256: string }) => void;
  onActiveModel?: (info: ActiveModelEvent) => void;
  onFailover?: (event: FailoverEvent) => void;
  onTokenUsage?: (usage: TokenUsageEvent) => void;
  onProviderError?: (error: ProviderErrorEvent) => void;
  onFilesChanged?: (files: ChangedFile[]) => void;
  onStageFile?: (filePath: string, content: string) => void;
  onActivityStep?: (step: ActivityStep) => void;
  onOutput?: (text: string) => void;
  onStatus?: (status: string) => void;
  onTargetDestination?: (summary: string) => void;
  onAgentProgress?: (summary: string) => void;
  onTargetVerified?: (summary: string) => void;
  onTextChunk?: (chunk: string) => void;
  /** Raw model text as it is generated. The cleaned text follows through onTextChunk. */
  onTextDelta?: (delta: string) => void;
  /** The text so far was a working step and does not belong to the answer. */
  onAnswerReset?: () => void;
  onToolPrompt?: (prompt: { id: string; command: string }) => Promise<boolean>;
  onEditorBufferHandoff?: (request: { agent: string; provider: string; model: string; file: string }) => Promise<"send" | "omit" | "stop">;
  onApproval: (request: ApprovalRequest) => Promise<number | null>;
}

export function cleanAssistantChatText(text: string): string {
  if (!text) return "";
  return text
    .replace(/^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)[^\r\n]*/gim, "")
    .replace(/^\s*(?:Target project:|Agent order:|Orchestrator files\/logs remain under:|Paid fallback:|Safety:)[^\r\n]*/gim, "")
    .trim();
}

export type ChangedFile = {
  path: string;
  status: string;
  additions?: number;
  deletions?: number;
  outsideWorkspace?: boolean;
  displayPath?: string;
  /** "pending" is staged and not on disk yet. Absent when there is nothing to accept or revert. */
  review?: "pending" | "accepted" | "reverted";
  /** An accepted file whose earlier content can still be restored. */
  undoable?: boolean;
};

/**
 * Returns true when an absolute path points outside the active workspace root.
 * Relative paths are treated as inside the workspace.
 */
export function isPathOutsideWorkspace(filePath: string, workspaceRoot?: string): boolean {
  const raw = String(filePath || "").trim();
  if (!raw || !workspaceRoot || !workspaceRoot.trim()) {
    return false;
  }
  if (!path.isAbsolute(raw)) {
    return false;
  }
  const normRoot = path.resolve(workspaceRoot.trim());
  const normFile = path.resolve(raw);
  const cmpRoot = process.platform === "win32" ? normRoot.toLowerCase() : normRoot;
  const cmpFile = process.platform === "win32" ? normFile.toLowerCase() : normFile;
  if (cmpFile === cmpRoot) {
    return false;
  }
  const rel = path.relative(cmpRoot, cmpFile);
  return rel.startsWith("..") || path.isAbsolute(rel);
}

/**
 * Formats a file path for transparent display: relative inside the active
 * workspace, or full absolute path when outside the workspace.
 */
export function formatDisplayFilePath(filePath: string, workspaceRoot?: string): {
  displayPath: string;
  outsideWorkspace: boolean;
} {
  const raw = String(filePath || "").trim();
  if (!raw) {
    return { displayPath: "", outsideWorkspace: false };
  }
  const outside = isPathOutsideWorkspace(raw, workspaceRoot);
  if (outside) {
    return { displayPath: path.resolve(raw), outsideWorkspace: true };
  }
  if (path.isAbsolute(raw) && workspaceRoot && workspaceRoot.trim()) {
    const rel = path.relative(path.resolve(workspaceRoot.trim()), path.resolve(raw));
    if (rel && !rel.startsWith("..") && !path.isAbsolute(rel)) {
      return { displayPath: rel, outsideWorkspace: false };
    }
  }
  return { displayPath: raw, outsideWorkspace: false };
}

/**
 * Normalizes a changed-file path for existence checks and de-duplication.
 * Absolute paths are used as-is (never joined under the workspace root);
 * only relative paths are resolved against the workspace root.
 */
export function normalizeChangedFilePath(filePath: string, workspaceRoot?: string): string {
  const raw = String(filePath || "").trim();
  if (!raw) {
    return "";
  }
  if (path.isAbsolute(raw)) {
    return path.normalize(raw);
  }
  if (workspaceRoot && workspaceRoot.trim()) {
    return path.normalize(path.join(workspaceRoot.trim(), raw));
  }
  return path.normalize(raw);
}

function changedPathKey(normalizedPath: string): string {
  return process.platform === "win32" ? normalizedPath.toLowerCase() : normalizedPath;
}

/**
 * De-duplicates a changed-file list by normalized path (last entry wins,
 * preserving diff line counts when present on the prior entry).
 * Backslash/forward-slash and case differences on Windows are one file.
 */
export function dedupeChangedFiles(files: ChangedFile[], workspaceRoot?: string): ChangedFile[] {
  const result: ChangedFile[] = [];
  const seen = new Map<string, number>();
  for (const file of Array.isArray(files) ? files : []) {
    if (!file || typeof file.path !== "string" || !file.path.trim()) {
      continue;
    }
    const normalized = normalizeChangedFilePath(file.path, workspaceRoot);
    const status = String(file.status || "changed");
    const key = changedPathKey(normalized);
    const existingIndex = seen.get(key);
    const merged: ChangedFile = {
      path: normalized,
      status,
      ...(typeof file.additions === "number" ? { additions: file.additions } : {}),
      ...(typeof file.deletions === "number" ? { deletions: file.deletions } : {}),
      ...(typeof file.outsideWorkspace === "boolean" ? { outsideWorkspace: file.outsideWorkspace } : {}),
      ...(typeof file.displayPath === "string" ? { displayPath: file.displayPath } : {}),
      ...(file.review ? { review: file.review, undoable: file.undoable === true } : {}),
    };
    if (existingIndex !== undefined) {
      const prev = result[existingIndex];
      result[existingIndex] = {
        ...prev,
        ...merged,
      };
      continue;
    }
    seen.set(key, result.length);
    result.push(merged);
  }
  return result;
}

/** Backend statuses that can go stale once staged files are written to disk. */
const STALE_FILE_STATUSES = new Set(["missing", "not_found", "gone"]);

/**
 * Re-resolves changed-file entries for display: paths are normalized (absolute
 * paths stay absolute), duplicates collapse to one entry, a stale "missing"
 * status is upgraded to "created" once the file exists on disk, and outside-
 * workspace metadata is attached so the UI always renders full paths clearly.
 */
export function resolveChangedFileStatuses(
  files: ChangedFile[],
  workspaceRoot?: string,
  existsCheck?: (absolutePath: string) => boolean,
): ChangedFile[] {
  const exists =
    existsCheck ??
    ((absolutePath: string) => {
      try {
        return fsSync.existsSync(absolutePath);
      } catch {
        return false;
      }
    });
  return dedupeChangedFiles(files, workspaceRoot).map((file) => {
    const status =
      STALE_FILE_STATUSES.has(String(file.status || "").toLowerCase()) && exists(file.path)
        ? "created"
        : file.status;
    const { displayPath, outsideWorkspace } = formatDisplayFilePath(file.path, workspaceRoot);
    return {
      ...file,
      status,
      displayPath: file.displayPath || displayPath,
      outsideWorkspace: file.outsideWorkspace ?? outsideWorkspace,
    };
  });
}

const DESTRUCTIVE_COMMAND_PATTERNS = [
  /\brm\s+-[a-z]*r[a-z]*f\b/i,
  /\brm\s+-[a-z]*f[a-z]*r\b/i,
  /\brmdir\s+\/s\b/i,
  /\brd\s+\/s\b/i,
  /\bdel\s+(?:\/[a-z]+\s+)*\/[sqf]/i,
  /\bremove-item\b[^\r\n]*-(?:recurse|force)\b/i,
  /\bgit\s+(?:reset\s+--hard|clean\s+-[a-z]*f|push\s+(?:--force|-f)\b|checkout\s+--\s+\.|branch\s+-D\b)/i,
  /\b(?:format|diskpart|cipher\s+\/w|reg\s+delete|sc\s+delete)\b/i,
  /\b(?:drop\s+(?:table|database|schema)|truncate\s+table)\b/i,
  /\b(?:shutdown|reboot|stop-computer|restart-computer)\b/i,
  /\bcurl\b[^\r\n]*\|\s*(?:sh|bash|pwsh|powershell)\b/i,
  /\biwr\b[^\r\n]*\|\s*iex\b/i,
];

const WRITE_ACTION_HINT = /\b(?:write|create|edit|modify|delete|remove|rename|move|append|save|overwrite|mkdir|unlink|set-content|out-file|add-content|copy-item|move-item|new-item)\b|>>?|file:/i;

/**
 * Classifies whether a tool/command request is safe to auto-approve under
 * "Auto-Approve Safe" policy or must pause for explicit user confirmation.
 */
export function classifyToolActionRisk(
  command: string,
  workspaceRoot?: string,
): { requiresApproval: boolean; reason?: string; outsideWorkspace?: boolean } {
  const text = String(command || "").trim();
  if (!text) {
    return { requiresApproval: true, reason: "Empty or unrecognized tool request." };
  }
  for (const pattern of DESTRUCTIVE_COMMAND_PATTERNS) {
    if (pattern.test(text)) {
      return {
        requiresApproval: true,
        reason: "Destructive command detected — requires explicit approval.",
      };
    }
  }
  // Detect explicit Windows or POSIX absolute paths outside the active workspace on write-like actions
  if (workspaceRoot && workspaceRoot.trim() && WRITE_ACTION_HINT.test(text)) {
    const winPaths = text.match(/[A-Za-z]:\\[^\s"'`<>|*?]+/g) || [];
    for (const candidate of winPaths) {
      const cleaned = candidate.replace(/[.,;:)\]]+$/, "");
      if (isPathOutsideWorkspace(cleaned, workspaceRoot)) {
        return {
          requiresApproval: true,
          outsideWorkspace: true,
          reason: `Write outside active workspace: ${cleaned}`,
        };
      }
    }
  }
  return { requiresApproval: false };
}

/**
 * True for a run that ended normally and only left staged files for the user to accept or revert.
 * A run that stopped at an approval prompt has `pending_approval`; a crashed one still says "running".
 */
export function isStagedReviewPause(state: Record<string, unknown>): boolean {
  return String(state.status ?? "").trim().toLowerCase() === "needs_user"
    && !state.pending_approval
    && stagedFilesOf(state).length > 0;
}

function stagedFilesOf(state: Record<string, unknown>): string[] {
  const attempts = Array.isArray(state.attempts) ? (state.attempts as Array<Record<string, unknown> | null>) : [];
  return attempts.flatMap((attempt) => (Array.isArray(attempt?.staged_files) ? attempt.staged_files.map(String) : []));
}

/**
 * Single source of truth for deriving BOTH the bottom-right VS Code status bar
 * item and the webview footer/diagnostic banner from `state/latest.json` and
 * the active in-process run flag.
 */
export function deriveOrchestratorState(
  rawState: Record<string, unknown> | null | undefined,
  options: {
    isBusy: boolean;
    isProcessAliveFn?: (pid: number) => boolean;
    nowMs?: number;
    /** False when this window holds no staged files, for example after a reload. */
    hasStagedChanges?: boolean;
  },
): DerivedOrchestratorState {
  const aliveFn = options.isProcessAliveFn ?? ((pid: number) => Number.isInteger(pid) && pid > 0);
  const nowMs = options.nowMs ?? Date.now();
  if (!rawState || typeof rawState !== "object") {
    return {
      kind: options.isBusy ? "running" : "idle",
      rawStatus: options.isBusy ? "running" : "idle",
      statusBarText: options.isBusy ? "$(sync~spin) Orchestrator: Starting" : "$(check) Orchestrator: Idle",
      statusBarBg: options.isBusy ? "warning" : undefined,
      footerText: options.isBusy ? "Starting..." : "Ready.",
      tooltip: options.isBusy
        ? "Orchestrator is preparing the next agent."
        : "Orchestrator: Idle\nNo active or recent runs recorded.",
      isStale: false,
    };
  }

  const rawStatus = typeof rawState.status === "string" ? rawState.status.trim().toLowerCase() : "idle";
  const activeAgent = typeof rawState.active_agent === "string" && rawState.active_agent.trim()
    ? rawState.active_agent.trim()
    : undefined;
  const pid = Number(rawState.pid);
  const processAlive = Number.isFinite(pid) && pid > 0 ? aliveFn(pid) : false;
  const attempts = Array.isArray(rawState.attempts) ? (rawState.attempts as Array<Record<string, unknown>>) : [];
  const lastAttempt = attempts.length > 0 ? attempts[attempts.length - 1] : undefined;
  const latestEvent = (rawState.latest_event && typeof rawState.latest_event === "object")
    ? (rawState.latest_event as Record<string, unknown>)
    : undefined;
  const attemptNum = typeof rawState.active_attempt_number === "number"
    ? rawState.active_attempt_number
    : attempts.length + 1;
  const runId = typeof rawState.run_id === "string" ? rawState.run_id : undefined;
  const eventTimestamp = (typeof latestEvent?.timestamp === "string" && latestEvent.timestamp)
    || (typeof rawState.heartbeat_at === "string" && rawState.heartbeat_at)
    || (typeof rawState.finished_at === "string" && rawState.finished_at)
    || undefined;
  const targetFile = typeof rawState.target_file === "string" ? rawState.target_file : undefined;
  const projectPath = typeof rawState.project_path === "string" ? rawState.project_path : undefined;

  if (rawStatus === "running" && processAlive && options.isBusy) {
    if (activeAgent) {
      let elapsedLine = "";
      if (typeof rawState.active_agent_started_at === "string") {
        const startMs = Date.parse(rawState.active_agent_started_at);
        if (Number.isFinite(startMs)) {
          elapsedLine = `\n- **Running Duration:** ${Math.max(0, Math.round((nowMs - startMs) / 1000))}s`;
        }
      }
      const targetLine = targetFile
        ? `\n- **Target File:** \`${targetFile}\``
        : projectPath
          ? `\n- **Working Directory:** \`${projectPath}\``
          : "";
      return {
        kind: "running",
        rawStatus,
        statusBarText: `$(sync~spin) Orchestrator: ${activeAgent} (Attempt ${attemptNum})`,
        statusBarBg: "warning",
        footerText: `Running ${activeAgent} (Attempt ${attemptNum})`,
        tooltip: `### Orchestrator: Active Run \`${runId || "latest"}\`\n\n- **Executing Agent:** \`${activeAgent}\` (Attempt ${attemptNum})\n- **Status:** \`RUNNING\`${elapsedLine}${targetLine}\n\n*Click for actions (Timeline, Reset State, Chat).*`,
        isStale: false,
      };
    }
    return {
      kind: "running",
      rawStatus,
      statusBarText: "$(sync~spin) Orchestrator: Starting",
      statusBarBg: "warning",
      footerText: "Starting...",
      tooltip: "The orchestrator has started and is preparing the next agent.\nClick for actions.",
      isStale: false,
    };
  }

  if (rawStatus === "running" && !processAlive) {
    const reason = `Saved state recorded 'running' (run ${runId || "latest"}), but process PID ${Number.isFinite(pid) && pid > 0 ? pid : "unknown"} is no longer active.`;
    return {
      kind: "stale_lock",
      rawStatus,
      statusBarText: "$(warning) Orchestrator: Stale Lock (Reset)",
      statusBarBg: "warning",
      footerText: "Stale lock — reset state",
      tooltip: `${reason}\nClick to reset state.`,
      isStale: true,
      banner: {
        severity: "warning",
        title: "Stale Run Lock Detected",
        reason,
        runId,
        timestamp: eventTimestamp,
        canReset: true,
      },
    };
  }

  if (rawStatus === "stopped_by_safety_guard") {
    const isStale = !options.isBusy && !processAlive;
    const reason = (typeof latestEvent?.sanitized_reason === "string" && latestEvent.sanitized_reason.trim())
      || (typeof lastAttempt?.error === "string" && lastAttempt.error.trim())
      || (typeof rawState.error === "string" && rawState.error.trim())
      || "A command was blocked by the safety guard and the run stopped without switching agents.";
    const agentName = (typeof latestEvent?.agent_name === "string" && latestEvent.agent_name)
      || (typeof lastAttempt?.agent === "string" && lastAttempt.agent)
      || undefined;
    const detail = agentName ? `Agent: ${agentName}` : undefined;
    return {
      kind: "stopped_by_safety_guard",
      rawStatus,
      statusBarText: isStale
        ? "$(shield) Orchestrator: Blocked by Safety (Stale)"
        : "$(shield) Orchestrator: Blocked by Safety",
      statusBarBg: "error",
      footerText: isStale ? "Blocked by Safety (stale)" : "Blocked by Safety",
      tooltip: `${isStale ? "Previous run" : "Run"} stopped by safety guard: ${redactSecrets(reason)}\nClick for actions / Reset State.`,
      isStale,
      banner: {
        severity: "error",
        title: isStale
          ? "Stale State: Previous Run Blocked by Safety Guard"
          : "Blocked by Safety Guard",
        reason: redactSecrets(reason),
        detail,
        runId,
        timestamp: eventTimestamp,
        canReset: true,
      },
    };
  }

  const reviewPause = isStagedReviewPause(rawState);
  if (reviewPause && options.hasStagedChanges !== false) {
    return {
      kind: "review_pending",
      rawStatus,
      statusBarText: "$(diff) Orchestrator: Review Changes",
      footerText: "Changes ready for review",
      tooltip: "The run has finished. Accept or revert the staged files in the chat.\nClick for actions.",
      isStale: false,
    };
  }

  if (rawStatus === "needs_user" && !reviewPause) {
    const pendingApproval = (rawState.pending_approval && typeof rawState.pending_approval === "object")
      ? (rawState.pending_approval as Record<string, unknown>)
      : undefined;
    const stage = typeof pendingApproval?.stage === "string" ? pendingApproval.stage : undefined;
    const isStale = !options.isBusy && !processAlive;
    const reason = isStale
      ? `Saved state is stuck in 'needs_user' (run ${runId || "latest"}) with no active orchestrator process running.`
      : stage === "task_start"
        ? "Waiting for approval to start the task."
        : "Waiting for a one-time tool action decision.";
    return {
      kind: "approval_needed",
      rawStatus,
      statusBarText: isStale
        ? "$(warning) Orchestrator: Stale Approval (Reset)"
        : "$(bell) Orchestrator: Approval Needed",
      statusBarBg: "warning",
      footerText: isStale ? "Stale approval — reset state" : "Approval needed",
      tooltip: `${reason}\nClick for actions.`,
      isStale,
      banner: {
        severity: "warning",
        title: isStale ? "Stale State: Previous Run Awaiting Approval" : "Approval Required",
        reason: redactSecrets(reason),
        detail: stage ? `Stage: ${stage}` : undefined,
        runId,
        timestamp: eventTimestamp,
        canReset: true,
      },
    };
  }

  if (rawStatus === "stopped_by_user_denial") {
    const isStale = !options.isBusy && !processAlive;
    const reason = (typeof latestEvent?.sanitized_reason === "string" && latestEvent.sanitized_reason.trim())
      || (typeof lastAttempt?.error === "string" && lastAttempt.error.trim())
      || "Orchestrator stopped because a tool action was denied.";
    return {
      kind: "stopped_by_user_denial",
      rawStatus,
      statusBarText: "$(stop) Orchestrator: User Denied",
      statusBarBg: "error",
      footerText: isStale ? "User denied (stale)" : "User denied tool",
      tooltip: `${redactSecrets(reason)}\nClick for actions / Reset State.`,
      isStale,
      banner: {
        severity: "warning",
        title: isStale ? "Previous Run Stopped (User Denied)" : "Stopped by User Denial",
        reason: redactSecrets(reason),
        runId,
        timestamp: eventTimestamp,
        canReset: true,
      },
    };
  }

  if (rawStatus === "failed_without_state" || rawStatus === "failed") {
    const reason = (typeof lastAttempt?.error === "string" && lastAttempt.error.trim())
      || (typeof rawState.error === "string" && rawState.error.trim())
      || "Orchestrator failed without completing cleanly.";
    return {
      kind: "failed",
      rawStatus,
      statusBarText: "$(alert) Orchestrator: Failed (Reset)",
      statusBarBg: "error",
      footerText: "Failed — reset state",
      tooltip: `${redactSecrets(reason)}\nClick for actions / Reset State.`,
      isStale: !options.isBusy && !processAlive,
      banner: {
        severity: "error",
        title: "Previous Run Failed",
        reason: redactSecrets(reason),
        runId,
        timestamp: eventTimestamp,
        canReset: true,
      },
    };
  }

  if (rawStatus === "cancelled_by_user" || rawStatus === "cancelled_before_start") {
    return {
      kind: "cancelled",
      rawStatus,
      statusBarText: "$(circle-slash) Orchestrator: Cancelled",
      footerText: "Cancelled.",
      tooltip: rawStatus === "cancelled_before_start"
        ? "The task was cancelled before an agent was launched."
        : "The task was cancelled by the user. Review the run timeline and workspace diff.",
      isStale: false,
    };
  }

  const lastAgent = lastAttempt && typeof lastAttempt.agent === "string" ? lastAttempt.agent : undefined;
  let tooltipMd = "### Orchestrator: Idle\n\n";
  if (runId) tooltipMd += `- **Last Run ID:** \`${runId}\`\n`;
  if (lastAgent && lastAgent !== "unknown") tooltipMd += `- **Last Handled By:** \`${lastAgent}\`\n`;
  if (targetFile) tooltipMd += `- **Saved Target:** \`${targetFile}\`\n`;
  tooltipMd += "\n*Click for actions (Timeline, Reset State, Chat).*";
  return {
    kind: "idle",
    rawStatus,
    statusBarText: "$(check) Orchestrator: Idle",
    footerText: options.isBusy ? "Working..." : "Ready.",
    tooltip: tooltipMd,
    isStale: false,
  };
}

/**
 * True when a stream chunk exactly duplicates the tail of the text that was
 * already streamed (the final-text payload re-sending an already rendered
 * sentence). The repeated tail must start at a line/whitespace boundary.
 */
export function shouldSkipStreamChunk(streamedText: string, chunk: string): boolean {
  if (!streamedText || !chunk) {
    return false;
  }
  const chunkTrim = chunk.trim();
  if (chunkTrim.length < 2) {
    return false;
  }
  const tail = streamedText.replace(/\s+$/, "");
  if (tail.length < chunkTrim.length || !tail.endsWith(chunkTrim)) {
    return false;
  }
  const start = tail.length - chunkTrim.length;
  if (start > 0 && !/\s/.test(tail.charAt(start - 1))) {
    return false;
  }
  return true;
}

/**
 * Collapses exact consecutive duplicate prose lines (also across blank lines
 * between duplicated paragraphs) outside code fences, so a sentence streamed
 * twice is rendered once. Indented code blocks are left untouched.
 */
export function collapseDuplicateProseLines(text: string): string {
  if (!text) {
    return text || "";
  }
  const lines = String(text).split(/\r?\n/);
  const out: string[] = [];
  let inFence = false;
  let fenceMarker = "";
  for (const line of lines) {
    const fence = line.match(/^\s*(`{3,}|~{3,})/);
    if (fence) {
      const marker = fence[1].charAt(0);
      if (!inFence) {
        inFence = true;
        fenceMarker = marker;
      } else if (marker === fenceMarker) {
        inFence = false;
        fenceMarker = "";
      }
      out.push(line);
      continue;
    }
    if (!inFence && !/^(?:\s{4,}|\t)/.test(line)) {
      const trimmed = line.trim();
      if (trimmed) {
        let lastIdx = out.length - 1;
        while (lastIdx >= 0 && !out[lastIdx].trim()) {
          lastIdx -= 1;
        }
        if (lastIdx >= 0 && out[lastIdx].trim() === trimmed) {
          continue;
        }
      }
    }
    out.push(line);
  }
  return out.join("\n");
}

export interface OrchestratorStatus {
  status: string;
  runId?: string;
  targetProject?: string;
  activeTask?: string;
  attempts?: Array<{
    agent?: string;
    label?: string;
    outcome?: string;
    error?: string | null;
    response?: string;
    started_at?: string;
    finished_at?: string;
    provider_pool?: string;
    provider_pool_exhausted?: boolean;
  }>;
  currentAgent?: string | null;
  currentAgentLabel?: string | null;
  currentAttemptNumber?: number | null;
  currentAgentStartedAt?: string | null;
}

export function readOrchestratorStatus(
  orchestratorScript: string,
): OrchestratorStatus | null {
  const appDirectory = path.dirname(orchestratorScript);
  const statePath = path.join(appDirectory, "state", "latest.json");
  try {
    const content = require("node:fs").readFileSync(statePath, "utf8");
    const data: unknown = JSON.parse(content.replace(/^\uFEFF/, ""));
    if (typeof data !== "object" || data === null) {
      return null;
    }
    const state = data as Record<string, unknown>;
    const attempts = Array.isArray(state["attempts"]) ? state["attempts"] : [];
    return {
      status: typeof state["status"] === "string" ? (state["status"] as string) : "unknown",
      runId: typeof state["run_id"] === "string" ? (state["run_id"] as string) : undefined,
      targetProject: typeof state["project_path"] === "string" ? (state["project_path"] as string) : undefined,
      activeTask: typeof state["active_task"] === "string" ? (state["active_task"] as string) : undefined,
      attempts: attempts.map((a: Record<string, unknown>) => ({
        agent: typeof a["agent"] === "string" ? (a["agent"] as string) : undefined,
        label: typeof a["label"] === "string" ? (a["label"] as string) : undefined,
        outcome: typeof a["outcome"] === "string" ? (a["outcome"] as string) : undefined,
        error: typeof a["error"] === "string" || a["error"] === null ? (a["error"] as string | null) : undefined,
        response: typeof a["response"] === "string" ? (a["response"] as string) : undefined,
        started_at: typeof a["started_at"] === "string" ? (a["started_at"] as string) : undefined,
        finished_at: typeof a["finished_at"] === "string" ? (a["finished_at"] as string) : undefined,
        provider_pool: typeof a["provider_pool"] === "string" ? (a["provider_pool"] as string) : undefined,
        provider_pool_exhausted: typeof a["provider_pool_exhausted"] === "boolean" ? (a["provider_pool_exhausted"] as boolean) : undefined,
      })),
      currentAgent: state["active_agent"] === null || typeof state["active_agent"] === "string" ? (state["active_agent"] as string | null) : undefined,
      currentAgentLabel: typeof state["active_agent_label"] === "string" ? (state["active_agent_label"] as string) : undefined,
      currentAttemptNumber: typeof state["active_attempt_number"] === "number" ? (state["active_attempt_number"] as number) : undefined,
      currentAgentStartedAt: typeof state["active_agent_started_at"] === "string" ? (state["active_agent_started_at"] as string) : undefined,
    };
  } catch {
    return null;
  }
}

export function resolveOrchestratorScriptPath(
  extensionRoot: string,
  configuredPath?: string,
  workspaceFolders?: string[],
): string {
  if (configuredPath && configuredPath.trim()) {
    const resolved = path.resolve(configuredPath.trim());
    try {
      const fs = require("node:fs");
      if (fs.existsSync(resolved)) {
        return resolved;
      }
    } catch {
      // ignore
    }
  }

  const candidates = [
    // Direct configuration fallback
    "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator.py",
    // Next to extension (e.g. repo checkout or debug mode)
    path.resolve(extensionRoot, "..", "orchestrator.py"),
  ];

  if (workspaceFolders) {
    for (const folder of workspaceFolders) {
      candidates.push(path.resolve(folder, "orchestrator.py"));
      candidates.push(path.resolve(folder, "AI-Agent-Orchestrator", "orchestrator.py"));
    }
  }

  try {
    const fs = require("node:fs");
    for (const candidate of candidates) {
      if (fs.existsSync(candidate)) {
        return candidate;
      }
    }
  } catch {
    // ignore
  }

  return "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator.py";
}


export interface OrchestratorRunResult {
  exitCode: number;
  status: string;
  summary: string;
  output: string;
}

type Attempt = {
  label?: string;
  agent?: string;
  outcome?: string;
  error?: string | null;
  response?: string;
  started_at?: string;
  finished_at?: string;
  post_task_git_snapshot?: {
    status?: string;
    diff_stat?: string;
  };
};

type SavedRun = {
  run_id?: string;
  status?: string;
  original_task?: string;
  active_task?: string;
  project_path?: string;
  attempts?: Attempt[];
  events?: Array<Record<string, unknown>>;
  [key: string]: unknown;
};

async function writeAtomicJson(filePath: string, value: unknown): Promise<void> {
  await mkdir(path.dirname(filePath), { recursive: true });
  const tempPath = path.join(path.dirname(filePath), `.orchestrator-${crypto.randomBytes(8).toString("hex")}.tmp`);
  try {
    await writeFile(tempPath, JSON.stringify(value, null, 2), "utf8");
    await rename(tempPath, filePath);
  } catch (error) {
    try {
      await unlink(tempPath);
    } catch {}
    throw error;
  }
}

export async function markRunCancelledState(
  statePath: string,
  expectedRunId: string,
  expectedTask: string,
  expectedProjectPath: string,
): Promise<SavedRun | undefined> {
  const content = await readFile(statePath, "utf8");
  const parsed: unknown = JSON.parse(content);
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return undefined;
  const state = parsed as SavedRun;
  if (
    state.run_id !== expectedRunId
    || (state.original_task !== expectedTask && state.active_task !== expectedTask)
    || path.resolve(String(state.project_path || "")) !== path.resolve(expectedProjectPath)
    || state.status !== "running"
  ) {
    return undefined;
  }

  const finishedAt = new Date().toISOString();
  const activeAgent = typeof state.active_agent === "string" ? state.active_agent : undefined;
  const activeLabel = typeof state.active_agent_label === "string" ? state.active_agent_label : undefined;
  const startedAt = typeof state.active_agent_started_at === "string" ? state.active_agent_started_at : finishedAt;
  const attemptNumber = typeof state.active_attempt_number === "number" ? state.active_attempt_number : undefined;
  const startTimestamp = Date.parse(startedAt);
  const durationSeconds = Number.isFinite(startTimestamp)
    ? Math.max(0, (Date.parse(finishedAt) - startTimestamp) / 1000)
    : 0;
  const attempts = Array.isArray(state.attempts) ? [...state.attempts] : [];
  if (activeAgent) {
    attempts.push({
      agent: activeAgent,
      label: activeLabel,
      started_at: startedAt,
      finished_at: finishedAt,
      outcome: "cancelled_by_user",
      error: "Task terminated at the user's request. Inspect the workspace diff for changes made before cancellation.",
      response: "",
    });
  }
  state.attempts = attempts;
  state.status = "cancelled_by_user";
  state.cancelled_at = finishedAt;
  state.heartbeat_at = finishedAt;
  delete state.pending_approval;
  delete state.active_agent;
  delete state.active_agent_label;
  delete state.active_attempt_number;
  delete state.active_agent_started_at;

  const events = Array.isArray(state.events) ? [...state.events] : [];
  const lastEventId = events.reduce((maximum, event) => {
    if (typeof event !== "object" || event === null) return maximum;
    const id = (event as Record<string, unknown>).event_id;
    return typeof id === "number" ? Math.max(maximum, id) : maximum;
  }, 0);
  events.push({
    event_id: lastEventId + 1,
    event_type: "run_cancelled",
    run_id: expectedRunId,
    timestamp: finishedAt,
    attempt_number: attemptNumber,
    agent_name: activeAgent,
    current_status: "cancelled_by_user",
    sanitized_reason: "Stopped by the user from Orchestrator Chat; inspect workspace changes made before cancellation.",
    duration_seconds: durationSeconds,
  });
  state.events = events;
  state.latest_event = events[events.length - 1];

  await writeAtomicJson(statePath, state);
  const logPath = path.resolve(path.dirname(statePath), "..", "logs", `run-${expectedRunId}.json`);
  try {
    await writeAtomicJson(logPath, state);
  } catch {
    // Keep the primary latest state authoritative if the historical log is unavailable.
  }
  return state;
}

export function redactSecrets(text: string): string {
  return SECRET_PATTERNS.reduce(
    (result, pattern) => result.replace(pattern, "[REDACTED]"),
    text,
  );
}

function stripProtocolEvents(text: string): string {
  return text.replace(/^ORCHESTRATOR_EVENT:[^\r\n]*(?:\r?\n|$)/gm, "");
}

export function validateChatMessage(rawText: string): string {
  const text = rawText.trim();
  if (!text) {
    throw new Error("Enter a task before sending.");
  }
  if (SECRET_PATTERNS.some((pattern) => {
    pattern.lastIndex = 0;
    return pattern.test(text);
  })) {
    throw new Error("This message looks like it contains a credential. Remove it before sending.");
  }
  return text;
}

function parseApprovalChoices(detail: string): ApprovalChoice[] {
  const choices: ApprovalChoice[] = [];
  for (const line of detail.split(/\r?\n/)) {
    const match = line.match(/^\s*(\d+)\.\s*(.+?)\s+\[([^\]]+)\]/);
    if (!match || /always|persist/i.test(match[3])) {
      continue;
    }
    choices.push({
      index: Number(match[1]),
      label: redactSecrets(match[2].trim()),
      kind: redactSecrets(match[3].trim()),
    });
  }
  return choices;
}

function readStateSummary(state: SavedRun, task: string): string {
  const attempts = Array.isArray(state.attempts) ? state.attempts : [];
  const lines = [`Orchestrator status: ${state.status ?? "unknown"}`];
  if (attempts.length) {
    lines.push(
      `Agents: ${attempts.map((attempt) =>
        `${attempt.label ?? attempt.agent ?? "agent"} — ${attempt.outcome ?? "unknown"}`,
      ).join(" → ")}`,
    );
    const last = attempts[attempts.length - 1];
    if (last.response?.trim()) {
      lines.push("", "Final agent response:", redactSecrets(last.response.trim()));
    }
    if (last.error?.trim()) {
      lines.push("", "Failure details:", redactSecrets(last.error.trim()));
    }
    const snapshot = last.post_task_git_snapshot;
    if (snapshot?.status) {
      lines.push("", "Workspace changes:", redactSecrets(snapshot.status));
    }
    if (snapshot?.diff_stat) {
      lines.push("", "Diff summary:", redactSecrets(snapshot.diff_stat));
    }
  }
  if (state.original_task !== task && state.active_task !== task) {
    lines.push("", "The saved state did not match this submitted task.");
  }
  return redactSecrets(lines.join("\n"));
}

function describeStatus(text: string): string | undefined {
  if (/Type APPLY to (?:start|resume)/.test(text)) return "Waiting for task confirmation";
  if (/AGENT PERMISSION REQUEST/.test(text)) return "Waiting for one-time tool approval";
  const trying = text.match(/===== TRYING (.+?) =====/);
  if (trying) return `Running ${trying[1]}`;
  if (/requested handoff; capturing structured checkpoint/.test(text)) return "Agent handed off; preserving context";
  if (/Shared quota exhausted/.test(text)) return "Provider quota exhausted; skipping that provider pool";
  if (/Provider\/model failure detected/.test(text)) return "Provider/model failed; trying the next eligible route";
  if (/Task marked complete by/.test(text)) return "Orchestrator completed the task";
  if (/Stopped because/.test(text)) return "Orchestrator stopped for safety or denial";
  if (/ERROR:/.test(text)) return "Orchestrator failed";
  if (/\[Dynamic Router\]/.test(text)) return "Orchestrator selected the configured route order";
  return undefined;
}

async function readMatchingState(
  statePath: string,
  previousContent: string | undefined,
  task: string,
  projectPath: string,
): Promise<SavedRun | undefined> {
  try {
    const [content, metadata] = await Promise.all([
      readFile(statePath, "utf8"),
      stat(statePath),
    ]);
    if (content === previousContent) {
      return undefined;
    }
    if (metadata.size > MAX_OUTPUT_CHARS) {
      throw new Error("Orchestrator state exceeded the one-megabyte safety limit.");
    }
    const state: unknown = JSON.parse(content);
    if (typeof state !== "object" || state === null) {
      throw new Error("Orchestrator state has an unexpected shape.");
    }
    const run = state as SavedRun;
    if (
      path.resolve(run.project_path ?? "") !== path.resolve(projectPath)
      || (run.original_task !== task && run.active_task !== task)
    ) {
      return undefined;
    }
    return run;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      return undefined;
    }
    throw new Error(`Could not read orchestrator run state: ${redactSecrets(String(error))}`);
  }
}

export async function runOrchestratorTask(
  options: OrchestratorRunOptions,
): Promise<OrchestratorRunResult> {
  const task = validateChatMessage(options.task);
  const projectPath = path.resolve(options.projectPath);
  const orchestratorScript = path.resolve(options.orchestratorScript);
  const appDirectory = path.dirname(orchestratorScript);
  const statePath = path.join(appDirectory, "state", "latest.json");
  let previousState: string | undefined;
  try {
    previousState = (await readFile(statePath, "utf8")).replace(/^\uFEFF/, "");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      throw new Error(`Could not inspect orchestrator state: ${redactSecrets(String(error))}`);
    }
  }

  const runId = `run-${Date.now()}-${crypto.randomBytes(4).toString("hex")}`;
  const tempPayloadPath = path.join(os.tmpdir(), `orchestrator-payload-${runId}.json`);
  const isAutoApprove = options.permissions === "manual"
    ? false
    : options.autoApprove !== undefined
      ? Boolean(options.autoApprove)
      : (options.permissions === "auto" || options.permissions === "safe_auto");
  const shouldConfirm = options.confirm !== undefined
    ? Boolean(options.confirm)
    : isAutoApprove;

  const payloadData = {
    runId,
    task,
    chatMode: options.chatMode ?? "agent",
    executionMode: options.executionMode ?? "interactive",
    optimizeTier: options.optimizeTier ?? "standard",
    preferredAgent: options.preferredAgent,
    permissions: options.permissions ?? (isAutoApprove ? "safe_auto" : "manual"),
    projectDir: options.projectDir ? path.resolve(options.projectDir) : projectPath,
    activeFile: options.activeFile,
    activeEditorBufferIncluded: options.activeEditorBufferIncluded === true,
    attachedFiles: options.attachedFiles,
    contextFiles: options.contextFiles,
    conversationHistory: options.conversationHistory,
    uiMode: Boolean(options.uiMode),
    confirm: shouldConfirm,
    autoApprove: isAutoApprove,
    auto_approve: isAutoApprove,
  };

  try {
    await writeFile(tempPayloadPath, JSON.stringify(payloadData, null, 2), "utf8");
  } catch (err) {
    throw new Error(`Could not write task payload: ${redactSecrets(String(err))}`);
  }

  const cleanupPayload = async () => {
    try {
      await unlink(tempPayloadPath);
    } catch (err) {
      if ((err as NodeJS.ErrnoException)?.code !== "ENOENT") {
        setTimeout(async () => {
          try {
            await unlink(tempPayloadPath);
          } catch {}
        }, 1000);
      }
    }
  };

  let child: ChildProcess;
  try {
    const spawnArgs = ["-u", orchestratorScript];
    if (options.uiMode) {
      spawnArgs.push("--ui-mode");
    }
    spawnArgs.push("--task-file", tempPayloadPath);
    spawnArgs.push("--project", projectPath);
    if (options.projectDir) {
      spawnArgs.push("--project-dir", path.resolve(options.projectDir));
    }
    if (options.chatMode) {
      spawnArgs.push("--chat-mode", options.chatMode);
    }
    if (options.executionMode) {
      spawnArgs.push("--execution-mode", options.executionMode);
    }
    if (options.optimizeTier) {
      spawnArgs.push("--optimize-tier", options.optimizeTier);
    }
    if (options.preferredAgent) {
      spawnArgs.push("--preferred-agent", options.preferredAgent);
    }
    if (options.permissions) {
      const mappedPerms = options.permissions === "auto" ? "safe_auto" : options.permissions;
      spawnArgs.push("--permissions", mappedPerms);
    }
    if (shouldConfirm) {
      spawnArgs.push("--confirm");
    }
    if (isAutoApprove) {
      spawnArgs.push("--auto-approve");
    }
    if (options.contextFiles && options.contextFiles.length < 500 && !options.contextFiles.includes("\n")) {
      spawnArgs.push("--context-files", options.contextFiles);
    }
    const pythonBin = (options.pythonExecutable && options.pythonExecutable.trim()) || "python";
    child = spawn(
      pythonBin,
      spawnArgs,
      {
        cwd: appDirectory,
        shell: false,
        windowsHide: true,
        stdio: ["pipe", "pipe", "pipe"],
        env: {
          ...process.env,
          ORCHESTRATOR_PAYLOAD_FILE: tempPayloadPath,
          ORCHESTRATOR_AUTO_APPROVE: isAutoApprove ? "1" : "0",
          ORCHESTRATOR_CONFIRM: shouldConfirm ? "1" : "0",
          ...(options.stagedReview ? { ORCHESTRATOR_STAGED_REVIEW: "1" } : {}),
        },
      },
    );
    options.processRef?.(child);
  } catch (error) {
    await cleanupPayload();
    throw new Error(`Could not start the orchestrator: ${redactSecrets(String(error))}`);
  }

  let output = "";
  let displayBuffer = "";
  let promptCursor = 0;
  let eventCursor = 0;
  const permissionProtocols: Array<"numbered" | "yes_no"> = [];
  let approvalQueue = Promise.resolve();
  let status = "Orchestrator process started";
  let outputLimitExceeded = false;
  const notifyStatus = (next: string): void => {
    if (status !== next) {
      status = next;
      options.onStatus?.(next);
    }
  };
  const emitVisibleOutput = (text: string): void => {
    if (!text) return;
    const lines = text.split("\n");
    const filtered = lines.filter((line) => {
      const trimmed = line.trim();
      return !(trimmed.startsWith("{") && (trimmed.includes('"type":') || trimmed.includes('"type" :')));
    });
    if (filtered.length > 0) {
      options.onOutput?.(redactSecrets(filtered.join("\n")));
    }
  };
  const publishVisibleOutput = (chunk: string, final = false): void => {
    displayBuffer += chunk;
    while (displayBuffer) {
      const markerIndex = displayBuffer.indexOf(PERMISSION_EVENT_PREFIX);
      if (markerIndex < 0) {
        const safeLength = final
          ? displayBuffer.length
          : Math.max(0, displayBuffer.length - PERMISSION_EVENT_PREFIX.length + 1);
        if (safeLength === 0) return;
        emitVisibleOutput(displayBuffer.slice(0, safeLength));
        displayBuffer = displayBuffer.slice(safeLength);
        continue;
      }
      if (markerIndex > 0) {
        emitVisibleOutput(displayBuffer.slice(0, markerIndex));
        displayBuffer = displayBuffer.slice(markerIndex);
        continue;
      }
      const lineEnd = displayBuffer.indexOf("\n", PERMISSION_EVENT_PREFIX.length);
      if (lineEnd < 0) {
        if (final) displayBuffer = "";
        return;
      }
      displayBuffer = displayBuffer.slice(lineEnd + 1);
    }
  };
  notifyStatus(status);

  const handlePrompt = async (
    type: (typeof INPUT_PROMPTS)[number]["type"],
    promptStart: number,
    protocol?: "numbered" | "yes_no",
  ): Promise<void> => {
    const detail = redactSecrets(stripProtocolEvents(
      output.slice(Math.max(0, promptStart - 2400), promptStart),
    ));
    let response: number | null;
    if (type === "start") {
      notifyStatus("Waiting for task confirmation");
      response = await options.onApproval({
        kind: "start",
        title: "Start this orchestrator task?",
        detail: detail.slice(-1600),
        choices: [],
      });
      child.stdin?.write(response === 1 ? "APPLY\n" : "\n");
    } else {
      notifyStatus("Waiting for one-time tool approval");
      const choices = type === "legacy-tool" || protocol === "yes_no"
        ? [
            { index: 1, label: "Approve once", kind: "allow_once" },
            { index: 2, label: "Deny this action", kind: "reject_once" },
          ]
        : parseApprovalChoices(detail);
      response = await options.onApproval({
        kind: "tool",
        title: "Agent requests a tool action",
        detail: detail.slice(-1800),
        choices,
      });
      if (type === "legacy-tool" || protocol === "yes_no") {
        child.stdin?.write(response === 1 ? "y\n" : "N\n");
      } else {
        child.stdin?.write(response === null ? "\n" : `${response}\n`);
      }
    }
  };

  const scanPermissionEvents = (): void => {
    while (eventCursor < output.length) {
      const markerIndex = output.indexOf(PERMISSION_EVENT_PREFIX, eventCursor);
      if (markerIndex < 0) {
        eventCursor = Math.max(eventCursor, output.length - PERMISSION_EVENT_PREFIX.length);
        return;
      }
      const jsonStart = markerIndex + PERMISSION_EVENT_PREFIX.length;
      const lineEnd = output.indexOf("\n", jsonStart);
      if (lineEnd < 0) return;
      const payload = output.slice(jsonStart, lineEnd).trim();
      eventCursor = lineEnd + 1;
      try {
        const event: unknown = JSON.parse(payload);
        if (
          typeof event === "object"
          && event !== null
          && "type" in event
          && event.type === "permission_request"
          && "protocol" in event
          && (event.protocol === "numbered" || event.protocol === "yes_no")
        ) {
          permissionProtocols.push(event.protocol);
        }
      } catch {
        options.onOutput?.("\n[Extension] Ignored malformed orchestrator event.\n");
      }
    }
  };

  const scanPrompts = (): void => {
    while (promptCursor < output.length) {
      const segment = output.slice(promptCursor);
      let first: { type: (typeof INPUT_PROMPTS)[number]["type"]; index: number; length: number } | undefined;
      for (const prompt of INPUT_PROMPTS) {
        const match = prompt.expression.exec(segment);
        if (match && (!first || match.index < first.index)) {
          first = { type: prompt.type, index: match.index, length: match[0].length };
        }
      }
      if (!first) {
        promptCursor = Math.max(promptCursor, output.length - 1024);
        return;
      }
      const absoluteStart = promptCursor + first.index;
      promptCursor = absoluteStart + first.length;
      const protocol = first.type === "start" ? undefined : permissionProtocols.shift();
      const expectedProtocol = first.type === "legacy-tool" ? "yes_no" : "numbered";
      if (first.type !== "start" && protocol !== expectedProtocol) {
        options.onOutput?.("\n[Extension] Unmarked or mismatched tool prompt; denying safely.\n");
        child.stdin?.write(first.type === "legacy-tool" ? "N\n" : "\n");
        continue;
      }
      approvalQueue = approvalQueue
        .then(() => handlePrompt(first!.type, absoluteStart, protocol))
        .catch((error: unknown) => {
          child.stdin?.end();
          terminateChildProcessTree(child);
          throw error;
        });
    }
  };

  return new Promise((resolve, reject) => {
    let settled = false;
    let lineRemainder = "";
    let conversationalOutput = "";
    let nextToolPromptId = 0;
    let nextStepId = 0;
    const emitActivity = (
      kind: ActivityStep["kind"],
      label: string,
      extra: Partial<Omit<ActivityStep, "kind" | "label">> = {},
    ): void => {
      if (!options.onActivityStep) return;
      const stepPath = extra.path;
      const outside = stepPath ? (extra.outsideWorkspace ?? isPathOutsideWorkspace(stepPath, projectPath)) : undefined;
      options.onActivityStep({
        id: extra.id || `step-${++nextStepId}`,
        kind,
        label: redactSecrets(label),
        detail: extra.detail ? redactSecrets(extra.detail) : undefined,
        path: stepPath,
        outsideWorkspace: outside,
        command: extra.command ? redactSecrets(extra.command) : undefined,
        exitCode: extra.exitCode,
        outputPreview: extra.outputPreview ? redactSecrets(extra.outputPreview).slice(0, 4000) : undefined,
        status: extra.status ?? "done",
        elapsedMs: extra.elapsedMs,
        timestamp: extra.timestamp ?? new Date().toISOString(),
      });
    };

    emitActivity(
      "thinking",
      options.executionMode === "plan" ? "Starting the planner" : "Starting the agent",
      { id: STARTING_STEP_ID, status: "running" },
    );

    const processOutputForUi = (chunk: string): void => {
      lineRemainder += chunk;
      const lines = lineRemainder.split("\n");
      for (let i = 0; i < lines.length - 1; i++) {
        const line = lines[i];
        const trimmed = line.replace(/\r$/, "").trim();
        if (trimmed.startsWith("{") && trimmed.includes('"activity_step"')) {
          try {
            const parsed = JSON.parse(trimmed) as Record<string, unknown>;
            if (parsed && parsed.type === "activity_step") {
              const kindRaw = String(parsed.kind || "progress");
              const validKinds: ActivityStep["kind"][] = ["thinking", "read", "create", "edit", "delete", "run", "progress", "info"];
              const kind = validKinds.includes(kindRaw as ActivityStep["kind"])
                ? (kindRaw as ActivityStep["kind"])
                : "progress";
              emitActivity(kind, String(parsed.label || parsed.summary || kind), {
                path: typeof parsed.path === "string" ? parsed.path : undefined,
                command: typeof parsed.command === "string" ? parsed.command : undefined,
                exitCode: typeof parsed.exitCode === "number" ? parsed.exitCode : (typeof parsed.exit_code === "number" ? parsed.exit_code : undefined),
                outputPreview: typeof parsed.outputPreview === "string" ? parsed.outputPreview : (typeof parsed.output_preview === "string" ? parsed.output_preview : undefined),
                status: parsed.status === "running" || parsed.status === "error" ? parsed.status : "done",
              });
              continue;
            }
          } catch {
            // Treat malformed activity events as ordinary output.
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"editor_context_approval"')) {
          try {
            const parsed = JSON.parse(trimmed) as Record<string, unknown>;
            if (parsed.type === "editor_context_approval") {
              notifyStatus("Waiting for editor-buffer sharing choice");
              approvalQueue = approvalQueue.then(async () => {
                const decision = options.onEditorBufferHandoff
                  ? await options.onEditorBufferHandoff({
                    agent: String(parsed.agent || "next agent"),
                    provider: String(parsed.provider || "unknown provider"),
                    model: String(parsed.model || "unknown model"),
                    file: String(parsed.file || "active editor"),
                  })
                  : "stop";
                child.stdin?.write(`${decision}\n`);
              }).catch(() => {
                child.stdin?.write("stop\n");
              });
              continue;
            }
          } catch {
            // Treat malformed editor disclosure events as ordinary output.
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"ui_prompt"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "ui_prompt") {
              const command = String(parsed.command || "");
              const promptId = `tool-${Date.now()}-${++nextToolPromptId}`;
              notifyStatus("Waiting for tool approval");
              approvalQueue = approvalQueue.then(async () => {
                let approved = false;
                if (options.onToolPrompt) {
                  approved = await options.onToolPrompt({ id: promptId, command });
                } else {
                  const choice = await options.onApproval({
                    kind: "tool",
                    title: "Tool Execution Request",
                    detail: command,
                    choices: [
                      { index: 1, label: "Approve", kind: "allow_once" },
                      { index: 2, label: "Reject", kind: "reject_once" },
                    ],
                  });
                  approved = choice === 1;
                }
                child.stdin?.write(approved ? "y\n" : "n\n");
              }).catch(() => {
                child.stdin?.write("n\n");
              });
              continue;
            }
          } catch {
            // Not valid JSON, treat as text
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"stage_file"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (
              parsed &&
              typeof parsed === "object" &&
              parsed.type === "stage_file" &&
              typeof parsed.path === "string" &&
              typeof parsed.content === "string"
            ) {
              const existed = (() => {
                try {
                  return fsSync.existsSync(path.resolve(parsed.path));
                } catch {
                  return false;
                }
              })();
              const disp = formatDisplayFilePath(parsed.path, projectPath);
              emitActivity(
                existed ? "edit" : "create",
                `${existed ? "Edited" : "Created"} ${disp.displayPath}`,
                { path: path.resolve(parsed.path), outsideWorkspace: disp.outsideWorkspace, status: "done" },
              );
              options.onStageFile?.(parsed.path, parsed.content);
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"files_changed"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && Array.isArray(parsed.files)) {
              options.onFilesChanged?.(parsed.files);
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"target_destination"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "target_destination") {
              const summary = String(parsed.summary || "");
              const row = describeTarget(summary);
              if (row) emitActivity("info", row.label, row);
              options.onTargetDestination?.(summary);
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"agent_progress"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "agent_progress") {
              const summary = String(parsed.summary || "");
              // Routing and handoff notes repeat what the route step and the failover event report.
              if (summary && !/Routing task to|handed off/i.test(summary)) {
                emitActivity("progress", summary, { status: "running" });
              }
              options.onAgentProgress?.(summary);
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"target_verified"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "target_verified") {
              const summary = String(parsed.summary || "");
              const row = describeTarget(summary);
              if (row) emitActivity("info", row.label, row);
              options.onTargetVerified?.(summary);
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"backend_info"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "backend_info") {
              const bPath = String(parsed.backend_path || "");
              const bHash = String(parsed.sha256 || "");
              options.onBackendInfo?.({ backendPath: bPath, sha256: bHash });
              options.onOutput?.(`[Backend Info] Path: ${bPath} (SHA256: ${bHash})\n`);
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"active_model"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "active_model") {
              options.onActiveModel?.({
                agent: redactSecrets(String(parsed.agent || "")),
                label: redactSecrets(String(parsed.label || parsed.agent || "")),
                provider: redactSecrets(String(parsed.provider || "")),
                model: redactSecrets(String(parsed.model || "")),
              });
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"failover_event"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "failover_event") {
              options.onFailover?.({
                fromAgent: redactSecrets(String(parsed.from_agent || "")),
                fromProvider: redactSecrets(String(parsed.from_provider || "")),
                fromModel: redactSecrets(String(parsed.from_model || "")),
                toAgent: redactSecrets(String(parsed.to_agent || "")),
                toProvider: redactSecrets(String(parsed.to_provider || "")),
                toModel: redactSecrets(String(parsed.to_model || "")),
                toLabel: redactSecrets(String(parsed.to_label || parsed.to_agent || "")),
                statusCode: typeof parsed.status_code === "number" ? parsed.status_code : undefined,
                reason: redactSecrets(String(parsed.reason || "")),
              });
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"token_usage"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "token_usage") {
              const promptTokens = Number(parsed.input_tokens ?? parsed.prompt_tokens) || 0;
              const completionTokens = Number(parsed.output_tokens ?? parsed.completion_tokens) || 0;
              const totalTokens = Number(parsed.total_tokens || 0) || (promptTokens + completionTokens);
              options.onTokenUsage?.({
                agent: redactSecrets(String(parsed.agent || "")),
                provider: redactSecrets(String(parsed.provider || "")),
                model: redactSecrets(String(parsed.model || "")),
                promptTokens,
                completionTokens,
                totalTokens,
                phase: parsed.phase === "preflight" || parsed.phase === "streaming" ? parsed.phase : "final",
                estimated: parsed.estimated === true,
              });
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (/^\{"type": ?"answer_reset"\}$/.test(trimmed)) {
          conversationalOutput = "";
          options.onAnswerReset?.();
          continue;
        }
        if (trimmed.startsWith("{") && trimmed.includes('"text_delta"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "text_delta") {
              options.onTextDelta?.(redactSecrets(String(parsed.delta || "")));
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"agent_step"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "agent_step") {
              const step = describeAgentStep({
                kind: String(parsed.kind || ""),
                label: String(parsed.label || parsed.kind || ""),
                detail: String(parsed.detail || ""),
                status: ["running", "error", "warning"].includes(parsed.status) ? parsed.status : "done",
              });
              emitActivity(step.kind, step.label, {
                ...step,
                outputPreview: typeof parsed.output === "string" && parsed.output ? parsed.output : undefined,
                id: String(parsed.id || ""),
                elapsedMs: typeof parsed.elapsed_ms === "number" ? parsed.elapsed_ms : undefined,
              });
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && trimmed.includes('"provider_error"')) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && parsed.type === "provider_error") {
              options.onProviderError?.({
                agent: redactSecrets(String(parsed.agent || "")),
                provider: redactSecrets(String(parsed.provider || "")),
                model: redactSecrets(String(parsed.model || "")),
                statusCode: typeof parsed.status_code === "number" ? parsed.status_code : undefined,
                category: redactSecrets(String(parsed.category || "error")),
                reason: redactSecrets(String(parsed.reason || "")),
              });
              continue;
            }
          } catch {
            // Not valid JSON
          }
        }
        if (trimmed.startsWith("{") && (trimmed.includes('"type":') || trimmed.includes('"type" :'))) {
          try {
            const parsed = JSON.parse(trimmed);
            if (parsed && typeof parsed === "object" && typeof parsed.type === "string") {
              // Consume unhandled internal protocol JSON events so they never leak to user chat
              continue;
            }
          } catch {
            // Not valid JSON, allow normal text processing
          }
        }
        if (trimmed.startsWith(PERMISSION_EVENT_PREFIX)) {
          continue;
        }
        if (/^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)/i.test(trimmed)) {
          continue;
        }
        if (/^\s*(?:Target project:|Agent order:|Orchestrator files\/logs remain under:|Paid fallback:|Safety:)/i.test(trimmed)) {
          continue;
        }
        if (
          /^(?:>\s*)?(?:📍|🔄|⚡|📝)\s*(?:\[TARGET RESOLUTION\]|Routing task|.*handed off|Staged\b)/i.test(trimmed) ||
          /@@(?:READ|LIST):[^@\r\n]*(?:@@|$)/i.test(trimmed) ||
          /^(?:<<<<<<<|>>>>>>>)\s*END\s*$/i.test(trimmed) ||
          /^(?:[A-Za-z0-9_.\-\s]+API (?:HTTP Error|request failed|returned no assistant text)|.*(?:HTTP 4\d\d|HTTP 5\d\d):)/i.test(trimmed)
        ) {
          const readMatch = trimmed.match(/@@READ:([^@\r\n]+)(?:@@|$)/i);
          if (readMatch) {
            const disp = formatDisplayFilePath(readMatch[1].trim(), projectPath);
            emitActivity("read", `Read ${disp.displayPath}`, {
              path: readMatch[1].trim(),
              outsideWorkspace: disp.outsideWorkspace,
              status: "done",
            });
          }
          const listMatch = trimmed.match(/@@LIST:([^@\r\n]+)(?:@@|$)/i);
          if (listMatch) {
            const disp = formatDisplayFilePath(listMatch[1].trim(), projectPath);
            emitActivity("read", `Listed ${disp.displayPath}`, {
              path: listMatch[1].trim(),
              outsideWorkspace: disp.outsideWorkspace,
              status: "done",
            });
          }
          options.onOutput?.(`${line}\n`);
          continue;
        }
        const tryingMatch = trimmed.match(/^===== TRYING (.+?) =====$/);
        if (tryingMatch) {
          emitActivity("thinking", `Thinking / Planning (${tryingMatch[1].trim()})`, { status: "running" });
        }
        const createdMatch = trimmed.match(/^\[FILE CREATED(?: AND READ BACK)?\]\s*(.+)$/i);
        if (createdMatch) {
          const rawTarget = createdMatch[1].trim();
          const disp = formatDisplayFilePath(rawTarget, projectPath);
          emitActivity("create", `Created ${disp.displayPath}`, {
            path: rawTarget,
            outsideWorkspace: disp.outsideWorkspace,
            status: "done",
          });
        }
        const modifiedMatch = trimmed.match(/^\[FILE MODIFIED(?: AND READ BACK)?\]\s*(.+)$/i);
        if (modifiedMatch) {
          const rawTarget = modifiedMatch[1].trim();
          const disp = formatDisplayFilePath(rawTarget, projectPath);
          emitActivity("edit", `Edited ${disp.displayPath}`, {
            path: rawTarget,
            outsideWorkspace: disp.outsideWorkspace,
            status: "done",
          });
        }
        const cleanedLine = line
          .replace(/@@(?:READ|LIST):[^@\r\n]*(?:@@|$)/gm, "")
          .replace(/^\s*(?:<<<<<<<|>>>>>>>)\s*END\s*$/g, "");
        if (!cleanedLine.trim() && line.trim()) {
          continue;
        }
        const textWithNl = cleanedLine + "\n";
        conversationalOutput += textWithNl;
        options.onTextChunk?.(redactSecrets(textWithNl));
      }

      lineRemainder = lines[lines.length - 1];
      if (
        !lineRemainder.startsWith("{") &&
        !lineRemainder.startsWith("ORCHESTRATOR_STATUS:") &&
        !lineRemainder.startsWith("Target project:") &&
        !lineRemainder.startsWith("Agent order:") &&
        !/^(?:>\s*)?(?:📍|🔄|⚡|📝)\s*(?:\[TARGET RESOLUTION\]|Routing task|.*handed off|Staged\b)/i.test(lineRemainder.trim()) &&
        !/@@(?:READ|LIST):[^@\r\n]*(?:@@|$)/i.test(lineRemainder.trim()) &&
        !/^(?:<<<<<<<|>>>>>>>)\s*END\s*$/i.test(lineRemainder.trim())
      ) {
        const cleanedRem = lineRemainder.replace(/@@(?:READ|LIST):[^@\r\n]*(?:@@|$)/gm, "");
        if (cleanedRem) {
          conversationalOutput += cleanedRem;
          options.onTextChunk?.(redactSecrets(cleanedRem));
        }
        lineRemainder = "";
      }
    };

    let heldLine = "";
    // Live progress events repeat the answer many times over, so they must not use up the output limit.
    const withoutTelemetry = (chunk: string): string => {
      const text = heldLine + chunk;
      const lastLine = text.slice(text.lastIndexOf("\n") + 1);
      heldLine = lastLine.startsWith('{"type"') ? lastLine : "";
      return text.slice(0, text.length - heldLine.length).replace(TELEMETRY_LINES, "");
    };

    const appendOutput = (rawChunk: string): void => {
      if (options.uiMode) {
        processOutputForUi(rawChunk);
      }
      const chunk = options.uiMode ? withoutTelemetry(rawChunk) : rawChunk;
      if (!chunk) return;
      output += chunk;
      if (output.length > MAX_OUTPUT_CHARS) {
        output = output.slice(-MAX_OUTPUT_CHARS);
        outputLimitExceeded = true;
        terminateChildProcessTree(child);
      }
      publishVisibleOutput(chunk);
      const safeChunk = redactSecrets(stripProtocolEvents(chunk));
      const nextStatus = describeStatus(safeChunk);
      if (nextStatus) notifyStatus(nextStatus);
      scanPermissionEvents();
      scanPrompts();
    };

    child.stdout?.setEncoding("utf8");
    child.stderr?.setEncoding("utf8");
    child.stdout?.on("data", appendOutput);
    child.stderr?.on("data", appendOutput);
    child.once("error", (error) => {
      void cleanupPayload();
      if (!settled) {
        settled = true;
        reject(new Error(`Orchestrator process error: ${redactSecrets(error.message)}`));
      }
    });
    child.once("close", (code) => {
      void cleanupPayload();
      if (options.uiMode && lineRemainder) {
        if (
          !lineRemainder.startsWith("{") &&
          !lineRemainder.startsWith("ORCHESTRATOR_STATUS:") &&
          !lineRemainder.startsWith("Target project:") &&
          !lineRemainder.startsWith("Agent order:")
        ) {
          conversationalOutput += lineRemainder;
          options.onTextChunk?.(redactSecrets(lineRemainder));
        }
        lineRemainder = "";
      }
      void approvalQueue.then(async () => {
        if (settled) return;
        settled = true;
        if (outputLimitExceeded) {
          reject(new Error("Orchestrator output exceeded the one-megabyte safety limit."));
          return;
        }
        if (/Another orchestrator run is active/.test(output)) {
          notifyStatus("Another orchestrator run is active");
          resolve({
            exitCode: code ?? 1,
            status: "failed_without_state",
            summary: "Another orchestrator run is active. No agent was launched and shared run state was left unchanged.",
            output: redactSecrets(stripProtocolEvents(output)),
          });
          return;
        }
        let state: SavedRun | undefined;
        try {
          state = await readMatchingState(
            statePath,
            previousState,
            task,
            projectPath,
          );
        } catch (error) {
          if (!options.wasCancelled?.()) throw error;
        }
        if (options.wasCancelled?.()) {
          if (state?.run_id === runId) {
            try {
              await markRunCancelledState(statePath, runId, task, projectPath);
            } catch {
              // The UI still reports the local cancellation if the state file cannot be updated.
            }
          }
          resolve({
            exitCode: code ?? 1,
            status: "cancelled_by_user",
            summary: "Task stopped by user. Inspect the workspace diff for changes made before cancellation.",
            output: redactSecrets(stripProtocolEvents(output)),
          });
          return;
        }
        if (state) {
          let summary: string;
          if (options.uiMode) {
            const attempts = Array.isArray(state.attempts) ? state.attempts : [];
            const lastAttempt = attempts.length > 0 ? attempts[attempts.length - 1] : undefined;
            const agentResponse = lastAttempt?.response?.trim();
            if (agentResponse) {
              summary = cleanAssistantChatText(redactSecrets(agentResponse));
            } else if (conversationalOutput.trim()) {
              summary = cleanAssistantChatText(redactSecrets(conversationalOutput.trim()));
            } else if (state.status === "completed") {
              summary = "Task completed successfully.";
            } else if (state.status === "stopped_by_user_denial") {
              summary = "Task stopped: tool execution was denied.";
            } else if (state.status === "stopped_by_safety_guard") {
              summary = "Task stopped: command blocked by safety guard.";
            } else {
              summary = `Orchestrator finished with status: ${state.status ?? "unknown"}`;
            }
          } else {
            summary = readStateSummary(state, task);
          }
          notifyStatus(`Orchestrator finished: ${state.status ?? "unknown"}`);
          resolve({
            exitCode: code ?? 1,
            status: state.status ?? "unknown",
            summary,
            output: redactSecrets(stripProtocolEvents(output)),
          });
          return;
        }
        const exitCode = code ?? 1;
        const userCancelled = typeof options.wasCancelled === "function" ? options.wasCancelled() : false;
        let summary: string;
        if (options.uiMode) {
          summary = cleanAssistantChatText(conversationalOutput.trim()) || (exitCode === 0
            ? (userCancelled ? "Task was cancelled before the orchestrator started an agent." : "Task completed.")
            : `Orchestrator exited with code ${exitCode}.`);
        } else {
          summary = exitCode === 0
            ? (userCancelled
              ? "Task was cancelled before the orchestrator started an agent. No provider result is available."
              : "Task completed.")
            : `Orchestrator exited with code ${exitCode} without producing matching run state.\n${redactSecrets(stripProtocolEvents(output.slice(-4000)))}`;
        }
        notifyStatus(exitCode === 0 ? (userCancelled ? "Task cancelled before agent launch" : "Task completed") : "Orchestrator failed");
        resolve({
          exitCode,
          status: exitCode === 0 ? (userCancelled ? "cancelled_before_start" : "completed") : "failed_without_state",
          summary,
          output: redactSecrets(stripProtocolEvents(output)),
        });
      }).catch((error: unknown) => {
        if (!settled) {
          settled = true;
          reject(error);
        }
      });
      publishVisibleOutput("", true);
    });
  });
}

export class ChatRunGate {
  private active = false;

  get isRunning(): boolean {
    return this.active;
  }

  forceReset(): void {
    this.active = false;
  }

  async run<T>(operation: () => Promise<T>): Promise<T> {
    if (this.active) {
      throw new Error("A chat request is already running.");
    }
    this.active = true;
    try {
      return await operation();
    } finally {
      this.active = false;
    }
  }
}

/**
 * Ends the review pause of the saved run once the user has decided on its staged files.
 * Leaves every other state alone, such as a newer run or an open approval. Returns true when it was cleared.
 */
export async function clearStagedReviewState(statePath: string, reviewedFiles: Iterable<string>): Promise<boolean> {
  let state: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse((await readFile(statePath, "utf8")).replace(/^\uFEFF/, ""));
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return false;
    state = parsed as Record<string, unknown>;
  } catch {
    return false;
  }
  const key = (file: string) => path.resolve(file).toLowerCase();
  const reviewed = new Set([...reviewedFiles].map(key));
  if (!isStagedReviewPause(state) || !stagedFilesOf(state).some((file) => reviewed.has(key(file)))) {
    return false;
  }
  const now = new Date().toISOString();
  const events = Array.isArray(state.events) ? [...state.events] : [];
  const lastEventId = events.reduce((max: number, event: unknown) => {
    const id = Number((event as Record<string, unknown> | null)?.event_id);
    return Number.isFinite(id) ? Math.max(max, id) : max;
  }, 0);
  const event = {
    event_id: lastEventId + 1,
    event_type: "review_resolved",
    run_id: state.run_id,
    timestamp: now,
    current_status: "idle",
    sanitized_reason: "The user accepted or reverted all staged files.",
  };
  await writeAtomicJson(statePath, {
    ...state,
    previous_status: state.status,
    status: "idle",
    reviewed_at: now,
    events: [...events, event],
    latest_event: event,
  });
  return true;
}

export async function resetOrchestratorRunState(
  orchestratorScript: string,
): Promise<{ success: boolean; message: string }> {
  try {
    const appDirectory = path.dirname(path.resolve(orchestratorScript));
    const stateDir = path.join(appDirectory, "state");
    const metaPath = path.join(stateDir, "orchestrator.run.lock.meta");
    const lockPath = path.join(stateDir, "orchestrator.run.lock");
    const latestPath = path.join(stateDir, "latest.json");

    try {
      await unlink(metaPath);
    } catch {}

    try {
      await unlink(lockPath);
    } catch {}

    try {
      const raw = await readFile(latestPath, "utf8");
      const state = JSON.parse(raw.replace(/^\uFEFF/, ""));
      if (state && typeof state === "object") {
        const staleStatuses = new Set([
          "running",
          "stopped_by_safety_guard",
          "stopped_by_user_denial",
          "needs_user",
          "failed",
          "failed_without_state",
        ]);
        const curStatus = typeof state.status === "string" ? state.status.toLowerCase() : "";
        const latestEventStatus =
          state.latest_event && typeof state.latest_event === "object" && typeof state.latest_event.current_status === "string"
            ? state.latest_event.current_status.toLowerCase()
            : "";
        if (staleStatuses.has(curStatus) || staleStatuses.has(latestEventStatus)) {
          if (staleStatuses.has(curStatus)) {
            state.previous_status = state.status;
          }
          state.status = "idle";
          state.finished_at = new Date().toISOString();
        }
        delete state.pending_approval;
        delete state.active_agent;
        delete state.active_agent_label;
        delete state.active_attempt_number;
        delete state.active_agent_started_at;
        delete state.active_agent_provider;
        delete state.active_agent_model_id;
        delete state.error;
        const resetAt = new Date().toISOString();
        state.reset_at = resetAt;
        state.reset_reason = "user_reset";
        const events = Array.isArray(state.events) ? state.events : [];
        const lastEventId = events.reduce((max: number, ev: unknown) => {
          if (typeof ev === "object" && ev !== null && "event_id" in ev) {
            const id = Number((ev as Record<string, unknown>).event_id);
            return Number.isFinite(id) ? Math.max(max, id) : max;
          }
          return max;
        }, 0);
        const resetEvent = {
          event_id: lastEventId + 1,
          event_type: "run_reset",
          run_id: typeof state.run_id === "string" ? state.run_id : "latest",
          timestamp: resetAt,
          current_status: "idle",
          sanitized_reason: "State and run lock reset by user.",
        };
        if (Array.isArray(state.events)) {
          state.events.push(resetEvent);
        }
        state.latest_event = resetEvent;
        await writeFile(latestPath, JSON.stringify(state, null, 2), "utf8");
      }
    } catch {}

    return { success: true, message: "Orchestrator run state and lock cleared successfully." };
  } catch (err) {
    return { success: false, message: `Failed to reset state: ${String(err)}` };
  }
}
