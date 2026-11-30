const escape = value => String(value).replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
const value = item => item == null ? '<span class="unknown">Not available</span>' : escape(typeof item === 'object' ? JSON.stringify(item) : typeof item === 'number' ? new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 }).format(item) : item);
const label = key => key.replaceAll('_', ' ');
const eventTime = item => value(typeof item === 'number' && Number.isFinite(item) ? new Date(item).toISOString() : item);
const badge = state => `<span class="badge ${/FAIL|ABORT|CRITICAL/.test(state) ? 'critical' : /STALE|DEGRADED|REBUILD|RESYNC|WARNING/.test(state) ? 'warning' : /PASS|COMPLETED|HEALTHY|LIVE|RUNNING/.test(state) ? 'healthy' : 'unknown'}">${escape(state)}</span>`;
const facts = object => `<dl>${Object.entries(object).map(([key, item]) => `<dt>${escape(label(key))}</dt><dd>${value(item)}</dd>`).join('')}</dl>`;
const panel = (title, body, cls = '') => `<section class="panel ${cls}"><h2>${title}</h2>${body}</section>`;
function lanes(rows, kind) {
  return `<div class="table-wrap"><table><caption>${kind} · 6 lanes</caption><thead><tr>${['Venue / symbol', 'Captured', 'Persisted', 'State', 'Last event (UTC)', kind === 'Trades' ? 'Max interarrival ms' : 'Source gap ms', 'Sequence mismatches', 'Reconnects'].map(x => `<th scope="col">${x}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr data-lane="${kind}-${row.venue}-${row.symbol}"><th scope="row">${escape(row.venue.toUpperCase())} ${escape(row.symbol.replace('USDT', ''))}</th><td>${value(row.captured)}</td><td>${value(row.persisted)}</td><td>${badge(row.state)}</td><td>${eventTime(row.last_event)}</td><td>${value(row.source_gap_ms)}</td><td>${value(row.sequence_mismatches)}</td><td>${value(row.reconnects)}</td></tr>`).join('')}</tbody></table></div>`;
}

export function renderDashboard(model) {
  const latency = `<div class="table-wrap"><table><caption>Trusted-view latency · milliseconds</caption><thead><tr><th scope="col">L2 lane</th>${['p50', 'p95', 'p99', 'p99.9', 'max', 'Slow path'].map(x => `<th scope="col">${x}</th>`).join('')}</tr></thead><tbody>${model.l2_lanes.map(row => `<tr><th scope="row">${escape(row.venue)} ${escape(row.symbol)}</th>${['p50', 'p95', 'p99', 'p99_9', 'max'].map(key => `<td>${value(row.latency?.[key])}</td>`).join('')}<td>${value(row.slow_path)}</td></tr>`).join('')}</tbody></table></div>`;
  return `<div class="run-banner"><div><span class="eyebrow">CURRENT RUN</span><h2>${value(model.run.run_id)}</h2></div>${badge(model.run.status)}</div><main>
    ${panel('Run', facts(Object.fromEntries(Object.entries(model.run).filter(([key]) => !['completed', 'run_id', 'status'].includes(key)))), 'wide')}
    ${panel('L2 capture', lanes(model.l2_lanes, 'L2'), 'wide')}
    ${panel('Trade capture', lanes(model.trade_lanes, 'Trades') + '<p class="note">Trade interarrival silence is not proof of data loss.</p>', 'wide')}
    ${panel('Persistence', facts(model.persistence))}${panel('Compaction', facts(model.compaction))}
    ${panel('Active-part index <span class="badge">DERIVED / REBUILDABLE</span>', facts(model.active_index))}
    ${panel('Memory', facts(model.memory) + '<p class="note">Bytes. A single sample does not establish a memory leak.</p>')}
    ${panel('Latency', latency + '<p class="note">Unavailable values are not emitted by the selected artifact. Top-K retention is capped at 8 per lane.</p>', 'wide')}
    ${panel('Reconnect / source health', facts(model.source_health))}
    ${panel('Alerts', `<ul id="alerts">${model.alerts.length ? model.alerts.map(alert => `<li>${badge(alert.severity)} ${escape(alert.message)}</li>`).join('') : '<li>No alerts from the available evidence.</li>'}</ul>`)}
    ${panel('Observability sources', `<div id="sources">${Object.entries(model.sources).map(([name, source]) => `<div><strong>${escape(name)}</strong>${badge(source.state)}<span>${value(source.captured_at)}${source.error ? ` · ${escape(source.error)}` : ''}</span></div>`).join('')}</div><p class="note">Five-minute summary: ${value(model.summary.at)}</p>`, 'wide')}
  </main>`;
}

if (typeof document !== 'undefined' && document.body.dataset.surface !== 'collector') {
  const update = async () => {
    try {
      const response = await fetch('/api/dashboard', { signal: AbortSignal.timeout(5000) });
      if (!response.ok) throw new Error('unavailable');
      const model = await response.json();
      document.querySelector('#dashboard').innerHTML = renderDashboard(model);
      document.querySelector('#connection').textContent = `Updated ${new Date(model.captured_at).toLocaleTimeString()} · GET only`;
      document.body.classList.remove('offline');
    } catch { document.body.classList.add('offline'); document.querySelector('#connection').textContent = 'Unavailable · retained values are stale'; }
    finally { setTimeout(update, 3000); }
  };
  update();
}
