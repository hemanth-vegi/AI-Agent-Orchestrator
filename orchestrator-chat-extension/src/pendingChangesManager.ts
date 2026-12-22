import * as fs from "fs";
import * as path from "path";

export interface StagedFileSummary {
  filePath: string;
  name: string;
  status: "added" | "modified" | "deleted";
  additions: number;
  deletions: number;
  diskMissing: boolean;
}

export interface StagedChangesSummary {
  modifiedCount: number;
  totalAdditions: number;
  totalDeletions: number;
  files: string[];
  details: StagedFileSummary[];
}

interface StagedFileEntry {
  filePath: string;
  content: string;
  originalContent: string | null;
  /** Exact bytes before the change; undefined when the file existed but could not be read. */
  originalBytes: Buffer | null | undefined;
  existedAtStageTime: boolean;
  additions: number;
  deletions: number;
}

export type UndoPlan =
  | { ok: true; filePath: string; restore: Buffer | null }
  | { ok: false; message: string };

/**
 * Computes a lightweight line-level additions/deletions estimate between
 * original and proposed content using a frequency-aware line multiset + LCS fallback.
 */
export function computeLineDiffStats(
  originalContent: string | null,
  newContent: string,
): { additions: number; deletions: number } {
  const splitLines = (text: string): string[] => {
    if (!text) return [];
    const normalized = text.replace(/\r\n/g, "\n");
    const lines = normalized.split("\n");
    if (lines.length > 0 && lines[lines.length - 1] === "") {
      lines.pop();
    }
    return lines;
  };

  const oldLines = originalContent !== null ? splitLines(originalContent) : [];
  const newLines = splitLines(newContent);

  if (oldLines.length === 0) {
    return { additions: newLines.length, deletions: 0 };
  }
  if (newLines.length === 0) {
    return { additions: 0, deletions: oldLines.length };
  }

  // Exact LCS for reasonably sized files; multiset diff fallback for huge files
  if (oldLines.length * newLines.length <= 250_000) {
    const m = oldLines.length;
    const n = newLines.length;
    let prev = new Int32Array(n + 1);
    let curr = new Int32Array(n + 1);
    for (let i = 1; i <= m; i += 1) {
      for (let j = 1; j <= n; j += 1) {
        if (oldLines[i - 1] === newLines[j - 1]) {
          curr[j] = prev[j - 1] + 1;
        } else {
          curr[j] = prev[j] >= curr[j - 1] ? prev[j] : curr[j - 1];
        }
      }
      const tmp = prev;
      prev = curr;
      curr = tmp;
      curr.fill(0);
    }
    const common = prev[n];
    return {
      additions: n - common,
      deletions: m - common,
    };
  }

  const oldCounts = new Map<string, number>();
  for (const line of oldLines) {
    oldCounts.set(line, (oldCounts.get(line) ?? 0) + 1);
  }
  let common = 0;
  for (const line of newLines) {
    const count = oldCounts.get(line) ?? 0;
    if (count > 0) {
      common += 1;
      oldCounts.set(line, count - 1);
    }
  }
  return {
    additions: newLines.length - common,
    deletions: oldLines.length - common,
  };
}

/**
 * In-memory staging buffer that intercepts file writes during an agent run
 * and commits or discards them atomically on user review ("Accept all" / "Reject all").
 */
export class PendingChangesManager {
  private readonly stagedChanges: Map<string, StagedFileEntry> = new Map();
  private readonly acceptedChanges: Map<string, StagedFileEntry> = new Map();
  private readonly preEditSnapshots: Map<string, { content: string | null; existed: boolean }> = new Map();
  private readonly listeners: Set<(changedPath?: string) => void> = new Set();

  private normalizeKey(filePath: string): string {
    const resolved = path.resolve(filePath);
    return process.platform === "win32" ? resolved.toLowerCase() : resolved;
  }

