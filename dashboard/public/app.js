const $ = id => document.getElementById(id);
const dash = value => value === null || value === undefined || value === '' ? '—' : String(value);

function utc(value) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? date.toISOString() : '—';
}

function duration(value) {
  if (!Number.isFinite(value)) return '—';
  const seconds = Math.max(0, Math.floor(value / 1000));
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  const rest = seconds % 60;
  return `${days ? `${days}d ` : ''}${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`;
}

function age(value) {
  if (!Number.isFinite(value)) return '—';
  const seconds = Math.max(0, Math.floor(value / 1000));
  const minutes = Math.floor(seconds / 60);
  return minutes ? `${minutes}m ${seconds % 60}s` : `${seconds}s`;
}

function rate(value, unit, signed = false) {
  if (!Number.isFinite(value)) return 'WARMING_UP';
  const prefix = signed && value > 0 ? '+' : '';
  return `${prefix}${value.toFixed(2)} ${unit}`;
}

function compact(value) {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'number') return new Intl.NumberFormat('en-US').format(value);
  return String(value);
}

function bytes(value) {
  if (!Number.isFinite(value)) return compact(value);
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  const unit = Math.min(Math.floor(Math.log(Math.max(value, 1)) / Math.log(1024)), units.length - 1);
  return `${(value / 1024 ** unit).toFixed(unit ? 2 : 0)} ${units[unit]}`;
}

function badge(state) {
  const element = document.createElement('span');
  element.className = `badge ${String(state).toLowerCase()}`;
  element.textContent = state;
  return element;
}

function definitionList(target, entries) {
  const nodes = [];
  for (const [label, value] of entries) {
    const term = document.createElement('dt');
    const definition = document.createElement('dd');
    term.textContent = label;
    definition.textContent = dash(value);
    nodes.push(term, definition);
  }
  target.replaceChildren(...nodes);
}

function renderIdentity(run) {
  definitionList($('identity'), [
    ['status', run.status],
    ['process_started_at', utc(run.process_started_at)],
    ['collection_started_at', utc(run.collection_started_at)],
    ['controlled_restart_at', utc(run.controlled_restart_at)],
    ['expected_end', utc(run.expected_end)],
    ['health_snapshot_at', utc(run.health_snapshot_at)],
    ['last_landing_time', utc(run.last_landing_time)]
  ]);
}

const metricLabels = {
  active_workers: 'Active Workers',
  connected_no_event_workers: 'Connected / No Events',
  failed_workers: 'Failed Workers',
  events_received: 'Events',
  rows_landed: 'Rows Landed',
  files_written: 'Files Written',
  queue_depth: 'Queue Depth',
  max_queue_depth: 'Max Queue Depth',
  spool_depth: 'Spool Depth',
  disk_free: 'Disk Free'
};

function renderPipeline(pipeline) {
  const nodes = Object.entries(pipeline).map(([name, item]) => {
    const box = document.createElement('div');
    const label = document.createElement('span');
    const value = document.createElement('strong');
    if (name === 'spool_depth' && item.value > 0) box.classList.add('attention');
    label.textContent = metricLabels[name];
    value.textContent = name === 'disk_free' ? bytes(item.value) : compact(item.value);
    box.append(label, value, badge(item.state));
    box.title = `captured_at=${dash(item.captured_at)} · age_ms=${dash(item.age_ms)}`;
    return box;
  });
  $('pipeline').replaceChildren(...nodes);
}

function renderCapacity(capacity) {
  const one = capacity.one_minute;
  const five = capacity.five_minutes;
  const entries = [
    ['Ingestion 1m', rate(one.ingestion_per_s, 'events/s')],
    ['Landing 1m', rate(one.landing_per_s, 'rows/s')],
    ['Service Margin 1m', rate(one.service_margin_per_s, '/s', true)],
    ['Queue Slope 1m', rate(one.queue_slope_per_s, 'events/s', true)],
    ['Ingestion 5m', rate(five.ingestion_per_s, 'events/s')],
    ['Landing 5m', rate(five.landing_per_s, 'rows/s')],
    ['Service Margin 5m', rate(five.service_margin_per_s, '/s', true)],
    ['Queue Slope 5m', rate(five.queue_slope_per_s, 'events/s', true)],
    ['Last Landing', age(capacity.last_landing_age_ms)],
    ['Capacity', capacity.state]
  ];
  $('capacity').replaceChildren(...entries.map(([labelText, valueText], index) => {
    const box = document.createElement('div');
    const label = document.createElement('span');
    const value = document.createElement('strong');
    label.textContent = labelText;
    value.textContent = valueText;
    box.append(label, value);
    if (index === entries.length - 1) box.append(badge(valueText));
    return box;
  }));
}

function renderLanes(lanes) {
  const rows = lanes.map(lane => {
    const row = document.createElement('tr');
    const values = [lane.venue, lane.market_type, lane.symbol, null, lane.lane_id, lane.observed_watermark, lane.landed_watermark, lane.last_event, null];
    values.forEach((value, index) => {
      const cell = document.createElement('td');
      if (index === 3) cell.append(badge(lane.state));
      else if (index === 8) cell.append(badge(lane.source.state));
      else cell.textContent = index >= 5 && index <= 7 ? utc(value) : dash(value);
      row.append(cell);
    });
    return row;
  });
  $('lanes').replaceChildren(...rows);
  $('lane-summary').textContent = `${lanes.length} lanes`;
}

function renderAlerts(alerts) {
  if (!alerts.length) {
    const item = document.createElement('li');
    item.textContent = 'No alerts in persisted runtime state.';
    $('alerts').replaceChildren(item);
    return;
  }
  $('alerts').replaceChildren(...alerts.map(alert => {
    const item = document.createElement('li');
    item.append(badge(alert.severity), document.createTextNode(` ${alert.message}${alert.value === null ? '' : ` (${compact(alert.value)})`}`));
    return item;
  }));
}

function renderSources(sources) {
  $('sources').replaceChildren(...Object.entries(sources).map(([name, source]) => {
    const row = document.createElement('div');
    const label = document.createElement('strong');
    const detail = document.createElement('span');
    label.textContent = name;
    detail.textContent = `captured=${dash(source.captured_at)} · mtime=${dash(source.file_mtime)} · age=${duration(source.age_ms)}${source.error ? ` · ${source.error}` : ''}`;
    row.append(label, badge(source.state), detail);
    return row;
  }));
}

function render(data) {
  document.body.classList.remove('offline');
  $('status').textContent = data.run.status;
  $('status').className = data.run.active ? 'status-active' : 'status-warning';
  $('captured-at').textContent = `UTC ${utc(data.captured_at)}`;
  $('browser-time').textContent = `Local ${new Date().toLocaleString()}`;
  $('process-uptime').textContent = duration(data.run.process_uptime_ms);
  $('collection-elapsed').textContent = duration(data.run.collection_elapsed_ms);
  $('restart-remaining').textContent = duration(data.run.restart_remaining_ms);
  $('run-remaining').textContent = duration(data.run.run_remaining_ms);
  renderIdentity(data.run);
  renderPipeline(data.pipeline);
  renderCapacity(data.capacity);
  renderLanes(data.lanes);
  renderAlerts(data.alerts);
  renderSources(data.sources);
}

async function refresh() {
  try {
    const response = await fetch('/api/dashboard', { cache: 'no-store' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
  } catch (error) {
    document.body.classList.add('offline');
    $('status').textContent = 'DASHBOARD SOURCE UNAVAILABLE';
    $('captured-at').textContent = error instanceof Error ? error.message : String(error);
  }
}

refresh();
setInterval(refresh, 1_000);
