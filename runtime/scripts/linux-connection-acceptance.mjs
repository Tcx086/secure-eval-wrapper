#!/usr/bin/env node
// Disposable Linux integration of immutable installed worker -> installed supervisor.
// Loader redirects the worker's ws import to a loopback-only real WebSocket client.
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

if (process.argv.length !== 4) throw new Error('usage: node linux-connection-acceptance.mjs RELEASE NEW_EVIDENCE_DIRECTORY');
const [release, output] = process.argv.slice(2).map(p => path.resolve(p));
if (output.startsWith(release + path.sep)) throw new Error('usage: node accept_connections.mjs RELEASE NEW_EVIDENCE_DIRECTORY');
await mkdir(output, { mode: 0o700 });
const load = p => import(pathToFileURL(path.join(release, p)).href);
const { Supervisor } = await load('runtime/dist/src/supervisor.js');
const { ProcessOwner } = await load('runtime/dist/src/process-owner.js');
const { WebSocketServer } = await load('workstation/node_modules/ws/wrapper.mjs');
const realWs = pathToFileURL(path.join(release, 'workstation/node_modules/ws/wrapper.mjs')).href;
const wrapper = path.join(output, 'loopback-ws.mjs'), loader = path.join(output, 'loader.mjs');
await writeFile(wrapper, `import WebSocket from ${JSON.stringify(realWs)};
export default class LoopbackSocket extends WebSocket {
 constructor() { const u=new URL(process.env.RELIABILITY_LOOPBACK_URL);
 if(u.protocol!=='ws:'||u.hostname!=='127.0.0.1') throw Error('loopback only'); super(u); }
}\n`);
await writeFile(loader, `export function resolve(s,c,n){return s==='ws'?{url:${JSON.stringify(pathToFileURL(wrapper).href)},shortCircuit:true}:n(s,c);}\n`);
const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
await once(server, 'listening');
const port = server.address().port, counts = new Map(), sockets = new Set();
server.on('connection', (socket, request) => {
 sockets.add(socket);
 const [mode, venue] = request.url.slice(1).split('/');
 const key = mode + '/' + venue, attempt = (counts.get(key) ?? 0) + 1; counts.set(key, attempt);
 let seq = 0;
 const send = value => { if (socket.readyState === 1) socket.send(JSON.stringify(value)); };
 socket.on('message', raw => {
  const request = JSON.parse(String(raw));
  if (venue === 'okx' && request.op === 'subscribe') for (const arg of request.args) send({ event: 'subscribe', arg });
  if (venue === 'deribit') send({ jsonrpc: '2.0', id: request.id, result: request.method === 'public/subscribe' ? request.params.channels : 'ok' });
 });
 const timer = setInterval(() => {
  const n = ++seq, ts = Date.now();
  if (venue === 'binance') send({ e:'aggTrade', E:ts, s:'BTCUSDT', a:n, p:'60000', q:'1', T:ts, m:false });
  if (venue === 'okx') send({ arg:{channel:'trades',instId:'BTC-USDT-SWAP'},data:[{instId:'BTC-USDT-SWAP',tradeId:String(n),px:'60000',sz:'1',side:'buy',ts:String(ts)}] });
  if (venue === 'deribit') send({ jsonrpc:'2.0',method:'subscription',params:{channel:'trades.BTC-PERPETUAL.100ms',data:[{instrument_name:'BTC-PERPETUAL',trade_id:String(n),trade_seq:n,timestamp:ts,price:60000,amount:1,direction:'buy'}]} });
 }, 50);
 const fault = setTimeout(() => {
  if (attempt !== 1) return;
  if (mode === 'remote') socket.close(4001, 'fixture remote close token=SYNTHETIC_SECRET');
  if (mode === 'transport') socket.terminate();
 }, 250);
 socket.on('close', () => { clearInterval(timer);clearTimeout(fault);sockets.delete(socket); });
});
const outcomes = [];
try {
 for (const mode of ['normal', 'remote', 'transport', 'crash']) {
  await Promise.all(['binance', 'okx', 'deribit'].map(async venue => {
   const root = path.join(output, mode+'-'+venue);await mkdir(root);
   const owner = new ProcessOwner('isolated-acceptance-'+mode+'-'+venue), spawn = owner.spawn.bind(owner);
   let spawned = 0;
   owner.spawn = (job, executable, args, options) => {
    const child = spawn(job, executable, ['--experimental-loader', loader, ...args], {
     ...options, env:{...options.env, RELIABILITY_LOOPBACK_URL:`ws://127.0.0.1:${port}/${mode}/${venue}`}
    });
    if (mode === 'crash' && ++spawned === 1) {
     const timer=setTimeout(() => { if (owner.isOwned(child.owned_pid)) owner.stopExact(child.owned_pid, 'SIGKILL'); }, 400);
     child.child.once('close',()=>clearTimeout(timer));
    }
    return child;
   };
   const config = { paths:{state_root:root,workstation_root:path.join(release,'workstation'),node_path:process.execPath},
    required_lanes:[`${venue}|perp|BTCUSDT|TRADE`], reconnect:{delays_ms:[50],max_delay_ms:50,max_restarts_per_hour:12,cooldown_ms:100,terminal_failures:3} };
   const supervisor = Object.assign(Object.create(Supervisor.prototype), { stopping:false,capturePids:new Set(),streams:new Set(),observedLanes:new Set(),
    runtimeInstanceId:'isolated-'+mode+'-'+venue,config,owner,watermarks:{all:()=>[],transportSessionInterrupted(){}} });
   const result={venue,market_type:'perp',attempts:0,exit_codes:[],events:0,connected:false,source_identity_blocked:0,normalization_rejections:0,
    subscription_acknowledgements:0,subscription_channels_sent:[],subscription_channels_acknowledged:[],subscription_errors:0,
    transport_interruptions:0,connection_errors:0,stop_reasons:[],terminal_state:'DEGRADED',session_reports:[]};
   let facts=0;
   try {
    await supervisor.runWorker(result,'isolated-acceptance',Date.now()+4000,()=>{facts++},()=>{});
    const text=await readFile(path.join(root,'producer-diagnostics',`${venue}-perp.jsonl`),'utf8');
    const records=text.trim().split('\n').map(JSON.parse), kinds=records.map(r=>r.event_type);
    assert(facts>0, `${venue}: actual installed worker normalized no fixture facts`);
    for(const kind of ['PRODUCER_STARTED','WS_CONNECT_ATTEMPT','WS_OPEN','WS_FIRST_FACT','WS_LOCAL_CLOSE_REQUEST','WS_CLOSE','PRODUCER_EXIT','WS_WORKER_EXIT']) assert(kinds.includes(kind),`${mode}/${venue}: missing ${kind}`);
    assert(!text.includes('SYNTHETIC_SECRET'));
    assert(records.every(r=>r.runtime_instance_id===supervisor.runtimeInstanceId));
    assert(records.every((r,i)=>i===0||r.monotonic_ms>=records[i-1].monotonic_ms));
    const closes=records.filter(r=>r.event_type==='WS_CLOSE');
    if(mode==='remote') assert(closes.some(r=>r.close_code===4001&&r.disconnect_origin==='REMOTE_CLOSE_FRAME'&&r.root_cause==='UNKNOWN'));
    if(mode==='transport') assert(closes.some(r=>r.close_code===1006&&r.disconnect_origin==='UNKNOWN'&&r.root_cause==='UNKNOWN'));
    if(mode==='crash') assert(records.some(r=>r.event_type==='PRODUCER_EXIT'&&r.signal==='SIGKILL'&&r.disconnect_origin==='WORKER_FAILURE'));
    if(mode==='remote'||mode==='transport') {
     assert(kinds.includes('WS_RECONNECT_ATTEMPT'));
     assert(new Set(records.filter(r=>r.event_type==='WS_OPEN').map(r=>r.connection_id)).size>=2);
    }
    assert.deepEqual(owner.ownedPids(),[]);
    outcomes.push({mode,venue,result:'PASS',normalized_fixture_facts:facts,events:records.length,connections:counts.get(mode+'/'+venue),worker_attempts:result.attempts,
     coverage_result:result.coverage.result,classification:'SYNTHETIC_LOOPBACK_ONLY',journal_bytes:Buffer.byteLength(text)});
   } finally { owner.stopAllOwned(); }
  }));
 }
} finally {
 for(const socket of sockets) socket.terminate();
 await new Promise(resolve=>server.close(resolve));
 await writeFile(path.join(output,'summary.json'),JSON.stringify(outcomes,null,2)+'\n');
}
console.log(JSON.stringify(outcomes,null,2));
