import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { gunzipSync } from 'node:zlib';
import { normalizeTrade, normalizeQuote, optionMetadata } from './normalize.mjs';
import { DetailStore, digest } from './store.mjs';
import { Feed } from './collector.mjs';

const instrument={kind:'option',base_currency:'BTC',quote_currency:'BTC',settlement_currency:'BTC',instrument_name:'BTC-13NOV26-74000-P',option_type:'put',strike:74000,contract_size:1,expiration_timestamp:1794556800000,creation_timestamp:1794000000000,tick_size:0.0001,min_trade_amount:0.1};
const quote={params:{channel:'quote.'+instrument.instrument_name,data:{instrument_name:instrument.instrument_name,timestamp:1794257284839,best_bid_price:0.0105,best_bid_amount:171.2,best_ask_price:0.0115,best_ask_amount:6.6}}};
test('matching events keep exchange identity, native quantity units and taker side',()=>{
  for(const underlying of ['BTC','ETH']){
    const okx={arg:{channel:'trades-all',instId:underlying+'-USDT-SWAP'},data:[{instId:underlying+'-USDT-SWAP',tradeId:'9007199254740993',ts:'1794257284839',px:'74803.001',sz:'0.10',side:'buy',source:'0'}]};
    const a=normalizeTrade('okx',okx)[0];assert.equal(a.trade_id,'9007199254740993');assert.equal(a.exchange_sequence,null);assert.equal(a.amount,'0.10');assert.equal(a.amount_unit,'CONTRACT');
    assert.throws(()=>normalizeTrade('okx',{...okx,arg:{...okx.arg,channel:'trades'}}));
    const b=normalizeTrade('binance',{e:'trade',s:underlying+'USDT',t:8250760963,E:1794257284839,T:1794257284838,p:'74803.00',q:'0.155',m:true,st:1})[0];
    assert.equal(b.taker_side,'sell');assert.equal(b.amount_unit,'BASE_CURRENCY');
    assert.throws(()=>normalizeTrade('binance',{e:'aggTrade'}));
  }
});
test('option metadata rejects nonfinite strike and contract size',()=>{
  for(const field of ['strike','contract_size'])assert.throws(()=>optionMetadata({...instrument,[field]:Infinity}));
  for(const field of ['expiration_timestamp','creation_timestamp'])assert.throws(()=>optionMetadata({...instrument,[field]:true}));
});
test('BBO includes metadata and keeps empty, missing and crossed quotes explicitly',()=>{
  const m=optionMetadata(instrument),q=normalizeQuote(quote,m);assert.equal(q.bid_price,'0.0105');assert.equal(q.ask_amount,'6.6');assert.equal(q.price_currency,'BTC');assert.deepEqual(q.quality_flags,[]);
  const changed=data=>normalizeQuote({params:{...quote.params,data:{...quote.params.data,...data}}},m);
  assert.ok(changed({best_bid_price:0}).quality_flags.includes('NO_BID'));
  assert.ok(changed({best_ask_amount:null}).quality_flags.includes('NO_ASK'));
  assert.ok(changed({best_bid_price:0.02}).quality_flags.includes('CROSSED'));
  assert.throws(()=>changed({best_bid_price:NaN}));
  assert.throws(()=>changed({timestamp:true}));
});
test('Binance zero-size X=NA wire events are not counted as matching executions',()=>{
  assert.deepEqual(normalizeTrade('binance',{e:'trade',s:'BTCUSDT',t:8250769954,E:1794258341494,T:1794258341494,p:'0',q:'0',X:'NA',m:false,st:1}),[]);
});
test('durable counts follow fsync, gzip receipt matches bytes, and restart seals valid prefixes',{skip:process.platform==='win32'?'POSIX directory fsync required':false},async()=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'detail-store-'));
  try{
    const s=new DetailStore(root,{minimum_free_bytes:1});s.append('DATA',{records:[{price:'1.2'}]},'okx-BTC');assert.equal(s.durable['okx-BTC'],undefined);
    s.sync();assert.equal(s.durable['okx-BTC'],1);await s.close();
    const day=fs.readdirSync(path.join(root,'archive'))[0],dir=path.join(root,'archive',day),file=fs.readdirSync(dir).find(n=>n.endsWith('.gz'));
    const meta=JSON.parse(fs.readFileSync(path.join(dir,file+'.manifest.json')));assert.equal(meta.sha256,await digest(path.join(dir,file)));assert.equal(meta.rows,1);assert.equal(JSON.parse(gunzipSync(fs.readFileSync(path.join(dir,file)))).records[0].price,'1.2');
    const orphan=path.join(root,'staging','1794257284839-crash-0.open');fs.writeFileSync(orphan,JSON.stringify({schema_version:'factory-market-detail-v1',records:[]})+'\n{"partial":');
    const recovered=new DetailStore(root,{minimum_free_bytes:1});await recovered.recover();assert.ok(fs.existsSync(orphan+'.tail'));assert.equal(fs.readdirSync(path.join(root,'staging')).filter(n=>n.endsWith('.open')).length,0);
  }finally{fs.rmSync(root,{recursive:true,force:true});}
});
test('Windows refuses capture before weakening directory durability',{skip:process.platform!=='win32'},()=>{
  assert.throws(()=>new DetailStore(path.join(os.tmpdir(),'unsupported-detail')),/DURABLE_DIRECTORY_SYNC_UNSUPPORTED/);
});

