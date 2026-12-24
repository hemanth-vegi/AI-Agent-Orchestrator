import type { ActivityStep, FailoverEvent, ProviderErrorEvent, TokenUsageEvent } from "./chatBackend";

/** Display names for the provider ids in provider_policy.py. */
export const PROVIDER_NAMES: Record<string, string> = {
  openrouter: "OpenRouter",
  gemini: "Gemini",
  groq: "Groq",
  zai: "Z.AI",
  cloudflare: "Cloudflare",
  cohere: "Cohere",
  nvidia: "NVIDIA",
  github: "Copilot",
  ollama: "Ollama",
};

export function formatProviderName(provider: string): string {
  const raw = String(provider || "").trim();
  return PROVIDER_NAMES[raw.toLowerCase()] ?? (raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : "");
}

/**
 * Raw tool-call tags that a model printed as text. Quoted code is matched first and kept. This is
 * the same rule as _TOOL_MARKUP_RE in provider_streaming.py.
 */
export const TOOL_MARKUP = new RegExp(
  "(\\x60{3}[\\s\\S]*?(?:\\x60{3}|$)|\\x60[^\\x60\\n]*\\x60)" +
    "|<tool_call>(?:(?!<tool_call>)[\\s\\S])*?</tool_call>" +
    "|<tool_call>(?:(?!\\n\\s*\\n|<tool_call>|\\x60{3})[\\s\\S])*" +
    "|<(?:arg_key|arg_value)>[^<]*</(?:arg_key|arg_value)>" +
    "|</?(?:tool_call|tool_response|arg_key|arg_value|function(?:=[^>\\n]*)?|parameter(?:=[^>\\n]*)?)>",
  "gi",
);

export function stripToolMarkup(text: string): string {
  return text.replace(TOOL_MARKUP, (_match, quoted) => quoted || "");
}

/** Name a route as provider/model without repeating a provider the model ID already starts with. */
export function routeLabel(provider: string, model: string): string {
  const prefix = `${provider}/`;
  let id = model;
  while (provider && id.toLowerCase().startsWith((prefix + prefix).toLowerCase())) id = id.slice(prefix.length);
  return !provider || id.toLowerCase().startsWith(prefix.toLowerCase()) ? id : prefix + id;
}

// ---------------------------------------------------------------- token counters

export interface TokenCount {
  input: number;
  output: number;
  total: number;
  /** True while any part of the count is an estimate instead of the provider's own number. */
  estimated: boolean;
}

export interface TokenTotals {
  turn: TokenCount;
  session: TokenCount;
}

const NO_TOKENS: TokenCount = { input: 0, output: 0, total: 0, estimated: false };

function addTokens(a: TokenCount, b: TokenCount): TokenCount {
  return {
    input: a.input + b.input,
    output: a.output + b.output,
    total: a.total + b.total,
    estimated: (a.estimated && a.total > 0) || (b.estimated && b.total > 0),
  };
}

/**
 * Counts tokens per turn and per chat session.
 *
 * Preflight and streaming events are running estimates of one request, so each replaces the
 * previous one. Only the final event is added for good.
 */
export class TokenMeter {
  private turn = NO_TOKENS;
  private session = NO_TOKENS;
  private inFlight?: TokenCount;

  startTurn(): void {
    this.settle();
    this.turn = NO_TOKENS;
  }

  record(usage: TokenUsageEvent): void {
    const count: TokenCount = {
      input: usage.promptTokens,
      output: usage.completionTokens,
      total: usage.totalTokens,
      estimated: usage.estimated,
    };
    if (usage.phase === "final") {
      this.inFlight = undefined;
      this.add(count);
      return;
    }
    if (usage.phase === "preflight") this.settle();
    this.inFlight = count;
  }

  /** Keeps the last estimate of a request that was cut off before its final count. */
  settle(): void {
    if (!this.inFlight) return;
    this.add({ ...this.inFlight, estimated: true });
    this.inFlight = undefined;
  }

