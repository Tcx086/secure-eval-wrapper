import { readContinuousContract, readContinuousTerminal } from "./continuous-contract.mjs";
// Read-only projection of native V2 receipts into the existing Collector view.
// Never reads factual rows or writes compatibility files into an active run.
import { opendirSync, realpathSync } from 'node:fs';
import { join, relative } from 'node:path';
import { whitelistedPath } from './readers.mjs';
const iso = value => Number.isFinite(value) ? new Date(value).toISOString() : null;
const wrap = (source, data) => ({ ...source, data });
// Acquisition completion is not final certification; report native verdicts without revalidation.
export function readV2Readiness(reader, root, contract, terminal) {
  const certificate = reader.read(root, 'v2-run-certificate.json').data;
  const failure = reader.read(root, 'terminal-failure.json').data;
  if (failure?.run_id === contract.run_id && failure.result === 'FAIL') return { result: 'FAIL', blockers: [failure.reason ?? 'Native terminal failure'] };
  const stopped=readContinuousTerminal(reader,root,contract).data;
  if (stopped) {
    const blockers=[...(Array.isArray(stopped.failures) ? stopped.failures : []), ...(stopped.certification?.failure ? [stopped.certification.failure] : [])];
    return {result:blockers.length ? 'FAIL' : 'UNKNOWN',blockers};
  }
  const matches = certificate?.run_id === contract.run_id && typeof contract.contract_hash === 'string'
    && certificate.contract_hash === contract.contract_hash;
  if (matches && certificate.schema_version === 'v2-native-terminal-v1' && certificate.result === 'FAIL') return { result: 'FAIL', blockers: [certificate.reason ?? 'Native reconciliation failed'] };
  if (terminal.data?.schema_version === 'v2-acquisition-terminal-v1' && terminal.data.run_id === contract.run_id
    && terminal.data.contract_hash === contract.contract_hash && terminal.data.result === 'FAIL') return { result: 'FAIL', blockers: terminal.data.failures ?? [] };
  if (terminal.available && terminal.data?.schema_version === 'v2-acquisition-terminal-v1' && terminal.data.run_id === contract.run_id
    && terminal.data.contract_hash === contract.contract_hash && matches && certificate.schema_version === 'hourly-run-certificate-v1' && certificate.result === 'PASS'
    && certificate.readiness_result === 'PASS' && certificate.acquisition_terminal_hash === terminal.sha256) return { result: 'PASS', blockers: [] };
  return { result: 'UNKNOWN', blockers: [] };
}
export function createV2Inputs(reader) {
  let cachedRoot, cachedAt = -Infinity, landed;
  function receipts(root, now) {
    if (cachedRoot === root && now - cachedAt < 30000) return landed;
    cachedRoot = root; cachedAt = now;
    let directory;
    try {
      const actual = realpathSync(join(root, 'raw-receipts'));
      whitelistedPath(realpathSync(root), relative(realpathSync(root), actual));
      directory = opendirSync(actual);
      const names = [];
      for (let entry = directory.readSync(); entry; entry = directory.readSync()) {
        // shortcut: 8192 receipts / 64 MiB per 30s; use an incremental index before either budget is exhausted.
        if (names.length >= 8192) throw Error('RECEIPT_LIMIT_EXCEEDED');
        names.push(entry.name);
      }
      const products = {}, seen = new Set(); let bytes = 0, observedAt = null;
      for (const name of names) {
        if (!/^[a-f0-9]{64}\.json$/.test(name)) throw Error('INVALID_RECEIPT_NAME');
        const receipt = reader.read(root, `raw-receipts/${name}`);
        bytes += receipt.size ?? 0;
        if (!receipt.available || bytes > 64 * 1024 * 1024 || receipt.data.schema_version !== 'v2-raw-landing-receipt-v1' || !Array.isArray(receipt.data.landing?.files)) throw Error('INVALID_OR_OVERSIZED_RECEIPTS');
        for (const f of receipt.data.landing.files) {
          if (!Number.isSafeInteger(f.row_count) || f.row_count < 0 || typeof f.relative_path !== 'string') throw Error('INVALID_LANDING_COUNT');
          if (seen.has(f.relative_path)) continue;
          seen.add(f.relative_path);
          const key = `${f.venue}:${f.observation_kind}:${f.symbol}`;
          const row = products[key] ??= { venue: f.venue, product: f.observation_kind, symbol: f.symbol, persisted: 0, last_available_time: null };
          row.persisted += f.row_count;
          if (Date.parse(f.max_available_time) > (Date.parse(row.last_available_time) || 0)) row.last_available_time = f.max_available_time;
        }
        if (Date.parse(receipt.mtime) > (Date.parse(observedAt) || 0)) observedAt = receipt.mtime;
      }
      return landed = { state: names.length ? 'AVAILABLE' : 'NOT_REPORTED', products: Object.values(products), observed_at: observedAt,
        basis: 'Cumulative native landing receipt counts; excludes in-memory/unlanded events. Cached 30s. Not a certification verdict.' };
    } catch (error) { return landed = { state: error.code === 'ENOENT' ? 'NOT_REPORTED' : 'UNAVAILABLE', products: [], observed_at: null, error: error.code ?? error.message }; }
    finally { directory?.closeSync(); }
  }
  return (root, now) => {
    if (!root) return null;
    const contract = readContinuousContract(reader,root,now);
    const c = contract.data;
    if (c?.schema_version !== 'microstructure-v2-run-contract-v1' || !/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/.test(c.run_id)) return null;
    const status = reader.read(root, `l2-state/${c.run_id}/status.json`);
    const sessionTerminal=readContinuousTerminal(reader,root,c);
    const terminal = sessionTerminal.available ? sessionTerminal : reader.read(root, 'v2-acquisition-terminal.json');
    const readiness = readV2Readiness(reader, root, c, terminal);
    const raw = receipts(root, now);
    const lanes = [...new Map((c.expected_segments ?? []).filter(x => x.capability === 'MBP_L2').map(x => {
      const symbol = x.instrument.replace('-USDT-SWAP', 'USDT'); return [`${x.venue}:${symbol}`, { venue: x.venue, symbol }];
    })).values()];
    const trades = Object.fromEntries(lanes.map(({ venue, symbol }) => {
      const p = raw.products.find(p => p.venue === venue && p.product === 'TRADE' && p.symbol === symbol);
      return [`${venue}|perp|${symbol}|TRADE`, { captured: null, persisted: p?.persisted ?? null, last_received: null }];
    }));
    const producers = ['binance-perp', 'okx-perp', 'deribit-option', 'hyperliquid-state', 'binance-l2', 'okx-l2'].map(name => {
      const l2 = name.endsWith('-l2');
      const a = reader.read(root, l2 ? `l2-state/${c.run_id}/transport-diagnostics.jsonl` : `trade-state/producer-diagnostics/${name}.jsonl`, { tail: true, limit: 65536, history: 64 });
      const events = (a.data ?? []).filter(e => (!e.run_id || e.run_id === c.run_id) && (!l2 || e.venue === name.split('-')[0]));
      const event = events.at(-1);
      const at = e => e?.utc ?? e?.timestamp_utc ?? e?.timestamp ?? null;
      const last = predicate => events.findLast(predicate);
      const error = last(e => /ERROR|FAILED|FATAL/.test(e.event_type ?? e.type ?? '') || e.result === 'FAILED' || e.exit_code > 0);
      const pollError = last(e => e.event_type === 'SOURCE_ERROR' && e.cycle_id);
      return { producer: name, observation: event?.event_type ?? 'UNKNOWN', observed_at: event?.utc ?? event?.timestamp_utc ?? null,
        last_poll_success: at(last(e => e.event_type === 'POLL_COMPLETE' && e.result === 'COMPLETED')),
        last_poll_error: pollError ? { at: at(pollError), scope: 'POLL', message: String(pollError.message ?? pollError.classification ?? '').slice(0, 500) } : null,
        last_disconnect: at(last(e => ['WS_CLOSE', 'WS_ERROR', 'WS_RECONNECT_SCHEDULED'].includes(e.event_type))),
        last_recovery: at(last(e => e.event_type === 'SOURCE_RECOVERY' && e.result === 'RECOVERED')),
        last_error: error ? { at: at(error), event: error.event_type ?? error.type, message: String(error.error_message ?? error.message ?? error.error ?? error.direct_reason ?? error.classification ?? '').slice(0, 500), scope: error.cycle_id && error.event_type === 'SOURCE_ERROR' ? 'POLL' : 'TRANSPORT_OR_SOURCE' } : null,
        history_basis: 'Last 64 complete diagnostics within a 64 KiB tail; absent history is unknown, never zero.',
        result: event?.result ?? null, exit_code: event?.exit_code ?? null, error: event?.error_message ?? event?.error ?? (event?.exit_code ? event?.direct_reason : null) ?? null,
        meaning: 'Last recorded producer diagnostic; connection acknowledgement alone does not prove current traffic.' };
    });
    return { contract: wrap(contract, { ...c, start: iso(c.start_ms), requested_duration: c.end_ms - c.start_ms }),
      status, telemetry: wrap(status, { at: status.data?.updated_at ?? iso(status.data?.at), l2: status.data, trades: { lanes: trades } }),
      report: sessionTerminal.available || terminal.available && terminal.data?.schema_version === 'v2-acquisition-terminal-v1' && terminal.data.run_id === c.run_id && terminal.data.contract_hash === c.contract_hash ? wrap(terminal, {
        run_id: c.run_id, commit_sha: c.commit_sha, end: sessionTerminal.available ? terminal.data.certification.as_of : terminal.mtime,
        result: sessionTerminal.available && readiness.result==='FAIL' ? 'FAIL' : terminal.data.result,
        readiness_result: readiness.result, readiness_blockers: readiness.blockers,
        capture_result: terminal.data.result, maintenance_result: terminal.data.maintenance_quiescent ? 'PASS' : 'UNKNOWN',
        l2: status.data, trades: { lanes: trades }
      }) : null,
      lanes, raw, producers, readiness, terminal: terminal.data };
  };
}
