import { badge, facts, escape } from './ui.js';
import { renderMarketDetail, renderMarketDetailSummary, renderMarketDetailVenue } from './market-detail.js';
const views = { overview: 'Overview', sources: 'Sources', mce: 'MCE', host: 'Host Health', diagnostics: 'Diagnostics' };
const time = v => v == null ? '—' : Number.isFinite(Date.parse(v)) || typeof v === 'number' ? new Date(v).toISOString().replace('T', ' ').replace(/\.\d{3}Z$/, ' UTC') : '—';
const duration = ms => Number.isFinite(ms) ? `${Math.floor(ms / 3600000)}h ${Math.floor(ms / 60000) % 60}m` : 'NOT_REPORTED';
const evidence = (value, key) => value && typeof value === 'object' ? Object.entries(value).map(([name, item]) => {
  const id = `${key}/${name}`;
  return item && typeof item === 'object' ? `<details data-key="${escape(id)}"><summary>${escape(name.replaceAll('_', ' '))}</summary>${evidence(item, id)}</details>` : `<div class="evidence-row"><strong>${escape(name.replaceAll('_', ' '))}</strong> ${escape(item ?? 'NOT_REPORTED')}</div>`;
}).join('') : escape(value ?? 'NOT_REPORTED');
export function renderDiagnostics(model) {
  const names = { alerts: 'Selected run findings · retained evidence', current_alerts: 'Current operational warnings', historical_alerts: 'Historical Run Failures', telemetry_coverage: 'Telemetry Coverage', source_lanes: 'Source telemetry and provenance', remote_health: 'REMOTE HEALTH · EXTERNAL OBSERVATION', v2_observation: 'V2 persisted source records', machine: 'Lifecycle / machine', freshness: 'Observability source freshness', certification: 'Certification', host_health: 'Detailed mount and storage checks' };
  const order = ['telemetry_coverage', 'certification', 'source_lanes'];
  const entries = [...order.filter(k=>k in model).map(k=>[k,model[k]]), ...Object.entries(model).filter(([k])=>!order.includes(k))];
  return `<p class="note">LOCAL OBSERVATION · Read-only evidence. Native certification remains authoritative.</p><div class="evidence-groups">${entries.map(([key, value]) => `<details data-key="model/${escape(key)}"><summary>${escape(names[key] ?? key.replaceAll('_', ' '))}</summary>${key === 'telemetry_coverage' ? `<p class="note">${escape(value.classification_note)}</p>${(value.fields ?? []).map(f=>`<p><strong>${escape(f.lane)} · ${escape(f.field)}</strong><br>${escape(f.classification)}${f.resolved ? ' · mapped' : ''}<br><small>${escape(f.authority)}</small></p>`).join('')}` : evidence(value, key)}</details>`).join('')}</div>`;
}
const number = value => Number.isFinite(value) ? new Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1}).format(value) : '—';
const age = f => !Number.isFinite(f?.age_ms) ? '—' : f.age_ms < 0 ? 'Clock skew' : f.age_ms < 60000 ? `${Math.floor(f.age_ms / 1000)}s ago` : `${Math.floor(f.age_ms / 60000)}m ago`;
const sourceLabel = state => ({POLLING_OK:'POLLING OK',NOT_APPLICABLE:'N/A',NO_EVENT:'No events',AWAITING_DATA:'Awaiting data'}[state] ?? state);
const sourceBadge = state => `<span class="source-badge ${/FAIL|DISCONNECT/.test(state) ? 'is-failed' : /STALE|SKEW|CONNECTING/.test(state) ? 'is-warning' : /^(LIVE|POLLING_OK|SAMPLING|FRESH)$/.test(state) ? 'is-live' : ''}">${escape(sourceLabel(state))}</span>`;
const sourceFields = lane => lane.venue === 'hyperliquid' && lane.stream === 'MARKET_STATE'
  ? 'Includes perpetual open interest (OI), funding rate, premium, mark price and oracle price. OI and funding share this market-state snapshot and its landed count.'
  : lane.venue === 'deribit' && lane.stream === 'OPTION_STATE'
    ? 'Includes open interest (OI) for individual option contracts, mark IV, mark price and underlying price. This is option OI; perpetual OI and funding are separate products.'
    : '';
function missingDerivativeCoverage(rows, venue) {
  if (!['binance', 'okx'].includes(venue)) return '';
  const lanes = rows.filter(l => l.venue === venue);
  return [['Perpetual OI', 'OPEN_INTEREST'], ['Funding rate', 'FUNDING']]
    .filter(([, stream]) => !lanes.some(l => l.stream === stream))
    .map(([label]) => `<div class="lane-card"><strong>${label}</strong> ${sourceBadge('NOT_REPORTED')}<p class="note">No corresponding source lane is reported by this Collector. Trades and L2 do not establish ${label === 'Perpetual OI' ? 'OI' : 'funding'} coverage.</p></div>`).join('');
}
const statusGuide = `<aside class="status-guide" aria-label="Status guide"><strong>Status guide</strong><dl>
  <div><dt>UNKNOWN</dt><dd>Insufficient current evidence; not proof of health.</dd></div>
  <div><dt>NOT_REPORTED</dt><dd>The producer does not emit this metric.</dd></div>
  <div><dt>SAMPLING / POLLING OK</dt><dd>Successful scheduled polls, not continuous streaming.</dd></div>
  <div><dt>STALE</dt><dd>Previously observed telemetry is past its freshness threshold.</dd></div>
  <div><dt>STOPPED</dt><dd>Recorded stop or terminal evidence; live updates are not expected. Retained failures still apply to that run.</dd></div>
  <div><dt>N/A</dt><dd>Metric does not apply (NOT_APPLICABLE).</dd></div>
  <div><dt>NO_EVENT / AWAITING DATA</dt><dd>No event observed in the reported poll or transport session; not a guarantee against data loss.</dd></div>
  <div><dt>PENDING</dt><dd>The campaign outcome is not yet finalized. Hourly results and retained native failures remain independent.</dd></div>
  <div><dt>PARTIAL BOUNDARY</dt><dd>Only part of this canonical hour is inside the declared acquisition window. Excluded from full-hour statistics; native evidence is retained.</dd></div>
</dl></aside>`;
const tradeObservationNote = model => !model.source_telemetry && model.v2_observation?.raw_landing
  ? 'Pre-instrumentation Collectors do not emit Trades connection or receive metrics. Landed counts do not prove live reception.'
  : 'Receive telemetry and persisted counts are independent; landed records alone do not prove live reception.';