  load(totals?: TokenTotals): void {
    this.inFlight = undefined;
    this.turn = totals?.turn ?? NO_TOKENS;
    this.session = totals?.session ?? NO_TOKENS;
  }

  snapshot(): TokenTotals {
    const live = this.inFlight ?? NO_TOKENS;
    return { turn: addTokens(this.turn, live), session: addTokens(this.session, live) };
  }

  private add(count: TokenCount): void {
    this.turn = addTokens(this.turn, count);
    this.session = addTokens(this.session, count);
  }
}

// ---------------------------------------------------------------- activity steps

/** Shown from launch until the first real step arrives. */
export const STARTING_STEP_ID = "starting";
const MAX_STEPS = 80;

function baseNames(detail: string): string {
  const names = detail.split(",").map((item) => {
    const name = item.trim().split(/[\\/]/).pop() || item.trim();
    return name === "." ? "project folder" : name;
  }).filter(Boolean);
  return names.length > 2 ? `${names[0]} +${names.length - 1} more` : names.join(", ");
}

/** "openrouter/free" is one model ID, so it keeps its first half. */
export function shortModelName(provider: string, model: string): string {
  return provider.toLowerCase() === "openrouter" && !model.includes("/") ? `${provider}/${model}` : model;
}

const MAX_DRAFT_CHARS = 4000;

/** Moves text that is not part of the answer under the step that wrote it. */
export function attachDraft(steps: ActivityStep[], draft: string): ActivityStep[] {
  if (!draft.trim()) return steps;
  const index = steps.map((step) => step.kind).lastIndexOf("thinking");
  if (index < 0) return steps;
  const text = draft.length > MAX_DRAFT_CHARS ? `${draft.slice(0, MAX_DRAFT_CHARS)}\n… (shortened)` : draft;
  return steps.map((step, i) => (i === index ? { ...step, outputPreview: text } : step));
}

/** Turns a backend agent_step into the wording and status shown in the activity card. */
export function describeAgentStep(event: {
  kind: string;
  label: string;
  detail: string;
  status: ActivityStep["status"];
}): Pick<ActivityStep, "kind" | "label" | "detail" | "status"> {
  const { label, detail, status } = event;
  const running = status === "running";
  switch (event.kind) {
    case "route": {
      // This step stays open for the agent's whole run, but the routing itself is already done.
      const [provider, ...model] = detail.split("/");
      const routed = model.length > 0 && !/\s/.test(provider);
      return {
        kind: "route",
        label: routed ? `Routed to ${formatProviderName(provider)}` : label,
        detail: routed ? shortModelName(provider, model.join("/")) : detail,
        status: "done",
      };
    }
    case "read":
      return detail && status !== "error"
        ? { kind: "read", label: `${running ? "Reading" : "Read"} ${baseNames(detail)}`, detail, status }
        : { kind: "read", label, detail, status };
    case "edit":
      return detail && status !== "error"
        ? { kind: "edit", label: `${running ? "Editing" : "Edited"} ${baseNames(detail)}`, detail, status }
        : { kind: "edit", label, detail, status };
    case "failover":
      return { kind: "failover", label, detail, status: status === "error" ? "error" : "warning" };
    case "think":
      return { kind: "thinking", label, detail: status === "error" ? detail : "", status };
    case "verify":
      return { kind: "info", label, detail, status };
    default:
      return { kind: "progress", label, detail, status };
  }
}

