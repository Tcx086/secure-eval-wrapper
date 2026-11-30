import test from 'node:test';
import assert from 'node:assert/strict';
import { supplementaryProjection } from '../lib/supplementary-derivatives.mjs';
import { renderCollector } from '../public/collector-app.js';

test('eight supplementary lanes distinguish receive, landing, stale and stopped evidence',()=>{
  const now=1792645000000;
  const snapshot={schema_version:'supplementary-derivatives-status-v1',state:'RUNNING',observed_at_ms:now,
    sources:{'binance-funding':{state:'LIVE',instrument_freshness:{BTCUSDT:now-1000},instrument_updates:{BTCUSDT:5},
      landed_instruments:{BTCUSDT:{rows:3,durable_write_time:now-500}}}}};
  const projected=supplementaryProjection(snapshot,now,true);
  assert.equal(projected.lanes.length,8);
  const lane=projected.lanes.find(l=>l.venue==='binance'&&l.symbol==='BTCUSDT'&&l.stream==='FUNDING');
  assert.equal(lane.state,'LIVE');assert.equal(lane.received,5);assert.equal(lane.persisted,3);
  assert.equal(projected.native_certification_authority,false);assert.equal(projected.settled_funding_collected,false);
  assert.equal(supplementaryProjection(snapshot,now+60000,true).lanes[1].state,'STALE');
  assert.ok(supplementaryProjection({...snapshot,state:'STOPPED'},now,true).lanes.every(l=>l.state==='STOPPED'));
  const m={captured_at:new Date(now).toISOString(),supplementary_derivatives:projected};
  const html=renderCollector(m,{view:'sources'});
  assert.match(html,/Supplementary perpetual OI &amp; funding|Supplementary perpetual OI & funding/);
  assert.match(html,/not a settled payment/);
  assert.ok(!renderCollector(m,{view:'sources',disconnected:true}).includes('source-badge is-live'));
});
test('prepared missing snapshot never claims collecting or zero persisted',()=>{
  const x=supplementaryProjection(null,1792645000000,true);
  assert.equal(x.state,'NOT_STARTED');assert.ok(x.lanes.every(l=>l.persisted===null&&l.state==='NOT_STARTED'));
});