const sumKnown = (rows, key) => rows.length && rows.every(row => Number.isFinite(row[key])) ? rows.reduce((n, row) => n + row[key], 0) : null;
export const diskSize = bytes => !Number.isFinite(bytes) ? 'UNKNOWN' : `${(bytes / 1024 ** 3).toFixed(2)} GiB · ${(bytes / 10 ** 12).toFixed(3)} TB · ${(bytes / 1024 ** 4).toFixed(3)} TiB`;
export function overviewValues(model, disconnected = false) {
  const l2 = model.l2_lanes ?? [], raw = model.v2_observation?.raw_landing;
  const trades = raw?.state === 'AVAILABLE' ? sumKnown(raw.products.filter(p => p.product === 'TRADE' || p.product === 'OPTION_TRADE'), 'persisted') : sumKnown(model.trade_lanes ?? [], 'persisted');
  const activeAlerts = (model.current_alerts ?? model.alerts ?? []).filter(a => ['WARNING', 'CRITICAL'].includes(a.severity));
  const fresh = !disconnected && model.freshness?.collector_process?.state === 'FRESH';
  return { trades, l2: sumKnown(l2, 'persisted'), activeAlerts, fresh };
}

const metric = (label, value, note = '') => `<div class="overview-metric"><dt>${escape(label)}</dt><dd>${escape(value)}</dd>${note ? `<small>${escape(note)}</small>` : ''}</div>`;
const alertList = alerts => `<ul>${alerts.map(a => `<li class="${a.severity === 'CRITICAL' ? 'critical-alert' : ''}"><strong>${escape(a.severity)}</strong> ${a.run_id ? `<span>${escape(a.run_id)} · </span>` : ''}${escape(a.message)}</li>`).join('')}</ul>`;
function storageFacts(model, disconnected) {
  const s = model.storage ?? {}, available = !disconnected && s.state === 'AVAILABLE';
  const reason = s.reason === 'STORAGE_IDENTITY_NOT_CONFIGURED' ? 'Storage identity is not configured. Total, used and available capacity cannot be attributed to Lexar.'
    : s.reason ? `Configured hot mount could not be verified (${s.reason}). Capacity is withheld to avoid reporting another filesystem.` : s.scope;
  return facts({'Measurement':disconnected ? 'DISCONNECTED' : s.state ?? 'UNKNOWN',
    'Mount':s.mount ?? 'Not verified', 'Mount UUID':s.uuid ?? 'UNKNOWN', 'Filesystem':s.fstype ?? 'UNKNOWN', 'Sample (UTC)':time(s.observed_at),
    'Filesystem total':available ? diskSize(s.total_bytes) : 'UNKNOWN',
    'Used':available ? diskSize(s.used_bytes) : 'UNKNOWN',
    'Available':available ? diskSize(s.available_bytes) : 'UNKNOWN',
    'Utilization':available ? `${s.utilization_percent.toFixed(2)}%` : 'UNKNOWN',
    'Lexar temperature':!disconnected && Number.isFinite(s.temperature_c) ? `${s.temperature_c.toFixed(1)} °C` : 'UNKNOWN',
    '24-hour used-space change':available && s.growth_24h_bytes == null ? 'Collecting 24-hour baseline' : available ? diskSize(s.growth_24h_bytes) : 'UNKNOWN',
    'Factual footprint':diskSize(s.factual_root_usage), 'Staging footprint':diskSize(s.staging_root_usage),
    'Published footprint':diskSize(s.publication_root_usage)}) +
    `<p class="note">TB = 10¹² bytes; TiB = 2⁴⁰ bytes; GiB = 2³⁰ bytes. Used excludes filesystem free blocks; available excludes reserved blocks.</p><p class="note">${escape(reason ?? 'Storage identity is not configured.')}</p><p class="note">${escape(s.footprint_reason ?? '')}. ${escape(s.growth_reason ?? '')}.</p>${s.temperature_c == null ? `<p class="note">${escape(s.temperature_reason ?? '')}</p>` : ''}`;
}
function renderHourlyCertification(model, disconnected, history) {
  const cert = model.certification ?? {}, scope = cert.history_scope;
  const hourly = history?.date ? history.result?.hourly ?? { state: 'UNKNOWN', reason: history.loading ? 'Loading selected date…' : 'Selected date unavailable; retry or choose another date.' } : cert.hourly;
  const selectedDate = history?.date ?? scope?.current_date;
  const heading = `<h2>Hourly certification</h2>${scope ? `<div class="hourly-date-controls" data-key="hourly-date-controls"><label>Certification date (UTC) <input type="date" data-key="hourly-date" data-hourly-date value="${escape(selectedDate)}" min="${escape(scope.first_date)}" max="${escape(scope.current_date)}"></label><button type="button" data-hourly-step="-1" ${selectedDate <= scope.first_date ? 'disabled' : ''}>Previous day</button><button type="button" data-hourly-step="1" ${selectedDate >= scope.current_date ? 'disabled' : ''}>Next day</button><button type="button" data-hourly-current>Current day</button></div><p class="note">Selected UTC date: ${escape(selectedDate)} · table and full-hour totals below cover this date only. Earlier dates remain available back to ${escape(scope.first_date)}. ${history?.date ? 'Historical view · native worker metadata only; no data replay.' : 'Following the current session day automatically.'}</p>
    <p class="hourly-session-summary"><strong>Whole-session totals · product-hour segments</strong>: PASS ${number(cert.certified_pass)} · FAIL ${number(cert.failed)} · uncertified ${number(cert.terminal_uncertified)} · blocked ${number(cert.blocked_predecessor)}. Counts are worker-reported, not hourly totals. Session schedule: ${escape(disconnected ? 'UNKNOWN' : cert.operational?.state ?? 'UNKNOWN')} · overdue / failed segments: ${disconnected ? '—' : number(cert.operational?.debt)}. Retained failures apply across all dates.</p>` : ''}`;
  const sessionStart = Date.parse(model.active_run?.session_start), clockNow = Date.parse(model.captured_at);
  const firstClose = (Math.floor(sessionStart / 3600000) + 1) * 3600000;
  if (!disconnected && model.active_run?.acquisition_mode === 'CONTINUOUS'
      && !history?.date && hourly?.reason === 'WORKER_STATES_UNAVAILABLE' && clockNow >= sessionStart && clockNow < firstClose)
    return `<section class="hourly-certification">${heading}<p>NOT CERTIFIED YET · first hourly interval is still open</p><p class="note">First interval closes at ${time(firstClose)}. No worker certification metadata has been reported yet. This is not a PASS.</p></section>`;
  if (hourly?.state !== 'AVAILABLE') return `<section class="hourly-certification">${heading}<p>UNKNOWN · ${escape(hourly?.reason ?? 'Hourly native metadata unavailable')}</p><p class="note">Missing evidence is not a PASS. Native certification evidence is available in Diagnostics when reported.</p></section>`;
  const full = hourly.full_hours, boundary = hourly.boundary_hours;
  const rows = (hours, key) => `<div class="table-wrap" data-scroll-key="${key}"><table class="hourly-table"><thead><tr><th scope="col">Canonical hour (UTC)</th><th scope="col">Coverage</th><th scope="col">Verified hourly result</th><th scope="col">PASS / expected</th><th scope="col">FAIL</th><th scope="col">Uncertified</th><th scope="col">Blocked / queued / active / missing</th><th scope="col">Evidence</th></tr></thead><tbody>${hours.map(h => `<tr><th scope="row">${escape(time(h.start_ms))}<br>to ${escape(time(h.end_ms))}</th><td>${escape(h.coverage === 'PARTIAL_BOUNDARY' ? 'PARTIAL BOUNDARY' : 'FULL HOUR')}</td><td>${disconnected ? 'UNKNOWN · retained' : badge(h.result)}${h.recovered && !disconnected ? `<br><small>${h.recovered} recovered by full audit</small>` : ''}</td><td>${h.passed} / ${h.expected}</td><td>${h.failed}</td><td>${h.uncertified}</td><td>${h.blocked} / ${h.ready} / ${h.active} / ${h.unobserved}</td><td><details data-key="hour/${h.start_ms}"><summary>${h.findings_total ? `${h.findings_total} retained findings` : 'Recorded metadata'}</summary><p>Declared acquisition overlap: ${(h.covered_ms / 60000).toFixed(1)} minutes. Retained failure markers: ${h.retained_failures}.</p>${h.findings.map(f => `<div class="hourly-finding"><strong>${escape(f.venue)} · ${escape(f.product)} · ${escape(f.instrument)} · ${escape(f.state)}</strong><p>${escape(f.reason)}</p>${f.first_failure ? `<p>First failure: ${escape(f.first_failure)}</p>` : ''}<code>${escape(f.evidence)}</code></div>`).join('')}${h.findings_total > h.findings.length ? `<p>${h.findings.length} of ${h.findings_total} findings shown. Full records remain on the host.</p>` : ''}<p class="note">Native certificates and failure records are read-only. PASS reflects worker completion or an explicitly labeled independent audit recovery. Original failures remain retained.</p></details></td></tr>`).join('')}</tbody></table></div>`;
  const clock = Date.parse(model.captured_at), observed = hourly.hours.filter(h => h.start_ms <= clock), future = hourly.hours.filter(h => h.start_ms > clock);
  return `<section class="hourly-certification">${heading}<p class="note">${disconnected ? 'DISCONNECTED · retained hourly snapshot; current progress is unknown.' : `Snapshot ${time(history?.result?.captured_at ?? model.captured_at)} · worker metadata cached up to 30 seconds.`}</p>
    <dl class="hourly-totals">${metric('Full closed hours · PASS', full.passed)}${metric('Full closed hours · FAIL', full.failed)}${metric('Full closed hours · uncertified / blocked', `${full.uncertified} / ${full.blocked}`)}${metric('Full closed hours · pending / unknown', `${full.pending} / ${full.unknown}`)}</dl>
    <p class="boundary-note"><strong>Partial boundary hours are separate.</strong> ${boundary.observed} observed; native FAIL segments ${boundary.failed_segments}, uncertified segments ${boundary.uncertified_segments}. These hours are excluded only from full-hour statistics. All failure evidence and any additional integrity or source problems remain in force.</p>
    ${rows(observed, 'hourly/observed')}${future.length ? `<details data-key="hourly/future"><summary>${future.length} future hourly intervals · not certified yet</summary>${rows(future, 'hourly/future')}</details>` : ''}
    ${!history?.date && cert.audit_recovery ? `<p>Independent audit recovery: ${disconnected ? 'UNKNOWN · disconnected' : escape(cert.audit_recovery.state)} · ${disconnected ? '—' : number(cert.audit_recovery.count)} recovered product-hours. ${escape(cert.audit_recovery.reason ?? '')}${cert.audit_recovery.scope === 'HISTORICAL_SNAPSHOT' ? ` Historical verification at ${time(cert.audit_recovery.completed_at)}; current file bytes are not rechecked by the Dashboard.` : ''}</p>` : ''}
    ${cert.operational ? `<p>Certification schedule${scope ? " · whole session" : ""}: ${disconnected ? 'UNKNOWN' : escape(cert.operational.state)} · overdue / failed segments: ${disconnected ? '—' : number(cert.operational.debt)} · startup uncertified: ${number(cert.operational.startup_uncertified)}. First full-hour deadline: ${time(cert.operational.first_full_deadline_ms)}.</p><p class="note">${escape(cert.operational.note ?? cert.operational.reason ?? '')}</p>` : ''}
    <p>Native certification worker: ${badge(cert.state ?? 'UNKNOWN')}. Retained native failure: ${escape(cert.sticky_failure ?? 'None reported')}.</p>${cert.blockers?.length ? `<p>Native final blockers: ${escape(JSON.stringify(cert.blockers))}</p>` : ''}<p class="note">${escape(hourly.note)} ${escape(hourly.authority)}</p></section>`;
}
function renderOverview(model, disconnected, history) {
  const v = overviewValues(model, disconnected), run = model.run ?? {}, f = model.freshness ?? {};
  const active = model.active_run, last = model.last_run;
  const state = disconnected ? 'DISCONNECTED' : model.service_state === 'ONLINE' && v.fresh ? 'RUNNING' : model.service_state === 'STOPPED' ? 'STOPPED' : 'UNKNOWN';
  const seq = (model.l2_lanes ?? []).length ? sumKnown(model.l2_lanes, 'sequence_mismatches') : null;
  const certification = disconnected ? 'UNKNOWN · dashboard disconnected' : run.readiness_result ?? (run.completed || model.service_state === 'STOPPED' ? 'UNKNOWN · no final certification result' : active ? 'PENDING' : 'UNKNOWN');
  const retained = !active ? 'Retained run observation' : 'Selected active run';
  return `<section class="operation-context"><h2>Current Host Status</h2><div class="overview-status"><strong>Collector ${state}</strong><span>${v.activeAlerts.length ? `${v.activeAlerts.length} warnings / retained findings` : 'No current warnings in available evidence'}</span></div><p class="note">Operational health (includes retained findings): ${escape(disconnected ? 'UNKNOWN' : model.overall_state ?? 'UNKNOWN')}. Host monitor: ${escape(disconnected ? 'UNKNOWN' : model.host_health?.observation?.state ?? 'NOT_CONFIGURED')} · ${escape(model.run_context ?? '')}</p>
  <div class="run-context-grid"><section><h2>${active?.acquisition_mode === 'CONTINUOUS' ? 'Active continuous session' : 'Active Run'}</h2><strong>${escape(disconnected ? 'UNKNOWN · Dashboard disconnected' : active?.run_id ?? (state === 'STOPPED' ? 'None · Collector stopped' : 'Not confirmed'))}</strong>${active ? active.acquisition_mode === 'CONTINUOUS' ? `<p>${duration(active.elapsed_ms)} elapsed · continuous acquisition · manual stop</p><p class="note">Daily logical Run: ${escape(active.logical_run_id)}. Boundary: ${time(active.logical_run_end)}; acquisition continues across this boundary.</p>` : `<p>${duration(active.elapsed_ms)} elapsed · ${duration(active.remaining_ms)} remaining</p>` : ''}</section>
  <section><h2>Last Run</h2><strong>${escape(last?.run_id ?? 'No completed run in selected evidence')}</strong>${last ? `<p>${escape(last.status)} · Native readiness: ${escape(last.readiness_result ?? 'UNKNOWN')}</p>` : ''}</section></div></section>
  <p class="note">${retained}: ${escape(run.run_id ?? 'UNKNOWN')}. Counters below belong to this run.</p>
  <dl class="overview-metrics">
   ${metric('Trades persisted', number(v.trades), 'Native landed batches; excludes buffered events')}
   ${metric('L2 persisted', number(v.l2), `${number(model.throughput?.rows_per_second)} rows/s · L2 only; unavailable while stopped`)}
   ${metric('Sequence errors', number(seq), 'Recorded integrity count; native certification remains authoritative')}
   ${metric('L2 receive freshness', disconnected ? 'UNKNOWN' : f.market_observation?.state ?? 'UNKNOWN', time(f.market_observation?.timestamp))}
   ${metric('Persistence freshness', disconnected ? 'UNKNOWN' : f.persistence?.state ?? 'UNKNOWN', f.persistence?.timestamp ? time(f.persistence.timestamp) : 'No durable-write timestamp; accumulated counts cannot establish write freshness.')}
   ${metric('Campaign result', certification, 'Whole-run final verdict. PENDING does not clear retained certification failures or imply all hours passed.')}
  </dl>
  ${renderMarketDetailSummary(model.market_detail, disconnected)}
  ${renderHourlyCertification(model, disconnected, history)}
  <section class="source-summary"><h2>${state === 'STOPPED' ? 'Stopped sources · retained observations' : 'Current source observations'}</h2>${['binance','okx','deribit','hyperliquid'].map(venue => {
    const rows = (model.source_lanes ?? []).filter(l => l.venue === venue);
    return `<div><strong>${escape(venue)}</strong>${rows.length ? [...new Set(rows.map(l => `${l.stream}: ${disconnected ? 'UNKNOWN' : l.state}`))].map(s => `<span>${escape(s)}</span>`).join('') : '<span>—</span>'}${renderMarketDetailVenue(model.market_detail, venue, disconnected)}</div>`;
  }).join('')}<p class="note">${tradeObservationNote(model)}</p></section>
  ${v.activeAlerts.length ? `<section class="attention"><h2>Current operational warnings</h2>${alertList(v.activeAlerts)}</section>` : ''}
  <section class="storage-summary"><h2>Lexar storage</h2>${storageFacts(model,disconnected)}</section>`;
}
export function sourceRows(model, disconnected = false) {
  if (model.source_lanes) return model.source_lanes.map(l => ({...l, connection: disconnected ? 'UNKNOWN' : l.state}));
  const fresh = !disconnected && model.freshness?.collector_process?.state === 'FRESH';
  const rows = [...(model.l2_lanes ?? []).map(l => ({...l, stream:'L2'})), ...(model.trade_lanes ?? []).map(l => ({...l, stream:'TRADE'}))];
  for (const p of model.v2_observation?.raw_landing?.products ?? []) {
    if (!rows.some(l => l.venue === p.venue && l.symbol === p.symbol && l.stream === p.product)) rows.push({...p, stream:p.product, state:'NOT_REPORTED'});
  }
  return rows.sort((a,b) => `${a.venue}/${a.symbol}/${a.stream}`.localeCompare(`${b.venue}/${b.symbol}/${b.stream}`)).map(l => ({...l, connection: !fresh ? 'UNKNOWN' : l.stale ? 'STALE' : l.state === 'LIVE' ? 'LIVE' : 'NOT_REPORTED'}));
}
function renderSources(model, disconnected) {
  const rows = sourceRows(model, disconnected);
  const p = model.persistence ?? {};
  const backlog = model.source_telemetry ? `<section class="attention"><h2>Raw producer backlog</h2>${facts({'Snapshot':time(p.raw_observation?.timestamp),'Snapshot state':disconnected ? 'UNKNOWN' : p.raw_observation?.state,'In-memory queue rows':disconnected ? null : p.trade_queue_rows,'In-memory queue bytes':disconnected ? null : p.trade_queue_bytes,'Spool rows':disconnected ? null : p.trade_spool_rows,'Spool bytes':disconnected ? null : p.trade_spool_bytes,'Accepted, not yet landed':disconnected ? null : p.raw_pending_records,'Writer observation':disconnected ? 'UNKNOWN' : p.raw_writer_state})}<p class="note">Pending includes in-flight landing. Spool can retain landed records awaiting native acknowledgment; queue and spool are not added to persisted totals.</p></section>` : '';
  const label = {L2:'L2 book',TRADE:'Trades',OPTION_TRADE:'Option trades',OPTION_STATE:'Option OI & state',OPTION_INSTRUMENT:'Instruments',MARKET_STATE:'Perpetual OI & funding',OPEN_INTEREST:'Perpetual OI',FUNDING:'Funding rate'};
  return `<p class="note">${tradeObservationNote(model)} — means unavailable; N/A means not applicable. Native snapshot counts cover its supervisor session; receipt totals cover the run; rates use producer snapshots. Persisted record age and receive age are independent. Expand a lane for exact UTC times, errors and provenance.</p>${backlog}<div class="source-groups">${['binance','okx','deribit','hyperliquid'].map(venue => `<section><h2>${escape(venue)}</h2><p class="note">${venue === 'deribit' ? 'Option OI is collected per contract in Option OI & state; universe polls and option trades are separate.' : venue === 'hyperliquid' ? 'BTC / ETH perpetual OI and funding are collected together in each market-state snapshot.' : 'Live trades need producer telemetry; landed counts alone do not establish connection state.'}</p>${rows.filter(l=>l.venue===venue).map(l => `<details class="lane-card" data-key="lane/${escape(l.venue)}/${escape(l.symbol)}/${escape(l.stream)}"><summary><span><strong>${escape(l.symbol)}</strong> ${escape(label[l.stream] ?? l.stream)}</span>${sourceBadge(l.display_state ?? l.connection)}<span>${number(l.persisted)} <small>landed</small></span><span><small>${l.mode === 'POLLING' || l.mode === 'POLLING_AND_EVENTS' ? 'Sample' : 'Receive'}</small> ${disconnected ? '—' : l.observation_state === 'NO_EVENT' && l.state === 'LIVE' ? 'No events · transport fresh' : age(l.source_freshness)}</span></summary><dl class="lane-metrics"><div><dt>Received</dt><dd>${number(l.captured)}</dd></div><div><dt>Receive / persist per s</dt><dd>${number(l.receive_rate)} / ${number(l.persistence_rate)}</dd></div><div><dt>Last landed record</dt><dd>${age(l.persisted_record)}</dd></div><div><dt>Last durable write</dt><dd>${age(l.durable_write)}</dd></div><div><dt>Transport / observations</dt><dd>${escape(sourceLabel(l.transport_state ?? 'UNKNOWN'))} / ${escape(sourceLabel(l.observation_state ?? 'UNKNOWN'))}</dd></div><div><dt>Poll interval / records</dt><dd>${l.mode === 'EVENT_STREAM' ? 'N/A' : (l.expected_poll_interval_ms ? number(l.expected_poll_interval_ms / 1000) + 's' : '—') + ' / ' + number(l.last_poll_records)}</dd></div><div><dt>Pending / writer</dt><dd>${number(l.pending_records)} / ${escape(l.persistence_state ?? 'UNKNOWN')}</dd></div><div><dt>Reconnects</dt><dd>${l.mode === 'POLLING' ? 'N/A' : number(l.reconnects)}</dd></div><div><dt>Sequence errors</dt><dd>${l.stream === 'L2' ? number(l.sequence_mismatches) : 'N/A'}</dd></div></dl>${sourceFields(l) ? `<p class="note">${escape(sourceFields(l))}</p>` : ''}<p class="note">${escape(l.missing_reason ?? '')}</p>${evidence(l,'lane/'+l.venue+'/'+l.symbol+'/'+l.stream)}</details>`).join('')}${model.supplementary_derivatives && model.supplementary_derivatives.state !== 'NOT_CONFIGURED' ? '' : missingDerivativeCoverage(rows, venue)}</section>`).join('')}</div>`;
}
function renderSupplementary(model, disconnected) {
  const s = model.supplementary_derivatives;
  if (!s || s.state === 'NOT_CONFIGURED') return '';
  return `<section class="attention"><h2>Supplementary perpetual OI & funding</h2><p class="note">Independent research collection. Counts cover this supplementary process. Funding is a live observation, not a settled payment. Native 16-product certification is unchanged.</p><p>Snapshot: ${time(s.observed_at_ms)} · ${escape(disconnected ? 'UNKNOWN' : s.state)}</p><div class="source-groups">${['binance','okx'].map(venue => `<section><h2>${venue}</h2>${s.lanes.filter(l=>l.venue===venue).map(l=>`<details class="lane-card" data-key="supplementary/${venue}/${l.symbol}/${l.stream}"><summary><span><strong>${escape(l.symbol)}</strong> ${l.stream==='FUNDING'?'Funding rate':'Perpetual OI'}</span>${sourceBadge(disconnected ? 'UNKNOWN' : l.state)}<span>${number(l.persisted)} <small>landed</small></span><span>${number(l.received)} <small>received</small></span></summary>${facts({'Last received (UTC)':time(l.received_at),'Last durable write (UTC)':time(l.durable_write_at),'OI unit':l.oi_unit ?? 'N/A','Last reported error':l.error ?? 'None reported'})}</details>`).join('')}</section>`).join('')}</div></section>`;
}
function renderHost(model, disconnected) {
  const h = model.host_health ?? {}, fresh = !disconnected && h.observation?.state === 'FRESH';
  const t = model.host_telemetry ?? {}, live = !disconnected && t.observation?.state === 'FRESH', cpuLive = live && t.cpu_observation?.state === 'FRESH';
  const value = (v, unit = '', digits = 1) => Number.isFinite(v) ? `${v.toFixed(digits)}${unit}` : 'UNKNOWN';
  const memory = live && t.memory ? `${value(t.memory.used_bytes / 1024 ** 3, '', 2)} / ${value(t.memory.total_bytes / 1024 ** 3, ' GiB', 2)} · ${value(t.memory.used_percent, '%')}` : 'UNKNOWN';
  const remote = !disconnected && model.remote_health?.configured === 'YES' && model.remote_health?.availability === 'AVAILABLE';
  const host = {'CPU usage':cpuLive ? value(t.cpu?.usage_percent, '%') : 'UNKNOWN',
    'CPU temperature':cpuLive ? value(t.cpu?.package_c, ' °C') : 'UNKNOWN',
    'CPU package power':cpuLive ? value(t.cpu?.package_power_w, ' W') : 'UNKNOWN',
    'CPU thermal throttling':cpuLive && typeof t.cpu?.thermal_active === 'boolean' ? t.cpu.thermal_active ? 'ACTIVE' : 'Not active at sample' : 'UNKNOWN',
    'Host memory':memory, 'AC power':live && typeof t.ac_online === 'boolean' ? t.ac_online ? 'Online' : 'Offline' : 'UNKNOWN',
    'Clock synchronization':live ? model.clock?.current_state ?? 'UNKNOWN' : 'UNKNOWN',
    'Clock observation source':live ? t.clock?.source ?? 'UNKNOWN' : 'UNKNOWN',
    'Current clock offset':live ? value(model.clock?.current_offset_seconds == null ? null : model.clock.current_offset_seconds * 1000, ' ms', 3) : 'UNKNOWN',
    'Ethernet / Wi-Fi':live && t.network?.length ? t.network.map(n => `${n.kind} ${n.name}: ${n.state}`).join(' · ') : 'UNKNOWN',
    'Local heartbeat reporter':live ? t.heartbeat_reporter?.state ?? 'UNKNOWN' : 'UNKNOWN',
    'External heartbeat status':remote ? model.remote_health.state : disconnected ? 'UNKNOWN' : 'Remote status reader not connected',
    'External heartbeat received':remote ? time(model.remote_health.last_seen) : 'Not observed'};
  return `<p class="note">Host sample: ${time(t.observation?.timestamp)} · ${disconnected ? 'DISCONNECTED' : escape(t.observation?.state ?? 'UNKNOWN')}. CPU sample: ${time(t.cpu_observation?.timestamp)}. Storage monitor: ${time(h.observation?.timestamp)} · ${disconnected ? 'DISCONNECTED' : escape(h.observation?.state ?? 'UNKNOWN')}.</p><div class="host-grid"><section><h2>Host telemetry</h2>${facts(host)}<p class="note">Local reporter state and external receipt are separate observations. A running reporter alone does not confirm delivery.</p></section><section><h2>Hot storage</h2>${storageFacts(model,disconnected)}</section>${(h.devices ?? []).map(d => `<section><h2>${escape(d.name)} NVMe</h2>${facts({'Temperature':fresh ? `${d.temperature_c ?? 'UNKNOWN'} °C` : 'UNKNOWN','SMART warnings':fresh ? d.critical_warning : null,'Media errors':fresh ? d.media_errors : null,'SSD percentage used':fresh ? d.percentage_used : null,'Available spare percent':fresh ? d.available_spare_percent : null})}</section>`).join('')}</div>`;
}
function sourceAvailability(row) {
  const a = row.availability;
  if (!a) return 'Not classified';
  const labels = {ENABLED:'Native connector enabled',UPSTREAM_ALTERNATIVE:'Official alternative configured',ALTERNATIVE_NOT_ENABLED:'Alternative not enabled',INPUT_NOT_CONNECTED:'Input not connected',AUTHORIZED_INPUT_REQUIRED:'Authorized input needed',CREDENTIAL_REQUIRED:'Credential needed',SOURCE_UNAVAILABLE:'Source unavailable at qualification',ACCESS_NOT_ESTABLISHED:'Access not established',DOCUMENT_ACCESS_REQUIRED:'Document access needed',DISABLED_REASON_UNKNOWN:'Reason unknown'};
  const alt = a.alternative;
  return `<strong>${escape(labels[a.status] ?? a.status)}</strong><small>${escape(a.reason)}</small>${alt ? `<small>Alternative: ${escape(alt.source_id)} · ${alt.enabled ? 'configured' : 'not enabled'}<br>Last recorded attempt: ${escape(alt.last_attempt_status)} · ${time(alt.last_attempt_recorded_at)}</small>` : ''}`;
}
function renderSupplementalInputs(inventory = {}, disconnected = false) {
  const rows = inventory.rows ?? [];
  const captures = rows.filter(r => r.retained_capture).length;
  return `<section class="mce-sources"><h2>Independent macro inputs</h2><p class="note">${escape(disconnected ? 'DISCONNECTED · retained inventory' : inventory.status ?? 'NOT_CONFIGURED')} · ${captures} retained source captures · cache updated ${time(inventory.updated_at)}. These inputs are separate from the native registry below. Retained captures and successful attempts do not establish current scheduler activity or current data coverage. Receipt age and reference period are shown separately.</p>
  ${!rows.length ? '<p>Supplemental input metadata is unavailable; no zero-coverage conclusion can be drawn.</p>' : `<details data-key="mce/supplemental-inputs"><summary>Inspect ${rows.length} supplemental input records</summary><div class="table-wrap" data-scroll-key="mce/supplemental"><table><thead><tr><th>Source / series</th><th>Region / dimension</th><th>Record role</th><th>Latest reference period</th><th>Last received · UTC</th><th>Receipt age</th><th>Last attempt</th></tr></thead><tbody>${rows.map(r=>`<tr><th scope="row">${escape(r.source_id)}<small>${escape(r.series_id ?? 'No retained series')} · ${escape(r.unit ?? 'Unknown unit')}</small></th><td>${escape(r.region ?? '—')}<small>${escape(r.dimension ?? '—')}</small></td><td>${r.role === 'LEGACY_RETAINED' ? 'Legacy record · replaced connector' : 'Independent supplemental input'}</td><td>${escape(r.latest_reference_period ?? '—')}</td><td>${time(r.received_at)}</td><td>${Number.isFinite(r.receipt_age_seconds) ? duration(r.receipt_age_seconds * 1000) : 'Unknown'}</td><td>${sourceBadge(r.last_attempt_status ?? 'UNKNOWN')}<small>${time(r.last_attempt_at)}</small></td></tr>`).join('')}</tbody></table></div></details>`}</section>`;
}
export function renderMce(mce = {}, disconnected = false) {
  const fresh = !disconnected && mce.observation?.state === 'FRESH';
  const state = fresh ? mce.state : disconnected ? 'DISCONNECTED' : 'UNKNOWN';
  const stateLabel = {AWAITING_AUTHORIZATION:'Prepared · awaiting authorization',RUNNING:'Running',PAUSED:'Paused',STOPPED:'Stopped',STOPPING:'Stopping',INACTIVE:'Inactive',FAILED:'Failed',NOT_INSTALLED:'Not installed',UNKNOWN:'Status unavailable',DISCONNECTED:'Dashboard disconnected'}[state] ?? 'Status unavailable';
  const s = mce.storage ?? {}, r = mce.resources ?? {}, limits = r.limits ?? {}, liveStorage = fresh && s.state !== 'UNKNOWN' && Number.isFinite(s.total_bytes);
  const amount = n => Number.isFinite(n) ? `${(n / 1024 ** 2).toFixed(1)} MiB` : '—';
  const limitBytes = key => typeof limits[key] === 'string' && /^\d+$/.test(limits[key]) ? Number(limits[key]) : NaN;
  const sources = mce.sources ?? [], enabled = sources.filter(row => row.enabled);
  const note = state === 'AWAITING_AUTHORIZATION' ? 'MCE is installed and prepared. Acquisition has not been authorized or started.'
    : state === 'RUNNING' ? 'MCE acquisition is running independently. Source outcomes and publication are reported separately.'
    : state === 'STOPPED' ? 'MCE is stopped. Previous observations are retained; they do not establish current coverage.'
    : 'MCE is monitored independently of Factory. Retained observations do not establish current acquisition or coverage.';
  return `<section class="mce-status operation-context"><h2>MCE acquisition</h2><div class="overview-status"><strong>${escape(stateLabel)}</strong><span>${escape(fresh ? mce.guard === 'NOT_STARTED' ? 'Guard not started' : `Guard: ${mce.guard ?? 'UNKNOWN'}` : 'Current Guard status unknown')}</span></div><p>${escape(note)}</p><p class="note">Monitor: ${escape(disconnected ? 'DISCONNECTED' : mce.observation?.state ?? 'UNKNOWN')} · ${time(mce.at)}. Read-only monitoring.</p>
    <dl class="overview-metrics">${metric('Native enabled sources', Number.isFinite(mce.source_enabled) ? `${mce.source_enabled} / ${mce.source_total}` : '—', 'Native configuration only; independent macro inputs are listed below. Not a count of healthy sources.')}
    ${metric('CPU usage', fresh && Number.isFinite(r.cpu_percent) ? `${r.cpu_percent.toFixed(1)}%` : '—', 'Measured between observer samples')}
    ${metric('Memory', fresh ? amount(r.memory_current) : '—', 'Current acquisition service usage')}
    ${metric('New observations · last cycle', number(mce.last_cycle_added), mce.runtime_at ? time(mce.runtime_at) : 'No continuous acquisition cycle recorded')}
    ${metric('Last cycle', fresh ? mce.runtime_observation?.state ?? 'UNKNOWN' : 'UNKNOWN', 'Polling can succeed without new observations')}
    ${metric('Publication · last cycle', mce.publication?.status ?? 'Not reported', mce.publication?.snapshot_id ?? 'No continuous publication recorded')}</dl>
    <div class="mce-grid"><section><h2>Session</h2>${facts({'Session':mce.session_id ?? 'UNKNOWN','Release':mce.release ?? 'UNKNOWN','Authorization':fresh ? mce.authorized ? 'Issued' : 'Not issued' : 'UNKNOWN','Stop latch':fresh ? mce.stop_latched ? 'Present' : 'Not present' : 'UNKNOWN'})}</section>
    <section><h2>Resource ceilings</h2>${facts({'Collector CPU':limits.CPUQuotaPerSecUSec === '1s' ? '100%' : limits.CPUQuotaPerSecUSec ?? 'UNKNOWN','Memory soft / hard':`${amount(limitBytes('MemoryHigh'))} / ${amount(limitBytes('MemoryMax'))}`,'Swap':limits.MemorySwapMax === '0' ? 'Disabled' : 'UNKNOWN','Tasks / open files':`${limits.TasksMax ?? '—'} / ${limits.LimitNOFILE ?? '—'}`,'Aggregate CPU / memory':`${r.aggregate?.CPUQuotaPerSecUSec === '2s' ? '200%' : 'UNKNOWN'} / ${typeof r.aggregate?.MemoryMax === 'string' && /^\d+$/.test(r.aggregate.MemoryMax) ? amount(Number(r.aggregate.MemoryMax)) : 'UNKNOWN'}`})}<p class="note">Ceilings, not reserved resources. Aggregate MCE limits remain independent of Factory.</p></section></div></section>
    <section class="storage-summary"><h2>MCE dedicated storage</h2>${facts({'Storage observation':fresh ? s.state ?? 'UNKNOWN' : 'UNKNOWN','Allocated capacity':Number.isFinite(s.allocated_bytes) ? `${(s.allocated_bytes / 1024**3).toFixed(0)} GiB` : 'UNKNOWN','Used / available':liveStorage ? `${amount(s.used_bytes)} / ${amount(s.available_bytes)}` : 'UNKNOWN','Utilization':liveStorage ? `${s.utilization_percent.toFixed(2)}%` : 'UNKNOWN','Active SQLite + sidecars':liveStorage ? amount(s.active_sqlite_bytes) : 'UNKNOWN','Active main database':liveStorage ? amount(s.main_bytes) : 'UNKNOWN'})}<p class="note">Warning 70% · pause 80% · stop 90%. Main rollover 384 MiB · main hard limit 512 MiB · active SQLite budget 1 GiB.</p></section>
    ${renderSupplementalInputs(mce.supplemental_inputs, disconnected)}
    <section class="mce-sources"><h2>Native source registry</h2><p class="note">${enabled.length} enabled · ${sources.length - enabled.length} disabled in the native registry. ${sources.filter(row=>!row.enabled && row.availability?.status === 'UPSTREAM_ALTERNATIVE').length} disabled connectors have an enabled official alternative; this is not a live-health count. Read the reason and alternative evidence for each disabled connector. NOT DUE means no request was scheduled this cycle. Recorded results and their cycle timestamps are retained separately from current polling and coverage. Historical staging data is not counted as new continuous acquisition.${mce.source_history_limited ? ' Receipt history is bounded; unavailable older attempts remain unknown.' : ''}</p>
    <div class="table-wrap" data-scroll-key="mce/sources"><table><thead><tr><th scope="col">Source</th><th scope="col">Enabled</th><th scope="col">Reason / alternative evidence</th><th scope="col">Cadence</th><th scope="col">This cycle</th><th scope="col">Last recorded attempt</th><th scope="col">Recorded at · UTC</th><th scope="col">Added · last attempt</th></tr></thead><tbody>${sources.map(row=>`<tr><th scope="row">${escape(row.name ?? row.source_id)}<small>${escape(row.source_id)}</small></th><td>${row.enabled ? 'Yes' : 'No'}</td><td class="source-explanation">${sourceAvailability(row)}</td><td>${Number.isFinite(row.interval_seconds) ? `${number(row.interval_seconds)}s` : '—'}</td><td>${sourceBadge(!fresh ? 'UNKNOWN' : (row.last_cycle_status ?? 'UNKNOWN').replaceAll('_', ' '))}</td><td>${row.enabled ? sourceBadge((row.last_attempt_status ?? 'NO_RECORDED_ATTEMPT').replaceAll('_', ' ')) : '—'}</td><td>${row.enabled ? time(row.last_attempt_recorded_at) : '—'}</td><td>${row.enabled ? number(row.last_attempt_added) : '—'}</td></tr>`).join('')}</tbody></table></div>${!sources.length ? '<p>No source registry observation is available.</p>' : ''}</section>`;
}
export function renderCollector(model, {view = 'overview', disconnected = false, refreshedAt = model.captured_at, history = null} = {}) {
  if (!(view in views)) view = 'overview';
  const heading = `<header class="collector-heading"><div><h1>Collector ${views[view]}</h1><p>Collector · Read-only monitoring</p></div><nav class="view-switch" aria-label="Dashboard view">${Object.entries(views).map(([id,label]) => `<button type="button" data-view="${id}" aria-pressed="${view === id}">${label}</button>`).join('')}</nav></header>`;
  const content = view === 'overview' ? renderOverview(model,disconnected,history) : view === 'sources' ? renderMarketDetail(model.market_detail,disconnected)+renderSources(model,disconnected)+renderSupplementary(model,disconnected) : view === 'mce' ? renderMce(model.mce,disconnected) : view === 'host' ? renderHost(model,disconnected) : renderDiagnostics(model);
  return `<main class="collector-shell ${view}-view">${heading}<p class="refresh-status">${disconnected ? 'DISCONNECTED · retained values are stale · ' : ''}Last successful refresh: ${time(refreshedAt)}</p>${content}${statusGuide}</main>`;
}
// Patch retained elements in place: replacing a scroll container interrupts the
// browser's native scrollbar drag even if its numeric offset is restored.
function patchChildren(parent, next) {
  const key = node => node.nodeType === 1 ? node.getAttribute('data-key') ?? node.getAttribute('data-scroll-key') ?? node.getAttribute('data-view') : null;
  const compatible = (a, b) => a?.nodeType === b.nodeType && a.nodeName === b.nodeName && key(a) === key(b);
  const keyed = new Map([...parent.childNodes].filter(node => key(node) !== null).map(node => [key(node), node]));
  let current = parent.firstChild;
  for (const desired of [...next.childNodes]) {
    let retained = key(desired) !== null ? keyed.get(key(desired)) : current;
    if (!compatible(retained, desired)) retained = desired.cloneNode(true);
    if (retained !== current) parent.insertBefore(retained, current);
    if (retained.nodeType === 1) {
      for (const attr of [...retained.attributes]) {
        if (attr.name === 'open' && retained.tagName === 'DETAILS') continue;
        if (!desired.hasAttribute(attr.name)) retained.removeAttribute(attr.name);
      }
      for (const attr of desired.attributes) {
        if (retained.getAttribute(attr.name) !== attr.value) retained.setAttribute(attr.name, attr.value);
      }
      patchChildren(retained, desired);
    } else if (retained.nodeValue !== desired.nodeValue) retained.nodeValue = desired.nodeValue;
    current = retained.nextSibling;
  }
  while (current) { const stale = current; current = current.nextSibling; stale.remove(); }
}
if (typeof document !== 'undefined') {
  let view = 'overview', latest, disconnected = false, refreshedAt, history = null, historyRequest = 0, historyCheckedAt = 0;
  const root = document.querySelector('#dashboard'), states = new Map();
  try { const saved = sessionStorage.getItem('collector-view'); if (saved in views) view = saved; } catch {}
  function saveDetails() { states.set(view, new Set([...root.querySelectorAll('details[open]')].map(d => d.dataset.key))); }
  const scrollAreas = () => [...root.querySelectorAll('[data-scroll-key], details[data-key]')];
  const scrollKey = node => node.dataset.scrollKey ? `region:${node.dataset.scrollKey}` : `details:${node.dataset.key}`;
  function draw() {
    if (!latest) return;
    const scroll = [scrollX,scrollY], focus = document.activeElement;
    const innerScroll = new Map(scrollAreas().map(node => [scrollKey(node), {
      left: node.scrollLeft, top: node.scrollTop,
      bottom: node.clientHeight > 0 && node.scrollHeight > node.clientHeight && node.scrollHeight - node.clientHeight - node.scrollTop <= 2
    }]));
    const focusKey = focus?.closest('details')?.dataset.key, focusView = focus?.dataset?.view;
    const next = document.createElement('template');
    next.innerHTML = renderCollector(latest, {view,disconnected,refreshedAt,history});
    patchChildren(root, next.content);
    const dateInput = root.querySelector('[data-hourly-date]');
    if (dateInput) dateInput.value = history?.date ?? latest.certification?.history_scope?.current_date ?? '';
    root.querySelectorAll('details').forEach(d => {d.open = states.get(view)?.has(d.dataset.key) ?? false;});
    if (focusKey) [...root.querySelectorAll('details')].find(d => d.dataset.key === focusKey)?.querySelector('summary')?.focus({preventScroll:true});
    else if (focusView) root.querySelector(`button[data-view="${focusView}"]`)?.focus({preventScroll:true});
    for (const node of scrollAreas()) {
      const saved = innerScroll.get(scrollKey(node));
      if (saved) {
        const top = saved.bottom ? node.scrollHeight - node.clientHeight : saved.top;
        if (node.scrollLeft !== saved.left) node.scrollLeft = saved.left;
        if (node.scrollTop !== top) node.scrollTop = top;
      }
    }
    window.scrollTo(...scroll);
  }
  async function selectHistory(date) {
    const request = ++historyRequest, runId = latest?.certification?.history_scope?.run_id;
    historyCheckedAt = Date.now();
    history = date ? { date, loading: true } : null;
    saveDetails(); draw();
    if (!date) return;
    try {
      const response = await fetch(`/api/collector/hourly/${encodeURIComponent(date)}`, {signal: AbortSignal.timeout(5000)});
      if (!response.ok) throw Error('History unavailable');
      const result = await response.json();
      if (result.schema_version !== 'collector-hourly-history-v1' || result.date !== date || result.run_id !== runId) throw Error('History scope changed');
      if (request !== historyRequest || latest?.certification?.history_scope?.run_id !== runId) return;
      history = { date, result };
    } catch {
      if (request !== historyRequest) return;
      history = { date, error: true };
    }
    saveDetails(); draw();
  }
  root.addEventListener('change', event => {
    if (event.target.matches('[data-hourly-date]') && event.target.value && event.target.validity.valid)
      void selectHistory(event.target.value);
  });
  root.addEventListener('click', event => {
    const dayButton = event.target.closest('button[data-hourly-step], button[data-hourly-current]');
    if (dayButton && !dayButton.disabled) {
      if (dayButton.hasAttribute('data-hourly-current')) void selectHistory(null);
      else {
        const date = history?.date ?? latest.certification.history_scope.current_date;
        void selectHistory(new Date(Date.parse(`${date}T00:00:00Z`) + Number(dayButton.dataset.hourlyStep) * 86400000).toISOString().slice(0,10));
      }
      return;
    }
    const button = event.target.closest('button[data-view]'); if (!button) return;
    saveDetails(); view = button.dataset.view;
    try {sessionStorage.setItem('collector-view',view);} catch {}
    draw(); window.scrollTo(0,0);root.querySelector(`button[data-view="${view}"]`)?.focus({preventScroll:true});
  });
  async function refresh() {
    try {
      const response = await fetch('/api/collector',{signal:AbortSignal.timeout(5000)});
      if (!response.ok) throw Error('unavailable');
      const next = await response.json();
      if (next.schema_version !== 'collector-dashboard-v1') throw Error('invalid snapshot');
      if (latest?.certification?.history_scope?.run_id !== next.certification?.history_scope?.run_id) { history = null; historyRequest++; }
      saveDetails(); latest=next;disconnected=false;refreshedAt=new Date().toISOString();draw();
      document.querySelector('#connection').textContent='';
      if (view === 'overview' && history?.date && !history.loading && Date.now() - historyCheckedAt >= 30000) void selectHistory(history.date);
    } catch {saveDetails();disconnected=true;draw();document.querySelector('#connection').textContent='Dashboard disconnected — retained values are stale; host state is unknown.';}
    finally {setTimeout(refresh,3000);}
  }
  refresh();
}
