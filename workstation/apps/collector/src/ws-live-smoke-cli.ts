import { existsSync } from "node:fs";
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import {
  DEFAULT_WS_LIVE_SMOKE_MAX_MESSAGES,
  DEFAULT_WS_LIVE_SMOKE_SYMBOLS,
  DEFAULT_WS_LIVE_SMOKE_VENUES,
  clampWsLiveSmokeRuntimeMs,
  runWsLiveSmoke,
  type WsLiveSmokeReport,
  type WsLiveSmokeVenue
} from "./ws/live-smoke-runner";
import { renderWsLiveSmokeMarkdown } from "./ws/live-smoke-report";

export interface WsLiveSmokeCliOptions {
  venues: WsLiveSmokeVenue[];
  symbols: string[];
  maxRuntimeMs: number;
  maxMessages: number;
  writeReport: boolean;
}

const reportRelativePath = path.join("reports", "ws-smoke", "PHASE_6_3_WS_LIVE_SMOKE_REPORT.md");
const credentialArgPattern = /(api[-_]?key|secret|credential|token|listen[-_]?key|private|account)/i;

export function validateWsLiveSmokeGuards(env: NodeJS.ProcessEnv): void {
  if (env.CONFIRM_WS_LIVE_SMOKE !== "YES") {
    throw new Error("Refusing live WebSocket smoke. Set CONFIRM_WS_LIVE_SMOKE=YES to run the guarded bounded smoke.");
  }

  if (env.CI && env.ALLOW_WS_SMOKE_IN_CI !== "YES") {
    throw new Error("Refusing live WebSocket smoke in CI. Set ALLOW_WS_SMOKE_IN_CI=YES only for an explicit guarded CI smoke.");
  }
}

export function parseWsLiveSmokeArgs(args: readonly string[]): WsLiveSmokeCliOptions {
  let venueValue = "all";
  let symbols: string[] = [...DEFAULT_WS_LIVE_SMOKE_SYMBOLS];
  let maxRuntimeMs = clampWsLiveSmokeRuntimeMs(undefined);
  let maxMessages = DEFAULT_WS_LIVE_SMOKE_MAX_MESSAGES;
  let writeReport = false;

  for (let index = 0; index < args.length; index += 1) {
    const arg = args[index];
    rejectCredentialArg(arg);

    if (arg === "--write-report") {
      writeReport = true;
      continue;
    }

    const [name, inlineValue] = arg.includes("=") ? arg.split("=", 2) : [arg, undefined];
    const value = inlineValue ?? args[index + 1];

    if (name === "--venue") {
      if (inlineValue === undefined) index += 1;
      venueValue = requireValue(name, value);
      continue;
    }

    if (name === "--symbols") {
      if (inlineValue === undefined) index += 1;
      symbols = parseSymbols(requireValue(name, value));
      continue;
    }

    if (name === "--max-runtime-ms") {
      if (inlineValue === undefined) index += 1;
      maxRuntimeMs = clampWsLiveSmokeRuntimeMs(Number(requireValue(name, value)));
      continue;
    }

    if (name === "--max-messages") {
      if (inlineValue === undefined) index += 1;
      maxMessages = parseMaxMessages(requireValue(name, value));
      continue;
    }

    throw new Error(`Unknown ws live smoke argument: ${arg}`);
  }

  return {
    venues: parseVenues(venueValue),
    symbols,
    maxRuntimeMs,
    maxMessages,
    writeReport
  };
}

export function resolveWsLiveSmokeReportPath(cwd = process.cwd()): string {
  const repositoryRoot = resolveRepositoryRoot(cwd);
  const reportPath = path.resolve(repositoryRoot, reportRelativePath);
  const reportDir = path.resolve(repositoryRoot, "reports", "ws-smoke");
  const relative = path.relative(reportDir, reportPath);
  if (relative.startsWith("..") || path.isAbsolute(relative)) {
    throw new Error("Resolved WebSocket smoke report path escaped reports/ws-smoke");
  }
  return reportPath;
}

function resolveRepositoryRoot(cwd: string): string {
  let current = path.resolve(cwd);
  while (true) {
    if (existsSync(path.join(current, ".git")) || existsSync(path.join(current, "apps", "collector", "package.json"))) {
      return current;
    }

    const parent = path.dirname(current);
    if (parent === current) {
      return path.resolve(cwd);
    }
    current = parent;
  }
}

export async function writeWsLiveSmokeMarkdownReport(report: WsLiveSmokeReport, cwd = process.cwd()): Promise<string> {
  const reportPath = resolveWsLiveSmokeReportPath(cwd);
  await mkdir(path.dirname(reportPath), { recursive: true });
  await writeFile(reportPath, renderWsLiveSmokeMarkdown(report), "utf8");
  return reportPath;
}

export async function main(argv = process.argv.slice(2), env = process.env): Promise<void> {
  try {
    validateWsLiveSmokeGuards(env);
    const options = parseWsLiveSmokeArgs(argv);
    const controller = new AbortController();
    const onSigint = () => controller.abort();
    process.once("SIGINT", onSigint);

    const report = await runWsLiveSmoke({
      venues: options.venues,
      symbols: options.symbols,
      maxRuntimeMs: options.maxRuntimeMs,
      maxMessages: options.maxMessages,
      signal: controller.signal
    });

    process.off("SIGINT", onSigint);

    if (options.writeReport) {
      await writeWsLiveSmokeMarkdownReport(report);
    }

    console.log(JSON.stringify(report, null, 2));
  } catch (error) {
    console.error(error instanceof Error ? error.message : String(error));
    process.exitCode = 1;
  }
}

function parseVenues(value: string): WsLiveSmokeVenue[] {
  const normalized = value.trim().toLowerCase();
  if (normalized === "all") return [...DEFAULT_WS_LIVE_SMOKE_VENUES];
  if (normalized === "binance" || normalized === "hyperliquid" || normalized === "okx" || normalized === "bybit" || normalized === "bitget" || normalized === "deribit") return [normalized];
  throw new Error(`Unsupported ws live smoke venue: ${value}`);
}

function parseSymbols(value: string) {
  const symbols = value
    .split(",")
    .map((symbol) => symbol.trim().toUpperCase())
    .filter(Boolean);
  if (symbols.length === 0) {
    throw new Error("--symbols must include at least one symbol");
  }
  return [...new Set(symbols)];
}

function parseMaxMessages(value: string) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    throw new Error("--max-messages must be a positive number");
  }
  return Math.floor(parsed);
}

function requireValue(name: string, value: string | undefined) {
  if (!value || value.startsWith("--")) {
    throw new Error(`${name} requires a value`);
  }
  rejectCredentialArg(value);
  return value;
}

function rejectCredentialArg(value: string) {
  if (credentialArgPattern.test(value)) {
    throw new Error("Private credentials, account arguments, tokens, and listen keys are not accepted by ws live smoke.");
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  void main();
}