/** Turns target_resolver.py's bracketed summary into one short row, or nothing when it adds nothing. */
export function describeTarget(summary: string): Pick<ActivityStep, "label" | "detail" | "status"> | undefined {
  const field = (name: string) => new RegExp(`\\[${name}[^\\]]*\\]:[ \\t]*([^\\r\\n]+)`).exec(summary)?.[1].trim();
  const row = (label: string, detail = "", status: ActivityStep["status"] = "done") => ({ label, detail, status });
  const unverified = field("FILE NOT VERIFIED");
  if (unverified) return row("File change not verified", unverified, "warning");
  const verified = field("FILE ");
  if (verified) return row(`Verified ${baseNames(verified.replace(/ \(\d+ bytes;.*$/, ""))}`);
  if (field("OUTPUT MODE") || field("WORKSPACE PATH")) return undefined;
  const folder = field("TARGET WORKSPACE");
  if (folder) return row(`Working in ${baseNames(folder)}`, folder);
  const target = field("TARGET DESTINATION");
  if (!target) return summary.trim() ? row(summary.trim()) : undefined;
  return /^[A-Za-z]:[\\/]|^\//.test(target) ? row(`Target: ${baseNames(target)}`, target) : row("Answering in chat");
}

function lastFailover(steps: ActivityStep[]): ActivityStep | undefined {
  return [...steps].reverse().find((step) => step.kind === "failover");
}

/** Adds a step, or updates the one with the same id, and returns the new list. */
export function mergeActivityStep(steps: ActivityStep[], step: ActivityStep): ActivityStep[] {
  if (step.kind === "failover" && step.status === "warning") {
    // The failover event already produced the "A 429 → B" row for the same switch.
    const target = /^Switched to ([^/\s]+)\//.exec(step.label);
    if (step.label.startsWith("Switching to ")) return steps;
    if (target && lastFailover(steps)?.label.endsWith(`→ ${formatProviderName(target[1])}`)) return steps;
  }
  const index = steps.findIndex((item) => item.id === step.id);
  if (index >= 0) {
    // Staged files already have their own rows by the time the edit step that made them closes.
    if (step.kind === "edit" && step.status === "done" && !step.path && step.detail) {
      const shown = steps.slice(index + 1).filter((item) => item.path && (item.kind === "edit" || item.kind === "create"));
      const names = step.detail.split(",").map((item) => baseNames(item));
      if (names.every((name) => shown.some((item) => baseNames(item.path!) === name))) {
        return steps.filter((_, i) => i !== index);
      }
    }
    return steps.map((item, i) => (i === index ? { ...item, ...step } : item));
  }
  const earlier = steps
    .filter((item) => item.id !== STARTING_STEP_ID)
    // Progress notes have no closing event, so the next step closes them.
    .map((item) => (item.kind === "progress" && item.status === "running" ? { ...item, status: "done" as const } : item));
  return [...earlier, step].slice(-MAX_STEPS);
}

export function addProviderErrorStep(steps: ActivityStep[], error: ProviderErrorEvent): ActivityStep[] {
  return mergeActivityStep(steps, {
    id: `provider-error-${steps.length}-${Date.now()}`,
    kind: "failover",
    label: `${formatProviderName(error.provider || error.agent)} ${error.statusCode ?? "failed"}`,
    detail: error.reason,
    status: "error",
    timestamp: new Date().toISOString(),
  });
}

/** Turns the provider's error row into "OpenRouter 429 → Groq", or adds that row. */
export function addFailoverStep(steps: ActivityStep[], event: FailoverEvent): ActivityStep[] {
  const from = `${formatProviderName(event.fromProvider || event.fromAgent)}${event.statusCode ? ` ${event.statusCode}` : ""}`;
  const to = formatProviderName(event.toProvider || event.toAgent);
  const last = steps[steps.length - 1];
  const upgrade = last?.kind === "failover" && last.status === "error"
    && last.label.startsWith(formatProviderName(event.fromProvider || event.fromAgent));
  return mergeActivityStep(steps, {
    id: upgrade ? last.id : `failover-${steps.length}-${Date.now()}`,
    kind: "failover",
    label: `${from} → ${to}`,
    detail: event.reason || event.toModel,
    status: "warning",
    timestamp: new Date().toISOString(),
  });
}

/** Closes every step that is still open when the turn ends. */
export function closeSteps(steps: ActivityStep[], status: "done" | "error"): ActivityStep[] {
  return steps
    .filter((step) => step.id !== STARTING_STEP_ID)
    .map((step) => (step.status === "running" ? { ...step, status } : step));
}