  /**
   * Captures a one-time pre-edit snapshot of a file before it is modified so
   * "View Diff" can open VS Code's native diff viewer against the exact
   * pre-edit contents even for non-staged direct writes.
   */
  public captureSnapshot(filePath: string): void {
    const resolved = path.resolve(filePath);
    const key = this.normalizeKey(resolved);
    if (this.preEditSnapshots.has(key)) {
      return;
    }
    try {
      if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
        this.preEditSnapshots.set(key, {
          content: fs.readFileSync(resolved, "utf8"),
          existed: true,
        });
      } else {
        this.preEditSnapshots.set(key, { content: null, existed: false });
      }
    } catch {
      this.preEditSnapshots.set(key, { content: null, existed: false });
    }
  }

  public hasSnapshot(filePath: string): boolean {
    return this.preEditSnapshots.has(this.normalizeKey(filePath));
  }

  public getSnapshot(filePath: string): { content: string | null; existed: boolean } | undefined {
    return this.preEditSnapshots.get(this.normalizeKey(filePath));
  }

  public clearSnapshots(): void {
    this.preEditSnapshots.clear();
  }

  /**
   * Computes `+added / -removed` line counts and normalized status for a file
   * path using staged changes first, then the pre-edit snapshot if available.
   */
  public getDiffStatsForFile(filePath: string): {
    additions?: number;
    deletions?: number;
    inferredStatus?: "created" | "modified" | "deleted";
  } {
    const resolved = path.resolve(filePath);
    const key = this.normalizeKey(resolved);
    const staged = this.stagedChanges.get(key);
    if (staged) {
      return {
        additions: staged.additions,
        deletions: staged.deletions,
        inferredStatus: staged.existedAtStageTime ? "modified" : "created",
      };
    }
    const snap = this.preEditSnapshots.get(key);
    if (!snap) {
      return {};
    }
    let afterExists = false;
    let afterContent = "";
    try {
      if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
        afterExists = true;
        afterContent = fs.readFileSync(resolved, "utf8");
      }
    } catch {
      afterExists = false;
    }
    if (!snap.existed && afterExists) {
      const stats = computeLineDiffStats(null, afterContent);
      return { additions: stats.additions, deletions: stats.deletions, inferredStatus: "created" };
    }
    if (snap.existed && !afterExists) {
      const stats = computeLineDiffStats(snap.content ?? "", "");
      return { additions: stats.additions, deletions: stats.deletions, inferredStatus: "deleted" };
    }
    if (snap.existed && afterExists) {
      const stats = computeLineDiffStats(snap.content ?? "", afterContent);
      return { additions: stats.additions, deletions: stats.deletions, inferredStatus: "modified" };
    }
    return {};
  }

  public onDidChange(listener: (changedPath?: string) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private notifyChange(changedPath?: string): void {
    for (const listener of this.listeners) {
      try {
        listener(changedPath);
      } catch {
        // Never allow listener errors to disrupt staging
      }
    }
  }

  /**
   * Intercepts a full-file write and stores the proposed content in memory
   * without touching the filesystem.
   */
  public stageFile(filePath: string, content: string): { ok: boolean; message: string } {
    const resolved = path.resolve(filePath);
    const key = this.normalizeKey(resolved);
    const existing = this.stagedChanges.get(key);

    let originalContent: string | null;
    let originalBytes: Buffer | null | undefined;
    let existedAtStageTime: boolean;

    if (existing) {
      originalBytes = existing.originalBytes;
      originalContent = existing.originalContent;
      existedAtStageTime = existing.existedAtStageTime;
    } else {
      try {
        if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
          originalBytes = fs.readFileSync(resolved);
          originalContent = originalBytes.toString("utf8");
          existedAtStageTime = true;
        } else {
          originalContent = null;
          originalBytes = null;
          existedAtStageTime = false;
        }
      } catch {
        originalContent = null;
        originalBytes = undefined;
        existedAtStageTime = false;
      }
    }

    const { additions, deletions } = computeLineDiffStats(originalContent, content);
    if (!this.preEditSnapshots.has(key)) {
      this.preEditSnapshots.set(key, {
        content: originalContent,
        existed: existedAtStageTime,
      });
    }
    this.stagedChanges.set(key, {
      filePath: resolved,
      content,
      originalContent,
      originalBytes,
      existedAtStageTime,
      additions,
      deletions,
    });
    this.notifyChange(resolved);
    return { ok: true, message: "File changes staged for user review." };
  }

  /**
   * Intercepts a targeted surgical replacement (replace_file_content) in memory
   * without touching the filesystem.
   */
  public stageReplace(
    filePath: string,
    target: string,
    replacement: string,
  ): { ok: boolean; message: string } {
    const resolved = path.resolve(filePath);
    const key = this.normalizeKey(resolved);
    const existing = this.stagedChanges.get(key);

    let currentContent: string;
    if (existing) {
      currentContent = existing.content;
    } else {
      try {
        if (!fs.existsSync(resolved) || !fs.statSync(resolved).isFile()) {
          return { ok: false, message: `Cannot replace content: file not found at '${resolved}'.` };
        }
        currentContent = fs.readFileSync(resolved, "utf8");
      } catch (err) {
        return { ok: false, message: `Failed to read '${resolved}': ${String(err)}` };
      }
    }

    if (!target || !currentContent.includes(target)) {
      return { ok: false, message: `Target snippet not found in '${path.basename(resolved)}'.` };
    }

    const updated = currentContent.replace(target, replacement);
    return this.stageFile(resolved, updated);
  }

  public getStagedContent(filePath: string): string | undefined {
    const entry = this.stagedChanges.get(this.normalizeKey(filePath));
    return entry?.content;
  }

  public getOriginalContent(filePath: string): string {
    const entry = this.stagedChanges.get(this.normalizeKey(filePath));
    if (entry && entry.originalContent !== null) {
      return entry.originalContent;
    }
    const resolved = path.resolve(filePath);
    try {
      if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
        return fs.readFileSync(resolved, "utf8");
      }
    } catch {
      // File may not exist yet or was deleted mid-generation
    }
    return "";
  }

  public hasStagedChanges(): boolean {
    return this.stagedChanges.size > 0;
  }

  public getSummary(): StagedChangesSummary {
    const files: string[] = [];
    const details: StagedFileSummary[] = [];
    let totalAdditions = 0;
    let totalDeletions = 0;

    for (const entry of this.stagedChanges.values()) {
      const existsNow = (() => {
        try {
          return fs.existsSync(entry.filePath);
        } catch {
          return false;
        }
      })();
      const diskMissing = entry.existedAtStageTime && !existsNow;
      const status: "added" | "modified" | "deleted" = entry.existedAtStageTime ? "modified" : "added";

      files.push(entry.filePath);
      details.push({
        filePath: entry.filePath,
        name: path.basename(entry.filePath),
        status,
        additions: entry.additions,
        deletions: entry.deletions,
        diskMissing,
      });
      totalAdditions += entry.additions;
      totalDeletions += entry.deletions;
    }

    return {
      modifiedCount: this.stagedChanges.size,
      totalAdditions,
      totalDeletions,
      files,
      details,
    };
  }

  /**
   * Writes all staged changes to disk simultaneously and clears the staging buffer.
   */
  public commitAll(): { committedCount: number; files: string[] } {
    const committed: string[] = [];
    for (const [key, entry] of this.stagedChanges) {
      this.writeEntry(key, entry);
      committed.push(entry.filePath);
    }
    this.stagedChanges.clear();
    this.notifyChange();
    return { committedCount: committed.length, files: committed };
  }

  private writeEntry(key: string, entry: StagedFileEntry): void {
    fs.mkdirSync(path.dirname(entry.filePath), { recursive: true });
    fs.writeFileSync(entry.filePath, entry.content, "utf8");
    this.acceptedChanges.set(key, entry);
  }

  /** Writes one staged file to disk. Returns false when the path is not staged. */
  public commitFile(filePath: string): boolean {
    const key = this.normalizeKey(filePath);
    const entry = this.stagedChanges.get(key);
    if (!entry) return false;
    this.writeEntry(key, entry);
    this.stagedChanges.delete(key);
    this.notifyChange(entry.filePath);
    return true;
  }

  /** Drops one staged file without touching disk. Returns false when the path is not staged. */
  public discardFile(filePath: string): boolean {
    const key = this.normalizeKey(filePath);
    const entry = this.stagedChanges.get(key);
    if (!entry) return false;
    this.stagedChanges.delete(key);
    this.notifyChange(entry.filePath);
    return true;
  }

  /**
   * Says how to restore an accepted file. Refuses when the file changed after it was accepted,
   * because restoring would then destroy work the agent did not do.
   */
  public planUndo(filePath: string): UndoPlan {
    const entry = this.acceptedChanges.get(this.normalizeKey(filePath));
    if (!entry || entry.originalBytes === undefined) {
      return { ok: false, message: "No earlier version of this file is available." };
    }
    try {
      if (fs.readFileSync(entry.filePath, "utf8") !== entry.content) {
        return { ok: false, message: "The file changed after you accepted it, so it was left as it is." };
      }
    } catch {
      return { ok: false, message: "The file is no longer on disk." };
    }
    return { ok: true, filePath: entry.filePath, restore: entry.originalBytes };
  }

  public canUndo(filePath: string): boolean {
    return this.planUndo(filePath).ok;
  }

  public forgetAccepted(filePath?: string): void {
    if (filePath === undefined) this.acceptedChanges.clear();
    else this.acceptedChanges.delete(this.normalizeKey(filePath));
  }

  /**
   * Discards all staged changes without modifying any file on disk.
   */
  public discardAll(): { discardedCount: number } {
    const count = this.stagedChanges.size;
    this.stagedChanges.clear();
    this.notifyChange();
    return { discardedCount: count };
  }

  /**
   * Releases all staged buffers and listeners to prevent memory leaks.
   */
  public dispose(): void {
    this.stagedChanges.clear();
    this.acceptedChanges.clear();
    this.preEditSnapshots.clear();
    this.listeners.clear();
  }
}
