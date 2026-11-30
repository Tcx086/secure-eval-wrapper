import { randomUUID } from "node:crypto";
import { spawn, type ChildProcess, type SpawnOptions } from "node:child_process";

export interface OwnedProcess {
  runtime_instance_id: string;
  job_id: string;
  owned_pid: number;
  started_at: string;
  ownership_token: string;
  child: ChildProcess;
}

export class ProcessOwner {
  private readonly children = new Map<number, OwnedProcess>();

  constructor(readonly runtimeInstanceId: string) {}

  spawn(jobId: string, executable: string, args: readonly string[], options: SpawnOptions = {}): OwnedProcess {
    if (options.detached) throw new Error("owned workers cannot detach");
    if (!executable || !Array.isArray(args) || args.some((value) => typeof value !== "string")) throw new Error("process command must be an executable plus argument array");
    const ownershipToken = randomUUID();
    const child = spawn(executable, [...args], {
      ...options,
      shell: false,
      windowsHide: true,
      env: { ...process.env, ...options.env, F0_RUNTIME_INSTANCE_ID: this.runtimeInstanceId, F0_OWNERSHIP_TOKEN: ownershipToken }
    });
    if (!child.pid) throw new Error("child process did not expose a PID");
    const owned: OwnedProcess = {
      runtime_instance_id: this.runtimeInstanceId,
      job_id: jobId,
      owned_pid: child.pid,
      started_at: new Date().toISOString(),
      ownership_token: ownershipToken,
      child
    };
    this.children.set(child.pid, owned);
    child.once("exit", () => this.children.delete(owned.owned_pid));
    return owned;
  }

  isOwned(pid: number): boolean { return this.children.has(pid); }
  ownedPids(): number[] { return [...this.children.keys()].sort((a, b) => a - b); }

  stopExact(pid: number, signal: NodeJS.Signals = "SIGTERM"): boolean {
    const owned = this.children.get(pid);
    if (!owned) throw new Error(`refusing to stop unowned PID ${pid}`);
    return owned.child.kill(signal);
  }

  stopAllOwned(signal: NodeJS.Signals = "SIGTERM"): void {
    for (const pid of this.ownedPids()) this.stopExact(pid, signal);
  }
}
