import test from 'node:test';
import assert from 'node:assert/strict';
import { createRollingHistory, rollingCapacity } from '../lib/model.mjs';

const START = Date.parse('2026-08-15T12:00:00.000Z');
const at = seconds => START + seconds * 1000;

function sample(history, seconds, events, rows, queue, options = {}) {
  return rollingCapacity(history, {
    timestamp: new Date(at(seconds)).toISOString(),
    events_received: events,
    rows_landed: rows,
    queue_depth: queue,
    last_landing_time: options.last_landing_time
  }, options.run_key ?? 'run-a', options.now ?? at(seconds));
}

test('stable capacity has positive margin and a draining queue', () => {
  const history = createRollingHistory();
  sample(history, 0, 0, 0, 600);
  sample(history, 240, 2400, 4800, 120);
  const capacity = sample(history, 300, 3000, 6000, 0);
  assert.equal(capacity.one_minute.ingestion_per_s, 10);
  assert.equal(capacity.one_minute.landing_per_s, 20);
  assert.equal(capacity.five_minutes.service_margin_per_s, 10);
  assert.equal(capacity.five_minutes.queue_slope_per_s, -2);
  assert.equal(capacity.state, 'CAPACITY_OK');
});

test('sustained deficit reports backlog growth', () => {
  const history = createRollingHistory();
  sample(history, 0, 0, 0, 0);
  sample(history, 240, 4800, 2400, 2400);
  const capacity = sample(history, 300, 6000, 3000, 3000);
  assert.equal(capacity.five_minutes.service_margin_per_s, -10);
  assert.equal(capacity.five_minutes.backlog_growth_per_s, 10);
  assert.equal(capacity.five_minutes.queue_slope_per_s, 10);
  assert.equal(capacity.state, 'BACKLOG_GROWING');
});

test('burst warning clears after five minutes of recovery', () => {
  const history = createRollingHistory();
  sample(history, 0, 0, 0, 0);
  sample(history, 240, 4800, 2400, 2400);
  assert.equal(sample(history, 300, 6000, 3000, 3000).state, 'BACKLOG_GROWING');
  sample(history, 540, 8400, 7800, 600);
  const recovered = sample(history, 600, 9000, 9000, 0);
  assert.equal(recovered.five_minutes.service_margin_per_s, 10);
  assert.equal(recovered.five_minutes.queue_slope_per_s, -10);
  assert.equal(recovered.state, 'CAPACITY_OK');
});

test('one or two initial samples remain truthful', () => {
  const history = createRollingHistory();
  assert.equal(sample(history, 0, 0, 0, 0).state, 'WARMING_UP');
  const second = sample(history, 30, 300, 300, 0);
  assert.equal(second.one_minute.state, 'WARMING_UP');
  assert.equal(second.five_minutes.ingestion_per_s, null);
});

test('irregular intervals use snapshot timestamps', () => {
  const history = createRollingHistory();
  sample(history, 20, 100, 50, 20);
  const capacity = sample(history, 350, 3400, 1700, 350);
  assert.equal(capacity.five_minutes.ingestion_per_s, 10);
  assert.equal(capacity.five_minutes.landing_per_s, 5);
  assert.equal(capacity.five_minutes.queue_slope_per_s, 1);
});

test('counter reset and run replacement reset history', () => {
  const history = createRollingHistory();
  sample(history, 0, 1000, 900, 100);
  sample(history, 300, 4000, 3900, 100);
  assert.equal(sample(history, 330, 10, 5, 5).state, 'WARMING_UP');
  sample(history, 630, 3010, 3005, 5);
  assert.equal(sample(history, 660, 4000, 4000, 0, { run_key: 'run-b' }).state, 'WARMING_UP');
});

test('landing age is derived from current time', () => {
  const history = createRollingHistory();
  const now = at(300);
  const capacity = sample(history, 300, 1, 1, 0, {
    now,
    last_landing_time: new Date(now - 134_000).toISOString()
  });
  assert.equal(capacity.last_landing_age_ms, 134_000);
});

test('rolling history remains bounded', () => {
  const history = createRollingHistory();
  for (let index = 0; index < 40; index += 1) sample(history, index * 30, index, index, 0);
  assert.equal(history.samples.length, 32);
});
