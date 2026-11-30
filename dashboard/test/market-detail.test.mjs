import test from 'node:test';
import assert from 'node:assert/strict';
import { marketDetailProjection } from '../lib/market-detail.mjs';
import { renderMarketDetail } from '../public/market-detail.js';

test('market detail never projects a stale/stopped/disconnected capture as live',()=>{
  const v={schema_version:'factory-market-detail-status-v1',observed_at_ms:1000,state:'RUNNING',lanes:Array.from({length:6},()=>({venue:'deribit',symbol:'BTC',product:'OPTION_BBO',state:'LIVE',persisted:2,received:3}))};
  assert.equal(marketDetailProjection(v,2000).lanes[0].state,'LIVE');
  assert.equal(marketDetailProjection(v,17000).lanes[0].state,'STALE');
  assert.equal(marketDetailProjection({...v,state:'STOPPED'},2000).lanes[0].state,'STOPPED');
  assert.equal(marketDetailProjection(v,999).state,'STALE');
  const html=renderMarketDetail(marketDetailProjection(v,2000),true);assert.match(html,/DISCONNECTED/);assert.doesNotMatch(html,/>LIVE</);assert.match(html,/not guaranteed fills/);
});

import { renderMarketDetailSummary } from '../public/market-detail.js';
import { renderCollector, overviewValues } from '../public/collector-app.js';
const detailFixture = () => ({state:'RUNNING', discovery_state:'FRESH', observed_at_ms:1700000000000, archive_pending:0,
  lanes:['okx','binance','deribit'].flatMap(venue=>['BTC','ETH'].map(symbol=>({venue,symbol,product:venue==='deribit'?'OPTION_BBO':'MATCH_TRADE',state:'LIVE',
    received:12,persisted:10,expected_instruments:venue==='deribit'?20:1,observed_instruments:venue==='deribit'?19:1,acknowledged_instruments:venue==='deribit'?20:1,
    received_at:1700000000000,durable_write_at:1700000000100,reconnects:0,rejections:0})))});

test('future discovery is not fresh and unrepresentable status clocks are unavailable',()=>{
  const value={...detailFixture(),schema_version:'factory-market-detail-status-v1',discovery_at_ms:1700000001000};
  assert.equal(marketDetailProjection(value,1700000000000).discovery_state,'STALE');
  assert.equal(marketDetailProjection({...value,observed_at_ms:1e100},1700000000000).state,'UNAVAILABLE');
});

test('invalid retained timestamps cannot crash the detail dashboard',()=>{
  const value=detailFixture();
  value.observed_at_ms=1e100;
  value.lanes[0].received_at=1e100;
  assert.doesNotThrow(()=>renderMarketDetail(value));
  assert.doesNotThrow(()=>renderMarketDetailSummary(value));
});

test('Overview and Sources expose matching trades and BBO without changing native totals',()=>{
  const model={market_detail:detailFixture(),trade_lanes:[{persisted:7}],source_lanes:[]};
  assert.equal(overviewValues(model).trades,7);
  const overview=renderCollector(model), sources=renderCollector(model,{view:'sources'});
  assert.match(overview,/Individual matches persisted<\/dt><dd>40<\/dd>/);
  assert.match(overview,/Option Bid\/Ask updates persisted<\/dt><dd>20<\/dd>/);
  assert.match(overview,/38 \/ 40/);
  assert.match(overview,/6 \/ 6 lanes live/);
  assert.match(overview,/BTC trades-all: LIVE/);
  assert.match(overview,/ETH Bid\/Ask \+ size: LIVE/);
  assert.ok(overview.indexOf('data-key="market-detail-summary"') < overview.indexOf('class="hourly-certification"'));
  assert.ok(sources.indexOf('data-key="market-detail-sources"') < sources.indexOf('class="source-groups"'));
  assert.equal((sources.match(/data-key="market-detail\//g)||[]).length,6);
  assert.match(sources,/Last durable write \(UTC\)/);
  assert.match(sources,/@trade/);
});

test('summary preserves unknown and stale observations instead of displaying live health',()=>{
  const value=detailFixture();
  for(const [state,disconnected] of [['STALE',false],['STOPPED',false],['RUNNING',true],['UNAVAILABLE',false]]){
    const html=renderMarketDetailSummary({...value,state},disconnected);
    assert.doesNotMatch(html,/is-live|>LIVE<|6 \/ 6 lanes live/);
    assert.match(html,/Retained observations/);
  }
  value.lanes[0].persisted=null;
  assert.match(renderMarketDetailSummary(value),/Individual matches persisted<\/dt><dd>—<\/dd>/);
  assert.equal(renderMarketDetailSummary({state:'NOT_CONFIGURED'}),'');
  assert.match(renderMarketDetailSummary({...detailFixture(),discovery_state:'ERROR'}),/>ATTENTION</);
});
