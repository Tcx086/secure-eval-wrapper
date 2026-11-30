import { existsSync } from "node:fs";
import { continuousDeadline } from "./continuous-deadline.js";
import path from "node:path";
import { canaryDeadline } from "./canary-deadline.js";
import { admitL2Paths } from "./path-admission.js";
import { repoRoot } from "./production-paths.js";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { mkdir, readdir } from "node:fs/promises";
import { loadConfig } from "./config.js";
import { loadL2Config } from "./l2-config.js";
import { L2CaptureRun, L2_CAPTURE_MAX_DURATION_MS } from "./l2-capture.js";
import { LandingCoordinator } from "./landing.js";
import { ProcessOwner } from "./process-owner.js";
import { PythonBridge } from "./python-bridge.js";
import { Supervisor } from "./supervisor.js";
import { atomicWriteJson, atomicReplaceJson, readJson } from "./fs-safe.js";
import { canonicalJson, sha256 } from "./identity.js";
import { V2CertificationWorker, type SegmentJob } from "./v2-certification.js";
import type { FactualRecord } from "./types.js";
import { runCoinbaseCapture } from "./coinbase-capture.js";
import { prepareClosedHour } from "./v2-preparation.js";
import { V2FrontierWorker } from "./v2-frontier-worker.js";

const HOUR = 3_600_000;
type Identity = SegmentJob["identity"];
type Ref = { path: string; role: string };
type L2Witness = { ordinal: string; available_ms: number; identity: string; content: string };
type Ledger = { identity: Identity; counts: { raw: number; normalized: number; persisted: number };
  artifacts: Map<string, Ref>; completed_snapshots: Set<string>; universes: Record<string, string[]>;
  future_witnesses: Map<string, L2Witness>; frontier: L2Witness | string | null };

const git = async (repo: string, ...args: string[]) => (await promisify(execFile)("git",
  ["-c", `safe.directory=${repo.replaceAll("\\", "/")}`, ...args], { cwd: repo, windowsHide: true })).stdout.trim();

function segmentJob(root: string, identity: Identity, identities: Identity[]): SegmentJob {
  const fields = ["run_id", "source", "capability", "venue", "product", "instrument", "schema_version", "source_contract_version"];
  return { schema_version: "v2-segment-job-v1", root, identity,
    previous_identity: identities.find(prior => prior.end_ms === identity.start_ms && fields.every(key => prior[key] === identity[key])) ?? null };
}

export async function recoverV2Capture(root: string) {
  const repo = repoRoot;
  const contract = await readJson<{ commit_sha: string; expected_segments: Identity[] }>(path.join(root, "v2-run-contract.json"));
  if (await git(repo, "rev-parse", "HEAD") !== contract.commit_sha || await git(repo, "status", "--porcelain"))
    throw new Error("V2 recovery requires the original committed source identity");
  const { config } = await v2Configs(root);
  const owner = new ProcessOwner("v2-recovery");
  const bridge = new PythonBridge(config, owner, { directory: path.join(root, "diagnostics"), run_id: path.basename(root) });
  const worker = new V2CertificationWorker(path.join(root, "certification-worker"), bridge);
  const failures: unknown[] = [];
  try {
    await worker.recover();
    for (const hour of [...new Set(contract.expected_segments.map(identity => Number(identity.start_ms)))].sort((a,b) => a-b)) {
      const covered = new Set<string>();
      try {
        const folder = path.join(root, "hours", String(hour));
        let scopes: string[] = [];
        try { scopes = (await readdir(path.join(folder, "scopes"), { withFileTypes: true })).filter(entry => entry.isDirectory() && /^[0-9a-f]{64}$/.test(entry.name)).map(entry => entry.name).sort(); }
        catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
        if (scopes.length > 32) throw new Error("closed scope capacity exceeded");
        const plans = scopes.length ? scopes.map(scope => path.join(folder, "scopes", scope, "plan.json")) : [path.join(folder, "plan.json")];
        for (const input of plans) {
          const plan = await readJson<{ hour_start: number; plan_scope?: string; products: { identity: Identity }[] }>(input);
          try {
            if (plan.hour_start !== hour || (plan.plan_scope ? path.basename(path.dirname(input)) !== plan.plan_scope : path.dirname(input) !== folder))
              throw new Error("recovery plan path disagreement");
            for (const entry of plan.products) {
              const id = sha256(canonicalJson(entry.identity));
              if (covered.has(id) || !contract.expected_segments.some(i => canonicalJson(i) === canonicalJson(entry.identity))) throw new Error("conflicting recovery scope");
              covered.add(id);
            }
            const result = await prepareClosedHour(bridge, root, input, hour, operation => operation(), { recovery: true });
            for (const failure of result.failures) {
              failures.push(failure.reason);
              await worker.recordUncertified(segmentJob(root, failure.identity, contract.expected_segments), failure.reason);
            }
            for (const job of result.jobs) await worker.resumePrepared(job);
          } catch (error) {
            failures.push(String(error));
            for (const entry of plan.products) await worker.recordUncertified(segmentJob(root, entry.identity, contract.expected_segments), String(error));
          }
        }
      } catch (error) {
        failures.push(String(error));
      }
      for (const identity of contract.expected_segments.filter(identity => identity.start_ms === hour && !covered.has(sha256(canonicalJson(identity))))) {
        failures.push("MISSING_DURABLE_INPUT_PLAN");
        await worker.recordUncertified(segmentJob(root, identity, contract.expected_segments), "MISSING_DURABLE_INPUT_PLAN");
      }
    }
    try { await worker.finish(); } catch (error) { failures.push(String(error)); }
    return { result: failures.length ? "FAIL" : "DERIVED_RECOVERY_COMPLETE", failures, certification: worker.status };
  } finally { owner.stopAllOwned(); }
}

