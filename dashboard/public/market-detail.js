import { escape } from './ui.js';
const number = n => Number.isFinite(n) ? n.toLocaleString('en-US') : '—';
const time = n => Number.isFinite(n) && Number.isFinite(new Date(n).getTime()) ? new Date(n).toISOString().replace('T', ' ').replace('.000Z', ' UTC').replace('Z', ' UTC') : '—';
const configured = value => value && value.state !== 'NOT_CONFIGURED';
const laneState = (value, lane, disconnected) => disconnected ? 'UNKNOWN' : value.state === 'RUNNING' ? lane.state ?? 'UNKNOWN' : value.state ?? 'UNKNOWN';
const total = (rows, key) => rows.length && rows.every(row => Number.isFinite(row[key])) ? rows.reduce((sum, row) => sum + row[key], 0) : null;
const badge = state => `<span class="source-badge ${state === 'LIVE' ? 'is-live' : /FAILED|ERROR/.test(state) ? 'is-failed' : ''}">${escape(state)}</span>`;
const channel = lane => lane.venue === 'okx' ? 'trades-all' : lane.venue === 'binance' ? '@trade' : 'quote';
const product = lane => lane.product === 'OPTION_BBO' ? 'Option Bid/Ask + size' : 'Individual matching trades';
function state(value, disconnected) {
  if (disconnected) return 'UNKNOWN';
  if (value.state !== 'RUNNING') return value.state ?? 'UNKNOWN';
  return value.lanes?.length === 6 && value.lanes.every(lane => lane.state === 'LIVE') && value.discovery_state === 'FRESH' ? 'LIVE' : 'ATTENTION';
}
const metric = (label, count, note) => `<div class="overview-metric"><dt>${escape(label)}</dt><dd>${escape(count)}</dd><small>${escape(note)}</small></div>`;

export function renderMarketDetailSummary(value, disconnected = false) {
  if (!configured(value)) return '';
  const lanes = value.lanes ?? [], trades = lanes.filter(l => l.product === 'MATCH_TRADE'), quotes = lanes.filter(l => l.product === 'OPTION_BBO');
  const live = lanes.filter(l => laneState(value, l, disconnected) === 'LIVE').length;
  return `<section class="source-summary" data-key="market-detail-summary" aria-label="Matching trades and option quotes">
    <div class="overview-section-heading"><h2>Matching trades & option Bid/Ask</h2><button type="button" class="text-button" data-view="sources">View source details →</button></div>
    <p>${badge(state(value, disconnected))} · ${live} / 6 lanes live · Snapshot ${time(value.observed_at_ms)}</p>
    <dl class="overview-metrics">
      ${metric('Individual matches persisted', number(total(trades, 'persisted')), 'OKX trades-all + Binance @trade · BTC / ETH perpetuals')}
      ${metric('Option Bid/Ask updates persisted', number(total(quotes, 'persisted')), 'Deribit BTC / ETH · best prices and quantities')}
      ${metric('Option contracts observed / expected', `${number(total(quotes, 'observed_instruments'))} / ${number(total(quotes, 'expected_instruments'))}`, 'Coverage on current quote connections')}
    </dl>
    <div>${lanes.map(l => `<span>${escape(l.venue)} ${escape(l.symbol)} ${badge(laneState(value, l, disconnected))}</span>`).join('')}</div>
    <p class="note">${disconnected || value.state !== 'RUNNING' ? 'Retained observations; current acquisition is not confirmed. ' : ''}Counts cover the market-detail process session. Matching events are separate from native trade totals; do not add their volumes together. Native hourly certification is separate.</p>
  </section>`;
}

export function renderMarketDetailVenue(value, venue, disconnected = false) {
  if (!configured(value)) return '';
  return (value.lanes ?? []).filter(l => l.venue === venue).map(l => `<span>${escape(l.symbol)} ${l.product === 'OPTION_BBO' ? 'Bid/Ask + size' : escape(channel(l))}: ${escape(laneState(value, l, disconnected))}</span>`).join('');
}

export function renderMarketDetail(value, disconnected = false) {
  if (!configured(value)) return '';
  return `<section class="source-summary" data-key="market-detail-sources"><h2>Matching trades & option Bid/Ask</h2>
    <p>${badge(state(value, disconnected))} · Snapshot ${time(value.observed_at_ms)}</p>
    <p class="note">BTC / ETH perpetual matching trades and Deribit option best prices and quantities. Option quotes are not guaranteed fills. Counts cover this process session; native trade totals and hourly certification are separate.</p>
    <div class="table-wrap" data-scroll-key="market-detail-lanes"><table><thead><tr><th scope="col">Venue / asset</th><th scope="col">Product / channel</th><th scope="col">Status</th><th scope="col">Received / durable</th><th scope="col">Contracts: subscribed / expected / observed</th><th scope="col">Last received (UTC)</th><th scope="col">Last durable write (UTC)</th><th scope="col">Reconnects / rejected</th></tr></thead><tbody>${(value.lanes ?? []).map(l => `<tr data-key="market-detail/${escape(l.venue)}/${escape(l.symbol)}"><th scope="row">${escape(l.venue)} ${escape(l.symbol)}</th><td>${product(l)}<br><small>${escape(channel(l))}</small></td><td>${badge(laneState(value, l, disconnected))}</td><td>${number(l.received)} / ${number(l.persisted)}</td><td>${number(l.acknowledged_instruments)} / ${number(l.expected_instruments)} / ${number(l.observed_instruments)}</td><td>${time(l.received_at)}</td><td>${time(l.durable_write_at)}</td><td>${number(l.reconnects)} / ${number(l.rejections)}</td></tr>`).join('')}</tbody></table></div>
    <p class="note">${disconnected ? 'DISCONNECTED · retained observations. ' : value.state !== 'RUNNING' ? 'Retained observations; current acquisition is not confirmed. ' : ''}Quote universe discovery: ${escape(disconnected ? 'UNKNOWN' : value.discovery_state ?? 'UNKNOWN')}. ${number(value.archive_pending)} segments awaiting archive completion. A quiet contract may not emit updates; observed contracts refer to current connections.</p>
  </section>`;
}
