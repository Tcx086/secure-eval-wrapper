import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { L2LiveCanarySession, renderL2LiveCanaryMarkdown } from "./ws/l2/live-canary";
import { HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS, runWsLiveSmoke, type WsLiveSmokeVenue } from "./ws/live-smoke-runner";

const HARD_MAX_MESSAGES = 10_000;
const CANARY_VENUES = ["binance", "okx", "bybit"] as const;
const credentialArgPattern = /(api[-_]?key|secret|credential|token|private|account)/i;

export interface L2LiveCanaryCliOptions {
  venues: WsLiveSmokeVenue[];
  maxRuntimeMs: number;
  maxMessages: number;
  writeTranscript: boolean;
  outputRoot: string;
}

export function validateL2LiveCanaryGuards(env: NodeJS.ProcessEnv): void {
  if (env.CONFIRM_L2_LIVE_CANARY !== "YES") throw new Error("Refusing live L2 canary. Set CONFIRM_L2_LIVE_CANARY=YES to run it.");
  if (env.CI && env.ALLOW_L2_CANARY_IN_CI !== "YES") throw new Error("Refusing live L2 canary in CI without ALLOW_L2_CANARY_IN_CI=YES.");
}

export function parseL2LiveCanaryArgs(args: readonly string[]): L2LiveCanaryCliOptions {
  let venues: WsLiveSmokeVenue[] = [...CANARY_VENUES];
  let maxRuntimeMs = 30_000;
  let maxMessages = 2_000;
  let writeTranscript = false;
  let outputRoot = "E:\\microstructure\\runtime-state\\l2-canary";

  for (let index = 0; index < args.length; index += 1) {
    const arg = args[index]!;
    rejectCredentialArg(arg);
    if (arg === "--write-transcript") {
      writeTranscript = true;
      continue;
    }
    const [name, inline] = arg.includes("=") ? arg.split("=", 2) : [arg, undefined];
    const value = inline ?? args[++index];
    if (!value || value.startsWith("--")) throw new Error(`${name} requires a value`);
    rejectCredentialArg(value);
    if (name === "--venue") venues = parseVenues(value);
    else if (name === "--max-runtime-ms") maxRuntimeMs = boundedPositive(value, HARD_MAX_WS_LIVE_SMOKE_RUNTIME_MS, name);
    else if (name === "--max-messages") maxMessages = boundedPositive(value, HARD_MAX_MESSAGES, name);
    else if (name === "--output-root") outputRoot = value;
    else throw new Error(`Unknown L2 live canary argument: ${name}`);
  }
  return { venues, maxRuntimeMs, maxMessages, writeTranscript, outputRoot };
}

export async function main(argv = process.argv.slice(2), env = process.env): Promise<void> {
  try {
    validateL2LiveCanaryGuards(env);
    const options = parseL2LiveCanaryArgs(argv);
    const canary = new L2LiveCanarySession({ captureTranscript: options.writeTranscript });
    const controller = new AbortController();
    const onSigint = () => controller.abort();
    process.once("SIGINT", onSigint);
    const smoke = await runWsLiveSmoke({
      venues: options.venues,
      symbols: ["BTC"],
      marketType: "perp",
      booksOnly: true,
      l2Canary: canary,
      maxRuntimeMs: options.maxRuntimeMs,
      maxMessages: options.maxMessages,
      signal: controller.signal
    });
    process.off("SIGINT", onSigint);
    const report = canary.report();
    let outputDirectory: string | null = null;
    if (options.writeTranscript) {
      outputDirectory = await writeArtifacts(options.outputRoot, report, canary.transcriptText());
    }
    console.log(JSON.stringify({ ...smoke, l2Canary: report, outputDirectory }, null, 2));
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error));
    process.exitCode = 1;
  }
}

async function writeArtifacts(outputRoot: string, report: ReturnType<L2LiveCanarySession["report"]>, transcript: string): Promise<string> {
  const root = path.resolve(outputRoot);
  const repository = findRepositoryRoot(process.cwd());
  if (repository && isWithin(repository, root)) throw new Error("L2 canary artifacts must be written outside the repository.");
  const runId = `${new Date().toISOString().replace(/[:.]/g, "-")}-${randomUUID().slice(0, 8)}`;
  const directory = path.join(root, runId);
  await mkdir(directory, { recursive: true });
  await Promise.all([
    writeFile(path.join(directory, "raw.jsonl"), transcript, "utf8"),
    writeFile(path.join(directory, "report.json"), `${JSON.stringify(report, null, 2)}\n`, "utf8"),
    writeFile(path.join(directory, "report.md"), renderL2LiveCanaryMarkdown(report), "utf8")
  ]);
  return directory;
}

function parseVenues(value: string): WsLiveSmokeVenue[] {
  const venue = value.toLowerCase();
  if (venue === "all") return [...CANARY_VENUES];
  if (venue === "binance" || venue === "okx" || venue === "bybit") return [venue];
  throw new Error(`Unsupported L2 live canary venue: ${value}`);
}

function boundedPositive(value: string, maximum: number, name: string): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed <= 0) throw new Error(`${name} must be a positive number`);
  return Math.min(Math.floor(parsed), maximum);
}

function rejectCredentialArg(value: string): void {
  if (credentialArgPattern.test(value)) throw new Error("Private credentials, tokens, and account arguments are not accepted by the L2 canary.");
}

function findRepositoryRoot(cwd: string): string | null {
  let current = path.resolve(cwd);
  while (true) {
    if (existsSync(path.join(current, ".git"))) return current;
    const parent = path.dirname(current);
    if (parent === current) return null;
    current = parent;
  }
}

function isWithin(parent: string, child: string): boolean {
  const relative = path.relative(parent, child);
  return relative === "" || (!relative.startsWith("..") && !path.isAbsolute(relative));
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) void main();