test('archive parent durability failure retains the sealed source',{skip:process.platform==='win32'?'POSIX directory fsync required':false},async(t)=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'detail-parent-'));
  try{
    const s=new DetailStore(root,{minimum_free_bytes:1});
    s.append('DATA',{records:[{price:'1.2'}]},'okx-BTC');
    const parent=fs.statSync(path.join(root,'archive')),sync=fs.fsyncSync;
    t.mock.method(fs,'fsyncSync',fd=>{
      const stat=fs.fstatSync(fd);
      if(stat.dev===parent.dev&&stat.ino===parent.ino)throw Error('ARCHIVE_PARENT_SYNC_FAILED');
      return sync(fd);
    });
    await assert.rejects(s.close(),/ARCHIVE_PARENT_SYNC_FAILED/);
    assert.equal(fs.readdirSync(path.join(root,'staging')).filter(n=>n.endsWith('.jsonl')).length,1);
  }finally{t.mock.restoreAll();fs.rmSync(root,{recursive:true,force:true});}
});
test('reconnect invalidates BBO observations and requires a fresh full ACK; heartbeat uses public/test',()=>{
  const events=[],sent=[];const socket={readyState:1,send:x=>sent.push(JSON.parse(x)),close(){}};
  const owner={socketFactory:()=>socket,random:()=>0,store:{append:(...x)=>events.push(x)},metadata:new Map([[instrument.instrument_name,optionMetadata(instrument)]]),lastReceived:{},fail:e=>{throw e;}};
  const f=new Feed(owner,'deribit-BTC-0','deribit',[instrument.instrument_name]);f.connect();socket.onopen();
  const sub=sent.find(x=>x.method==='public/subscribe');f.message(JSON.stringify({id:sub.id,result:sub.params.channels}));assert.equal(f.state,'LIVE');
  f.message(JSON.stringify(quote));assert.equal(f.observed.size,1);
  f.message(JSON.stringify({method:'heartbeat',params:{type:'test_request'}}));assert.equal(sent.at(-1).method,'public/test');
  const old=f.epoch;f.disconnect('TEST_GAP');assert.equal(f.observed.size,0);f.connect();assert.notEqual(old,f.epoch);socket.onopen();
  const next=sent.filter(x=>x.method==='public/subscribe').at(-1);f.message(JSON.stringify({id:next.id,result:[]}));assert.equal(f.state,'RECONNECTING');assert.ok(events.some(x=>x[1].event==='DISCONNECT'));
});