/** Uses the established collectors, durable spools, marker authority and compactor. */
async function v2Configs(root: string) {
  const repo = repoRoot;
  const managed = process.env.MICROSTRUCTURE_MANAGED_LINUX === "1";
  if (managed && (process.env.MICROSTRUCTURE_ROLE !== "COLLECTOR"
    || !path.isAbsolute(process.env.MICROSTRUCTURE_NODE ?? "") || !path.isAbsolute(process.env.MICROSTRUCTURE_PYTHON ?? "")))
    throw new Error("managed Collector requires explicit role and absolute Node/Python executables");
  const python = process.env.MICROSTRUCTURE_PYTHON ?? (await promisify(execFile)(
    process.platform === "win32" ? "python" : "python3", ["-c", "import sys; print(sys.executable)"],
    { timeout: 10000, windowsHide: true }
  )).stdout.trim();
  const config = await loadConfig(path.join(repo, "runtime/config/research-first-capture-v2.json"), {
    state_root: path.join(root, "trade-state"), database_root: root,
    backtest_root: path.join(repo, "backtest"), workstation_root: path.join(repo, "workstation"),
    node_path: process.env.MICROSTRUCTURE_NODE ?? process.execPath, python_path: python
  });
  const l2Config = await loadL2Config(path.join(repo, "runtime/config/l2-research-capture-v1.json"));
  Object.assign(config.paths, { state_root: path.join(root, "trade-state"), database_root: root,
    backtest_root: path.join(repo, "backtest"), workstation_root: path.join(repo, "workstation") });
  // V2 topology is bound below by the canonical manifest. Legacy profiles stay intact.
  config.required_lanes = config.required_lanes.filter(lane => !lane.startsWith("bybit|"));
  Object.assign(l2Config.paths, { state_root: path.join(root, "l2-state"), dataset_root: path.join(root, "l2-data"),
    backtest_root: config.paths.backtest_root, workstation_root: config.paths.workstation_root });
  Object.assign(l2Config.paths, { node_path: config.paths.node_path, python_path: config.paths.python_path });
  return { repo, config, l2Config };
}

export async function preflightV2Paths(root: string, runId: string) {
  const { config, l2Config } = await v2Configs(root);
  return admitL2Paths({ ...l2Config, venues: ["binance", "okx"] }, runId, { root, runId, trades: config, rawRoot: path.join(root, "raw-data") });
}

