import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import {ENDPOINTS, normalizeTrade, optionMetadata, normalizeQuote} from '../runtime/market-detail/normalize.mjs';
const {values}=parseArgs({options:{'allow-network':{type:'boolean'},output:{type:'string'},help:{type:'boolean'}}});
if(values.help){console.log('Read-only public data smoke: node examples/market_detail_smoke.mjs --allow-network --output ../public-smoke.json');process.exit(0);}
if(!values['allow-network']||!values.output)throw Error('Explicit --allow-network and new external --output file required');
const output=path.resolve(values.output), root=fileURLToPath(new URL('..',import.meta.url));
const relative=path.relative(root,output);
if(!relative||(!relative.startsWith('..'+path.sep)&&relative!=='..'&&!path.isAbsolute(relative)))throw Error('Output must be outside the source checkout');
if(fs.existsSync(output))throw Error('Output already exists');
async function probe(venue, subscription, normalize) {
  return new Promise(resolve=>{
    const started=Date.now(), result={venue, endpoint:ENDPOINTS[venue], opened:false, messages:0, normalized_records:0, errors:[], sequence_continuity_proven:false};
    let finished=false;
    const socket=new WebSocket(ENDPOINTS[venue]);
    const done=()=>{if(finished)return;finished=true;clearTimeout(timer);socket.close();result.duration_ms=Date.now()-started;resolve(result);};
    const timer=setTimeout(done,20000);
    socket.onopen=()=>{result.opened=true;socket.send(JSON.stringify(subscription));};
    socket.onerror=e=>{result.errors.push(String(e.message??e.type));done();};
    socket.onmessage=e=>{result.messages++;try{const value=JSON.parse(String(e.data));if(value.error||value.event==='error')result.errors.push(JSON.stringify(value.error??value));result.normalized_records+=normalize(value).length;if(result.normalized_records>=5)done();}catch(error){result.errors.push(String(error));done();}};
  });
}
const started_at=new Date().toISOString();
const pending=[
 probe('okx',{op:'subscribe',args:[{channel:'trades-all',instId:'BTC-USDT-SWAP'}]},x=>x.data?normalizeTrade('okx',x):[]),
 probe('binance',{method:'SUBSCRIBE',params:['btcusdt@trade'],id:1},x=>(x.data??x).e==='trade'?normalizeTrade('binance',x):[]),
 (async()=>{try{const response=await fetch('https://www.deribit.com/api/v2/public/get_instruments?currency=BTC&kind=option&expired=false',{signal:AbortSignal.timeout(10000)});if(!response.ok)throw Error('HTTP '+response.status);const data=await response.json();const d=data.result.find(x=>x.is_active&&x.kind==='option');const metadata=optionMetadata(d);return probe('deribit',{jsonrpc:'2.0',id:1,method:'public/subscribe',params:{channels:['quote.'+metadata.instrument_id]}},x=>x.params?.channel?.startsWith('quote.')?[normalizeQuote(x,metadata)]:[]);}catch(error){return {venue:'deribit',errors:[String(error)],normalized_records:0};}})()
];
const results=await Promise.all(pending);
const report={started_at,finished_at:new Date().toISOString(),scope:'Read-only public WebSocket connectivity and normalization; no durable collector or qualification',results};
fs.writeFileSync(output,JSON.stringify(report,null,2)+'\n',{flag:'wx'});
console.log(JSON.stringify(report,null,2));
process.exit(results.every(r=>r.opened&&r.normalized_records>0&&r.errors.length===0)?0:1);
