import { spawn, type ChildProcess } from "node:child_process";
import * as path from "node:path";

type TaskkillSpawner = typeof spawn;

export function isProcessAlive(pid: number, probe: typeof process.kill = process.kill): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    probe(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

export function terminateChildProcessTree(
  child: Pick<ChildProcess, "pid" | "exitCode" | "kill">,
  platform = process.platform,
  spawnTaskkill: TaskkillSpawner = spawn,
): boolean {
  if (child.exitCode !== null) return false;
  if (platform !== "win32" || !child.pid) {
    return child.kill();
  }

  const systemRoot = process.env.SystemRoot || "C:\\Windows";
  const taskkillPath = path.join(systemRoot, "System32", "taskkill.exe");
  try {
    const killer = spawnTaskkill(taskkillPath, ["/PID", String(child.pid), "/T", "/F"], {
      shell: false,
      windowsHide: true,
      stdio: "ignore",
    });
    const fallback = () => {
      if (child.exitCode === null) child.kill();
    };
    killer.once("error", fallback);
    killer.once("close", (code) => {
      if (code !== 0) fallback();
    });
    return true;
  } catch {
    return child.kill();
  }
}