export async function runV2Capture(root: string, runId: string, durationMs: number, barrierSchema = "v2-producer-barrier-v1") {
  if (!["v2-producer-barrier-v1", "v2-producer-barrier-v2"].includes(barrierSchema)) throw new Error("invalid producer barrier schema");
  if (!path.isAbsolute(root) || !Number.isSafeInteger(durationMs) || durationMs < 1 || durationMs > L2_CAPTURE_MAX_DURATION_MS)
    throw new Error("V2 capture requires an absolute fresh root and a bound of at most 24 hours");
  const { repo, config, l2Config } = await v2Configs(root);
  admitL2Paths({ ...l2Config, venues: ["binance", "okx"] }, runId, { root, runId, trades: config, rawRoot: path.join(root, "raw-data") });
  const commit = await git(repo, "rev-parse", "HEAD");
  if (await git(repo, "status", "--porcelain")) throw new Error("V2 production source must be committed and clean");
  await mkdir(root); // Admission precedes all factual authority and spool ownership.
  const owner = new ProcessOwner(`v2:${runId}`);
  const bridge = new PythonBridge(config, owner, { directory: path.join(root, "diagnostics"), run_id: runId });
  const renewable = continuousDeadline();
  if (renewable && barrierSchema !== "v2-producer-barrier-v2") throw new Error("CONTINUOUS_REQUIRES_HOURLY_V2");
  const deadline = canaryDeadline(durationMs);
  const start = Date.now(), end = deadline ?? start + durationMs;
  const captureEnd = () => renewable?.() ?? end;
  await atomicWriteJson(path.join(root, "init.json"), { run_id: runId, commit, start_ms: start, end_ms: end, producer_barrier_schema: barrierSchema });
  const contracts = new Map<number, Record<string, any>>();
  const createDaily = async (day: number) => {
    const input=path.join(root,"run-contract-inputs",`${day}.json`);
    await atomicWriteJson(input,{day_ms:day});
    const value=await bridge.runModule("backtest.discovery.data.v2_pipeline",["continuous-contract","--root",root,"--input",input],`daily-contract:${day}`);
    contracts.set(day,value); return value;
  };
  if (renewable) await atomicWriteJson(path.join(root,"continuous-session.json"),{
    schema_version:"v2-continuous-session-v1",run_id:runId,commit,start_ms:start,
    owner_dispatch:process.env.MICROSTRUCTURE_OWNER_DISPATCH ?? null,
    campaign_sha256:process.env.MICROSTRUCTURE_CAMPAIGN_SHA,
    controller_invocation:process.env.MICROSTRUCTURE_CAMPAIGN_INVOCATION
  });
  const contract = renewable ? await createDaily(Math.floor(start/86_400_000)*86_400_000)
    : await bridge.runModule("backtest.discovery.data.v2_pipeline", ["init", "--root", root, "--input", path.join(root, "init.json")], "v2-init");
  const identities = [...(contract.expected_segments as Identity[])];
  const contractFor=(hour:number)=>renewable ? contracts.get(Math.floor(hour/86_400_000)*86_400_000)! : contract;
  const ledgers = new Map<string, Ledger>(identities.map(identity => [sha256(canonicalJson(identity)), {
    identity, counts: { raw: 0, normalized: 0, persisted: 0 }, artifacts: new Map(), completed_snapshots: new Set(), universes: {},
    future_witnesses: new Map(), frontier: null
  }]));
  const producerReceipts = new Map<string, Record<string, unknown>>();
  const hourlyReceipts = new Map<string, Record<string, unknown>>();
  const receiptFor = (producer: string, hour: number) => barrierSchema === "v2-producer-barrier-v2"
    ? hourlyReceipts.get(`${producer}:${hour}`) : producerReceipts.get(producer);
  const unavailable = new Map<string, string>();
  const producer = (identity: Identity) => ["MBP_L2", "TRADE_TAPE"].includes(String(identity.capability)) ? `${identity.venue}:${identity.capability}` : String(identity.venue);
  const failures: string[] = [];
  const recentL2 = new Map<string, L2Witness[]>();
  const maximumL2 = new Map<string, number>();
  const closed = new Set<number>();
  const scheduled = new Set<string>();
  const schedulingStates = new Map<string, Record<string, unknown>>();
  let statusWork = Promise.resolve(), lastStatus = "";
  let work = Promise.resolve();
  let terminal = false;
  const frontierWorker = new V2FrontierWorker(bridge, root);
  let otherProducersRemaining = 2;
  let releaseOtherProducers!: () => void;
  const otherProducersDone = new Promise<void>(resolve => { releaseOtherProducers = resolve; });
  const producerStopped = () => { if (--otherProducersRemaining === 0) releaseOtherProducers(); };
  const worker = new V2CertificationWorker(path.join(root, "certification-worker"), bridge,32,600_000,Boolean(renewable),start);
  const l2Dataset = `l2-data/${runId}/parquet`;
  const recordLedger = (venue: string, product: string, instrument: string, at: number) => {
    if (at < start || at >= captureEnd()) return undefined;
    const result = [...ledgers.values()].find(item => item.identity.venue === venue && item.identity.product === product
      && item.identity.instrument === instrument && item.identity.start_ms === Math.floor(at/HOUR)*HOUR);
    if (!result) throw new Error("record absent from required manifest");
    if (scheduled.has(sha256(canonicalJson(result.identity)))) failures.push(`LATE_FACT_AFTER_BARRIER:${venue}:${product}:${at}`);
    return result;
  };
  const factualLedger = (record: FactualRecord) => recordLedger(record.venue,
    record.schema_version === "workstation-source-fact-v2" ? record.source_family : "perpetual_trades",
    record.schema_version === "workstation-source-fact-v2" ? record.symbol : record.instrument_id, Date.parse(record.available_time));
  const persistLedger = async (hour: number, selected: Identity[], scope?: string) => {
    const products = selected.map(identity => ledgers.get(sha256(canonicalJson(identity)))!).map(item => {
      const receipt = receiptFor(producer(item.identity), hour);
      const evidence = receipt?.product_barriers
        ? (receipt.product_barriers as Record<string, Record<string, unknown>>)[String(item.identity.product)] : receipt;
      const covered = receipt && Number(receipt.through_ms) >= Math.min(hour+HOUR, Number(contractFor(hour).end_ms ?? end));
      const result = covered && evidence?.result === "PASS" && receipt.durable_barrier === "PASS" ? "PASS" : "FAIL";
      return { identity: item.identity, counts: { ...item.counts }, artifacts: [...item.artifacts.values()],
        future_witnesses: [...item.future_witnesses.values()], frontier: item.frontier,
        completed_snapshots: [...item.completed_snapshots], universes: item.universes,
        producer_receipt: covered ? receipt.path : null, result,
        reason: result === "FAIL" ? `${producer(item.identity)}:${unavailable.get(producer(item.identity)) ?? (covered ? "PRODUCER_FAILED" : "MISSING_PRODUCT_BARRIER")}` : null };
    });
    const input = path.join(root, "hours", String(hour), ...(scope ? ["scopes", scope] : []), "plan.json");
    await atomicWriteJson(input, { frontier_schema: "v2-closed-input-plan-v1", contract_hash: contractFor(hour).contract_hash, hour_start: hour, products, l2_dataset: l2Dataset, ...(scope ? { plan_scope: scope } : {}) });
    return input;
  };
  const schedule = () => {
    for (const hour of [...new Set(identities.map(i => Number(i.start_ms)))].sort((a,b) => a-b)) {
      if (closed.has(hour)) continue;
      const all = identities.filter(i => i.start_ms === hour);
      const remaining = all.filter(i => !scheduled.has(sha256(canonicalJson(i))));
      const products = remaining.filter(identity => {
        const id = sha256(canonicalJson(identity)), receipt = receiptFor(producer(identity), hour);
        const through = Number(receipt?.through_ms ?? 0), boundary = Math.min(hour+HOUR, Number(contractFor(hour).end_ms ?? end));
        const ready = terminal || Date.now() >= boundary && (through >= boundary
          || barrierSchema === "v2-producer-barrier-v1" && unavailable.has(producer(identity)));
        if (!ready) {
          const state = Date.now() < boundary ? "WAITING_FOR_INPUT" : "WAITING_FOR_SAFE_SEAL";
          const reason = Date.now() < boundary ? "INTERVAL_OPEN" : receipt ? "DURABLE_BARRIER_BEHIND_BOUNDARY" : "MISSING_PRODUCER_MARKER";
          const prior = schedulingStates.get(id);
          schedulingStates.set(id, { identity, state, reason, producer: producer(identity), through_ms: through, required_through_ms: boundary,
            waiting_since_ms: prior?.state === state && prior?.reason === reason ? prior.waiting_since_ms : Date.now() });
        }
        return ready;
      });
      if (!products.length) continue;
      const scope = products.length === all.length ? undefined : sha256(canonicalJson(products.map(i => sha256(canonicalJson(i))).sort()));
      for (const identity of products) {
        const id = sha256(canonicalJson(identity)); scheduled.add(id);
        schedulingStates.set(id, { identity, state: "READY", reason: "DURABLE_INPUT_BOUNDARY", producer: producer(identity) });
      }
      if (all.every(i => scheduled.has(sha256(canonicalJson(i))))) closed.add(hour);
      // Snapshot receipt/count state before N+1 can advance it. No facts retained.
      const coverageComplete = Date.now();
      const prepared = persistLedger(hour, products, scope);
      void prepared.catch(() => {}); // The serial work below owns this failure, even behind an earlier turn.
      work = work.then(async () => {
        const input = await prepared;
        const preparationStarted = Date.now();
        frontierWorker.pause();
        const result = await prepareClosedHour(bridge, root, input, hour, operation => l2.atMaintenanceBoundary(operation))
          .finally(() => frontierWorker.resume());
        if (result.frontier_hash) frontierWorker.verified(result.frontier_hash);
        // Derived operational timing; never a substitute for coverage or seals.
        await atomicWriteJson(path.join(path.dirname(input), "preparation.json"), {
          coverage_complete_ms: coverageComplete, preparation_started_ms: preparationStarted,
          preparation_complete_ms: Date.now(), maintenance: result.maintenance
        });
        for (const failure of result.failures) {
          if (failure.result === "PARTIAL_START") {
            await worker.recordPartialStart(segmentJob(root, failure.identity, identities));
            continue;
          }
          failures.push(failure.reason);
          await worker.recordUncertified(segmentJob(root, failure.identity, identities), failure.reason);
        }
        for (const job of result.jobs as SegmentJob[]) {
          try { await worker.submit(job); } catch (error) { failures.push(String(error)); }
        }
      }).catch(async error => {
        failures.push(String(error));
        await atomicReplaceJson(path.join(root, "hours", String(hour), ...(scope ? ["scopes", scope] : []), "pipeline-failure.json"), { result: "FAIL", reason: String(error) });
        for (const identity of products) await worker.recordUncertified(segmentJob(root, identity, identities), String(error));
      });
    }
    const activeContract=contractFor(Math.floor(Date.now()/HOUR)*HOUR) ?? contract;
    const snapshot = canonicalJson([...schedulingStates.values()].filter(v=>!renewable || Number((v.identity as Identity).start_ms)>=Number(activeContract.start_ms)));
    if (snapshot !== lastStatus) {
      lastStatus = snapshot;
      statusWork = statusWork.then(async () => { await atomicReplaceJson(path.join(root, "scheduling.json"), {
        schema_version: "v2-input-scheduling-v1", as_of_ms: Date.now(), products: JSON.parse(snapshot),
        run_id: runId, contract_hash: activeContract.contract_hash,
        execution_status: "certification-worker/status.json", capacity_basis: "BOUNDED_RUN_MANIFEST" }); }).catch(error => { failures.push(String(error)); });
    }
  };
  const onBarrier = async (value: Record<string, unknown>) => {
    if (value.schema_version !== barrierSchema || !Number.isSafeInteger(value.through_ms)
      || Number(value.through_ms) > Number(value.published_ms)) throw new Error("invalid production barrier");
    const name = `producer-receipts/${sha256(canonicalJson(value))}.json`;
    const durable = { ...value, run_id: runId };
    try { await atomicWriteJson(path.join(root, name), durable); }
    catch (error) {
      if (!(error instanceof Error) || !error.message.startsWith("immutable target")
        || canonicalJson(await readJson(path.join(root, name))) !== canonicalJson(durable)) throw error;
      return; // An exact repeated durable marker cannot enqueue a second plan.
    }
    const receipt: Record<string, unknown> = { ...value, path: name };
    producerReceipts.set(String(value.producer), receipt);
    if (barrierSchema === "v2-producer-barrier-v2") {
      const hour = Number(value.hour_start_ms);
      if (!Number.isSafeInteger(hour) || hour % HOUR || Number(value.through_ms) > hour + HOUR || Number(value.through_ms) <= hour)
        throw new Error("invalid hourly production barrier");
      const key = `${value.producer}:${hour}`, prior = hourlyReceipts.get(key);
      // A worker restart cannot replace a failed prefix of the same hour.
      // First complete marker is immutable authority, including a failed prefix.
      if (prior && Number(prior.through_ms) >= Number(receipt.through_ms)) {
        if (canonicalJson(prior) !== canonicalJson(receipt)) failures.push(`CONFLICTING_PRODUCER_MARKER:${key}`);
      } else hourlyReceipts.set(key, prior?.result === "FAIL" ? { ...receipt, result: "FAIL", product_barriers: prior.product_barriers } : receipt);
    }
    schedule();
  };
  const l2 = new L2CaptureRun(l2Config, runId, ["binance", "okx"], l2Config.symbols, {
    on_barrier: onBarrier, barrier_schema: barrierSchema,
    ...(renewable ? {on_fatal:()=>stop()} : {}),
    before_finalize: async () => {
      await otherProducersDone;
      terminal = true; schedule(); await work;
    },
    on_landed: async (records, output) => {
      const counts: Record<string, number> = {};
      for (const record of records) {
        const frame = record.schema_version === "exact-l2-frame-v1";
        const witness: L2Witness = { ordinal: record.stream_ordinal, available_ms: frame ? record.available_time : record.observed_time,
          identity: frame ? record.source_frame_id : record.control_event_id, content: frame ? record.fact_content_hash : record.control_event_id };
        const lane = `${record.venue}:${record.symbol}`;
        const recent = recentL2.get(lane) ?? [];
        recent.push(witness); if (recent.length > 10_000) recent.shift(); recentL2.set(lane, recent);
        const ledger = recordLedger(record.venue, "perpetual_l2", record.venue_symbol,
          witness.available_ms);
        const maximum = maximumL2.get(lane) ?? 0;
        maximumL2.set(lane, Math.max(maximum, witness.available_ms));
        if (!ledger) continue;
        ledger.frontier = witness;
        if (maximum >= Number(ledger.identity.end_ms)) for (const future of recent)
          if (future.available_ms >= Number(ledger.identity.end_ms)) ledger.future_witnesses.set(future.ordinal, future);
        for (const key of ["raw", "normalized", "persisted"] as const) ledger.counts[key]++;
        const key = sha256(canonicalJson(ledger.identity)); counts[key] = (counts[key] ?? 0)+1;
      }
      const receipt = `l2-receipts/${sha256(String(output.batch_id))}.json`;
      await atomicWriteJson(path.join(root, receipt), { schema_version: "v2-l2-landing-receipt-v1", run_id: runId, dataset: l2Dataset,
        marker_relative: path.relative(path.join(root, l2Dataset), String(output.commit_marker)).replaceAll("\\", "/"), counts, landing: output });
      for (const key of Object.keys(counts)) ledgers.get(key)!.artifacts.set(receipt, { path: receipt, role: "marker" });
      frontierWorker.enqueue({ path: receipt, role: "coverage" });
    }
  });
  const supervisor = new Supervisor(config, new LandingCoordinator(config, bridge, path.join(root, "raw-data")), owner, `trades:${runId}`);
  let interrupted=false;
  const stop = () => {
    if (interrupted) return;
    interrupted=true;
    failures.push("CAPTURE_INTERRUPTED");
    supervisor.gracefulStop();
    void l2.requestStop().catch(error => failures.push(String(error)));
  };
  const plannedStop = () => {
    if (deadline === undefined || Date.now() < deadline) { stop(); return; }
    supervisor.deadlineStop(); l2.deadlineStop();
  };
  if (deadline !== undefined) process.on("SIGUSR2", plannedStop);
  process.once("SIGINT", stop); process.once("SIGTERM", stop);
  let l2Result: Awaited<ReturnType<L2CaptureRun["run"]>> | undefined;
  let contractWork=Promise.resolve();
  let lastBoundary=Number(contract.end_ms);
  const boundaryChecks=new Map<number,number>();
  const extendContracts=async()=>{
    if (!renewable || captureEnd()<=lastBoundary || contracts.has(lastBoundary)) return;
    // One-day lookahead makes the handoff independent of midnight filesystem work.
    const value=await createDaily(lastBoundary);
    for (const identity of value.expected_segments as Identity[]) {
      identities.push(identity);
      ledgers.set(sha256(canonicalJson(identity)),{identity,counts:{raw:0,normalized:0,persisted:0},
        artifacts:new Map(),completed_snapshots:new Set(),universes:{},future_witnesses:new Map(),frontier:null});
    }
  };
  if (renewable) await extendContracts();
  const rotate=()=>{
    if (!renewable || terminal || Date.now()>=captureEnd()) { schedule(); return; }
    contractWork=contractWork.then(async()=>{
      if (existsSync(path.join(root,"certification/content-integrity-failure.json"))) throw new Error("CANONICAL_CONTENT_MUTATED");
      const day=Math.floor(Date.now()/86_400_000)*86_400_000;
      if (day>=lastBoundary) {
        const prior=contracts.get(lastBoundary-86_400_000) ?? contract;
        if (!contracts.has(day)) throw new Error("UNADMITTED_DAILY_RUN_BOUNDARY");
        await atomicWriteJson(path.join(root,"run-boundaries",`${day}.json`),{
          schema_version:"v2-continuous-run-boundary-v1",session_id:runId,at_ms:day,
          previous_contract_hash:prior.contract_hash,next_contract_hash:contracts.get(day)!.contract_hash,
          reception:"SAME_OWNED_PRODUCERS",certification:"NATIVE_HOURLY_AUTHORITY_ONLY"});
        boundaryChecks.set(day,0);
        lastBoundary=day+86_400_000;
      }
      await extendContracts(); schedule();
      const cutoff=day-86_400_000;
      for (const [key,item] of ledgers) if (Number(item.identity.end_ms)<=cutoff && scheduled.has(key)) ledgers.delete(key);
      for (let i=identities.length-1;i>=0;i--) if (Number(identities[i]!.end_ms)<=cutoff && scheduled.has(sha256(canonicalJson(identities[i])))) identities.splice(i,1);
      for (const [key,value] of schedulingStates) if (Number((value.identity as Identity).end_ms)<cutoff) schedulingStates.delete(key);
      for (const [key,value] of hourlyReceipts) if (Number(value.through_ms)<cutoff) hourlyReceipts.delete(key);
      for (const dayKey of contracts.keys()) if (dayKey<cutoff) contracts.delete(dayKey);
      for (const key of [...scheduled]) if (!ledgers.has(key)) scheduled.delete(key);
      for (const hour of [...closed]) if (hour<cutoff) closed.delete(hour);
      worker.archiveCompletedBefore(cutoff);
      // Audit on the serial preparation lane; reception never waits for this.
      for (const [boundary,lastCheck] of boundaryChecks) if (Date.now()>=boundary+HOUR && Date.now()-lastCheck>=300000) {
        boundaryChecks.set(boundary,Date.now());
        work=work.then(async()=>{
          const input=path.join(root,"run-contract-inputs",`${boundary}.json`);
          const proof=await bridge.runModule("backtest.discovery.data.v2_pipeline",["continuous-boundary","--root",root,"--input",input],`boundary-proof:${boundary}`);
          if (proof.result==="PENDING" && Date.now()-boundary>=86_400_000) proof.result="UNPROVEN_AFTER_24H";
          await atomicReplaceJson(path.join(root,"run-boundary-proofs",`${boundary}.json`),proof);
          if (proof.result!=="PENDING") boundaryChecks.delete(boundary);
        }).catch(error=>{failures.push(String(error));});
      }


    }).catch(error=>{failures.push(String(error));stop();});
  };
  const scheduleTimer = setInterval(rotate, 1000);
  schedule();
  try {
    const results = await Promise.allSettled([
      (identities.some(identity => identity.venue === "coinbase") ? runCoinbaseCapture(root, start, end, bridge, async landed => {
        const ledger = recordLedger("coinbase", "full", landed.instrument, landed.at);
        if (!ledger) return;
        for (const key of ["raw", "normalized", "persisted"] as const) ledger.counts[key] += landed.count;
        ledger.frontier = landed.frontier;
        for (const ref of landed.artifacts) { ledger.artifacts.set(ref.path, ref); frontierWorker.enqueue(ref); }
      }, onBarrier, reason => { unavailable.set("coinbase", reason); failures.push(`coinbase:${reason}`); schedule(); }) : Promise.resolve()).finally(producerStopped),
      l2.run(durationMs, Number.MAX_SAFE_INTEGER, deadline).then(result => { l2Result = result; if (result.capture_result !== "PASS" || result.maintenance_result !== "PASS") failures.push("L2_CAPTURE_OR_MAINTENANCE_FAILED"); }),
      supervisor.runBounded(runId, durationMs, L2_CAPTURE_MAX_DURATION_MS, {
        ...(deadline === undefined ? {} : { capture_deadline_ms: deadline }),
        acknowledge_after_landing: true, retain_records: false, retain_batch_history: false, on_barrier: onBarrier, barrier_schema: barrierSchema,
        ...(renewable ? {on_fatal:async()=>{stop();}} : {}),
        on_event: record => { const ledger = factualLedger(record); if (ledger) { ledger.counts.raw++; ledger.counts.normalized++; } },
        on_batch_landed: async ({ records, landing }) => {
          const receipt = `raw-receipts/${sha256(landing.spool_batch_id)}.json`;
          await atomicWriteJson(path.join(root, receipt), { schema_version: "v2-raw-landing-receipt-v1", dataset_root: "raw-data", landing });
          frontierWorker.enqueue({ path: receipt, role: "marker" });
          for (const file of landing.files) frontierWorker.enqueue({ path: `raw-data/${file.relative_path}`, role: "data" });
          for (const record of records) {
            const ledger = factualLedger(record); if (!ledger) continue;
            ledger.counts.persisted++;
            ledger.frontier = record.source_event_key;
            ledger.artifacts.set(receipt, { path: receipt, role: "marker" });
            for (const file of landing.files) if (file.venue.toLowerCase() === record.venue && file.symbol === record.symbol
              && file.observation_kind.toLowerCase() === (record.schema_version === "workstation-source-fact-v2" ? record.source_family : "trade")) {
              const name = `raw-data/${file.relative_path}`; ledger.artifacts.set(name, { path: name, role: "data" });
            }
            if (record.schema_version === "workstation-source-fact-v2" && record.snapshot_id && record.source_family === "option_instrument") {
              const state = recordLedger(record.venue, "option_state", record.symbol, Date.parse(record.available_time));
              if (state) (state.universes[record.snapshot_id] ??= []).push(record.instrument_id);
            }
          }
        },
        on_worker_status: status => { for (const ledger of ledgers.values()) if (ledger.identity.venue === status.source) ledger.completed_snapshots.add(status.snapshot_id); },
        on_worker_terminal_failure: async result => {
          const source = result.market_type === "option" || result.market_type === "state" ? result.venue : `${result.venue}:TRADE_TAPE`;
          failures.push(`${source}:WORKER_FAILED`);
          await atomicWriteJson(path.join(root, "producer-failures", `${result.venue}-${result.market_type}.json`), {
            run_id: runId, producer: source, result: "FAIL", coverage: result.coverage ?? null,
            terminal: result.terminal_failure ?? null, observed_events: result.events,
            landed_watermarks: supervisor.watermarks.all(), reported_at: new Date().toISOString()
          });
          unavailable.set(source, "WORKER_FAILED");
          schedule();
        }
      }).then(result => { if (result.state !== "HEALTHY") failures.push(`RAW_CAPTURE:${result.state}`); }).finally(producerStopped)
    ]);
    for (const result of results) if (result.status === "rejected") failures.push(String(result.reason));
    await contractWork;
    terminal = true; schedule(); await work; await statusWork;
    try { await worker.finish(); } catch (error) { failures.push(String(error)); }
    if (renewable) {
      const result={schema_version:"v2-continuous-session-terminal-v1",run_id:runId,
        result:"STOPPED_WITH_EVIDENCE",failures,pending_spool:supervisor.pending.size,
        maintenance_quiescent:l2Result?.maintenance_result === "PASS",certification:worker.status,
        owner_dispatch:process.env.MICROSTRUCTURE_OWNER_DISPATCH ?? null,
        daily_contract_hashes:[...contracts.values()].map(c=>c.contract_hash)};
      await atomicWriteJson(path.join(root,"continuous-session-terminal.json"),result);
      return result;
    }
    const after = await git(repo, "rev-parse", "HEAD");
    if (after !== commit || await git(repo, "status", "--porcelain")) failures.push("SOURCE_IDENTITY_CHANGED");
    // External owner proof is validated by Python before any native PASS.
    const products = Object.fromEntries([...new Set(identities.map(i => `${i.venue}:${i.product}:${i.instrument}`))].map(id => {
      const selected = [...ledgers.values()].filter(l => `${l.identity.venue}:${l.identity.product}:${l.identity.instrument}` === id);
      return [id, { result: failures.length ? "FAIL" : "PASS", counts: Object.fromEntries(["raw", "normalized", "persisted"].map(k => [k, selected.reduce((n,l) => n+l.counts[k as keyof Ledger["counts"]],0)])) }];
    }));
    await atomicWriteJson(path.join(root, "v2-acquisition-terminal.json"), { schema_version: "v2-acquisition-terminal-v1", run_id: runId,
      contract_hash: contract.contract_hash, result: failures.length ? "FAIL" : "PASS", source_before: commit, source_after: after,
      products, pending_spool: supervisor.pending.size, maintenance_quiescent: l2Result?.maintenance_result === "PASS",
      final_authority: failures.length ? "FAIL" : "PASS", failures, certification: worker.status,
      owner_dispatch: process.env.MICROSTRUCTURE_OWNER_DISPATCH ?? null });
    const terminalBridge = process.env.MICROSTRUCTURE_RECONCILER_PYTHON
      ? new PythonBridge({ paths: { ...config.paths, python_path: process.env.MICROSTRUCTURE_RECONCILER_PYTHON } }, owner, { directory: path.join(root, "diagnostics"), run_id: runId }) : bridge;
    return await terminalBridge.runModule("backtest.discovery.data.v2_pipeline", ["terminal", "--root", root], "v2-terminal");
  } finally {
    clearInterval(scheduleTimer);
    await frontierWorker.stop();
    process.off("SIGUSR2", plannedStop);
    process.off("SIGINT", stop); process.off("SIGTERM", stop); owner.stopAllOwned();
  }
}
