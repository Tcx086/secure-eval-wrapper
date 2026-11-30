import { constants } from "node:fs";
import { access, mkdir, open, readFile, rename, stat, unlink } from "node:fs/promises";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { canonicalJson, sha256 } from "./identity.js";

let replaceSequence = 0;
const replacements = new Map<string, Promise<{ sha256: string; bytes: number }>>();

export function atomicTemporaryPath(target: string, pid: number, nonce: number): string {
  return `${target}.${pid}.${nonce}.tmp`;
}

export async function atomicWriteJson(target: string, value: unknown): Promise<{ sha256: string; bytes: number }> {
  await mkdir(path.dirname(target), { recursive: true });
  const data = Buffer.from(`${canonicalJson(value)}\n`, "utf8");
  const temporary = atomicTemporaryPath(target, process.pid, Date.now());
  const handle = await open(temporary, "wx");
  try {
    await handle.writeFile(data);
    await handle.sync();
  } finally {
    await handle.close();
  }
  try {
    await access(target, constants.F_OK);
    await unlink(temporary);
    throw new Error(`immutable target already exists: ${target}`);
  } catch (error) {
    if (error instanceof Error && error.message.startsWith("immutable target")) throw error;
  }
  await rename(temporary, target);
  await syncDirectory(path.dirname(target));
  return { sha256: sha256(data), bytes: data.byteLength };
}

export async function atomicWriteText(target: string, value: string): Promise<{ sha256: string; bytes: number }> {
  await mkdir(path.dirname(target), { recursive: true });
  const data = Buffer.from(value, "utf8");
  const temporary = atomicTemporaryPath(target, process.pid, Date.now());
  const handle = await open(temporary, "wx");
  try { await handle.writeFile(data); await handle.sync(); }
  finally { await handle.close(); }
  try {
    await access(target, constants.F_OK);
    await unlink(temporary);
    throw new Error(`immutable target already exists: ${target}`);
  } catch (error) {
    if (error instanceof Error && error.message.startsWith("immutable target")) throw error;
  }
  await rename(temporary, target);
  await syncDirectory(path.dirname(target));
  return { sha256: sha256(data), bytes: data.byteLength };
}

export async function atomicReplaceJson(target: string, value: unknown): Promise<{ sha256: string; bytes: number }> {
  const key = path.resolve(target);
  const data = Buffer.from(`${canonicalJson(value)}\n`, "utf8");
  const pending = (replacements.get(key) ?? Promise.resolve()).catch(() => {}).then(() => replaceJson(key, data));
  replacements.set(key, pending);
  try { return await pending; }
  finally { if (replacements.get(key) === pending) replacements.delete(key); }
}

async function replaceJson(target: string, data: Buffer): Promise<{ sha256: string; bytes: number }> {
  await mkdir(path.dirname(target), { recursive: true });
  const temporary = atomicTemporaryPath(target, process.pid, ++replaceSequence);
  let owned = false;
  try {
    const handle = await open(temporary, "wx");
    owned = true;
    try { await handle.writeFile(data); await handle.sync(); }
    finally { await handle.close(); }
    let firstError: unknown;
    for (let attempt = 0; ; attempt++) {
      try { await rename(temporary, target); break; }
      catch (error) {
        firstError ??= error;
        if (process.platform !== "win32" || !["EPERM", "EBUSY"].includes((error as NodeJS.ErrnoException).code ?? "")) throw error;
        if (attempt === 4) throw firstError;
        // Keep the closed, fsynced temp and the old target intact during contention.
        await delay(20 * 2 ** attempt); // At most four retries / 300 ms backoff.
      }
    }
    owned = false;
    await syncDirectory(path.dirname(target));
  } finally {
    if (owned) await unlink(temporary).catch(() => {});
  }
  return { sha256: sha256(data), bytes: data.byteLength };
}

export async function syncDirectory(directory: string): Promise<void> {
  let handle;
  try {
    handle = await open(directory, "r");
    await handle.sync();
  } catch (error) {
    // Windows does not permit opening directories as files; rename still provides atomic visibility.
    if (process.platform !== "win32") throw error;
  } finally {
    await handle?.close();
  }
}

export async function readJson<T>(target: string): Promise<T> {
  return JSON.parse(await readFile(target, "utf8")) as T;
}

export async function verifyFile(target: string, expectedSha256: string, expectedBytes?: number): Promise<void> {
  const metadata = await stat(target);
  if (expectedBytes !== undefined && metadata.size !== expectedBytes) throw new Error(`file size mismatch: ${target}`);
  if (sha256(await readFile(target)) !== expectedSha256) throw new Error(`file hash mismatch: ${target}`);
}
