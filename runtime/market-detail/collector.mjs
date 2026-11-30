import fs from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { DetailStore, atomicJSON } from './store.mjs';
import { ENDPOINTS, SYMBOLS, normalizeTrade, normalizeQuote, optionMetadata } from './normalize.mjs';

export class Feed {
  constructor(owner,id,venue,names=[],lifecycle=false){
    Object.assign(this,{owner,id,venue,names:new Set(names),lifecycle});this.stopped=false;this.attempt=0;this.next=0;this.pending=new Map();this.observed=new Set();
    this.state='STARTING';this.reconnects=0;this.rejections=0;this.nonExecutions=0;this.lastData=null;this.acknowledged=new Set();this.requestId=0;
  }
  event(event,extra={}){this.owner.store.append('CONTROL',{received_time_ms:Date.now(),feed_id:this.id,connection_id:this.epoch,event,...extra});}
  connect(){
    if(this.stopped)return;this.epoch=randomUUID();this.opened=Date.now();this.lastTransport=this.opened;this.lastPing=this.opened;
    this.acknowledged.clear();this.observed.clear();this.pending.clear();this.state='CONNECTING';
    this.event('CONNECT',{endpoint:ENDPOINTS[this.venue],coverage:'UNKNOWN_UNTIL_OBSERVATION'});
    const ws=this.owner.socketFactory(ENDPOINTS[this.venue]);this.ws=ws;
    ws.onopen=()=>{if(this.ws!==ws||this.stopped)return;this.state='SUBSCRIBING';
      if(this.venue==='deribit'){
        this.send({jsonrpc:'2.0',id:++this.requestId,method:'public/set_heartbeat',params:{interval:10}});
        this.subscribe([...this.names].map(n=>'quote.'+n));
        if(this.lifecycle)this.subscribe(SYMBOLS.map(s=>'instrument.state.option.'+s));
      } else if(this.venue==='okx')this.send({op:'subscribe',args:SYMBOLS.map(s=>({channel:'trades-all',instId:s+'-USDT-SWAP'}))});
      else this.send({method:'SUBSCRIBE',params:SYMBOLS.map(s=>s.toLowerCase()+'usdt@trade'),id:++this.requestId});
    };
    ws.onmessage=e=>{if(this.ws!==ws||this.stopped)return;try{this.message(String(e.data));}catch(error){this.owner.fail(error);}};
    ws.onerror=()=>{if(this.ws===ws)this.disconnect('TRANSPORT_ERROR');};
    ws.onclose=e=>{if(this.ws===ws)this.disconnect('TRANSPORT_CLOSED:'+e.code);};
  }
  send(x){this.ws.send(JSON.stringify(x));}
  subscribe(channels){if(!channels.length)return;const id=++this.requestId;this.pending.set(id,channels);this.send({jsonrpc:'2.0',id,method:'public/subscribe',params:{channels}});}
  update(names){
    const wanted=new Set(names),removed=[...this.names].filter(n=>!wanted.has(n)),added=[...wanted].filter(n=>!this.names.has(n));this.names=wanted;
    for(const n of removed){this.observed.delete(n);this.acknowledged.delete('quote.'+n);}
    if(this.ws?.readyState===1){if(removed.length)this.send({jsonrpc:'2.0',id:++this.requestId,method:'public/unsubscribe',params:{channels:removed.map(n=>'quote.'+n)}});this.subscribe(added.map(n=>'quote.'+n));}
  }
  message(raw){
    const received=Date.now(),mono=process.hrtime.bigint().toString();this.lastTransport=received;
    if(Buffer.byteLength(raw)>4*1024**2)throw Error('TRANSPORT_PAYLOAD_TOO_LARGE');
    if(raw==='pong'){this.event('PONG');return;}
    let x;try{x=JSON.parse(raw);}catch{this.rejections++;this.event('MALFORMED_JSON',{raw});this.disconnect('MALFORMED_JSON');return;}
    let records=[],lane=null;
    try{
      if(this.venue==='deribit'&&x.params?.channel?.startsWith('quote.')){
        const name=x.params.data?.instrument_name;
        if(!this.names.has(name))throw Error('UNREQUESTED_INSTRUMENT');
        records=[normalizeQuote(x,this.owner.metadata.get(name))];this.observed.add(name);lane='deribit-'+records[0].underlying;
      }else if(this.venue==='okx'&&x.data){records=normalizeTrade('okx',x);lane='okx-'+records[0]?.underlying;}
      else if(this.venue==='binance'&&(x.data??x).e==='trade'){records=normalizeTrade('binance',x);if(records.length)lane='binance-'+records[0].underlying;else this.nonExecutions++;}
    }catch(e){this.rejections++;this.event('NORMALIZATION_REJECTED',{raw,error:e.message});this.disconnect('NORMALIZATION_REJECTED');return;}
    this.owner.store.append(records.length?'DATA':'TRANSPORT',{feed_id:this.id,connection_id:this.epoch,received_time_ms:received,
      received_monotonic_ns:mono,endpoint:ENDPOINTS[this.venue],raw,records},records.length?lane:null);
    if(records.length){this.lastData=received;this.attempt=0;this.owner.lastReceived[lane]=received;}
    if(x.error||x.event==='error'){this.disconnect('SUBSCRIPTION_ERROR:'+JSON.stringify(x.error??x));return;}
    if(this.venue==='deribit'){
      if(x.method==='heartbeat'&&x.params?.type==='test_request')this.send({jsonrpc:'2.0',id:++this.requestId,method:'public/test',params:{}});
      if(this.pending.has(x.id)){
        const expected=this.pending.get(x.id);if(!Array.isArray(x.result)||expected.some(c=>!x.result.includes(c))){this.disconnect('INCOMPLETE_SUBSCRIPTION_ACK');return;}
        for(const c of x.result)this.acknowledged.add(c);this.pending.delete(x.id);
      }
      if(x.params?.channel?.startsWith('instrument.state.'))this.owner.refreshRequested=true;
      if([...this.names].every(n=>this.acknowledged.has('quote.'+n)))this.state='LIVE';
    }else if(this.venue==='okx'&&x.event==='subscribe'){
      if(x.arg?.channel==='trades-all')this.acknowledged.add(x.arg.instId);
      if(SYMBOLS.every(s=>this.acknowledged.has(s+'-USDT-SWAP')))this.state='LIVE';
    }else if(this.venue==='binance'&&x.id&&x.result===null)this.state='LIVE';
  }
  disconnect(reason){
    const ws=this.ws;if(!ws)return;this.ws=null;this.state='RECONNECTING';this.lastError=reason;if(reason!=='SERVICE_STOP')this.reconnects++;
    this.event('DISCONNECT',{reason,coverage:'GAP_OR_UNKNOWN',last_received_time_ms:this.lastData});
    this.acknowledged.clear();this.observed.clear();this.pending.clear();
    this.next=Date.now()+Math.min(60000,1000*2**Math.min(this.attempt++,6))+Math.floor(this.owner.random()*500);
    try{ws.close();}catch{}
  }
  tick(now){
    if(this.stopped)return;
    if(!this.ws){if(now>=this.next)this.connect();return;}
    if(now-this.lastTransport>45000||(this.state!=='LIVE'&&now-this.opened>30000)){this.disconnect('TRANSPORT_OR_ACK_TIMEOUT');return;}
    if(this.venue==='okx'&&this.ws.readyState===1&&now-this.lastPing>15000){this.ws.send('ping');this.lastPing=now;}
    if(this.venue==='binance'&&now-this.opened>23*3600000)this.disconnect('PLANNED_24H_RENEWAL');
  }
  stop(){this.stopped=true;this.disconnect('SERVICE_STOP');this.state='STOPPED';}
  snapshot(){return {id:this.id,venue:this.venue,state:this.state,connection_id:this.epoch,expected:this.names.size,
    acknowledged:[...this.names].filter(n=>this.acknowledged.has('quote.'+n)).length,observed:this.observed.size,
      reconnects:this.reconnects,rejections:this.rejections,non_execution_events:this.nonExecutions,last_transport_ms:this.lastTransport,last_data_ms:this.lastData,last_error:this.lastError??null};}
}

export class Collector {
  constructor(config,{socketFactory=url=>new WebSocket(url),fetcher=fetch,random=Math.random}={}){
    Object.assign(this,{config,socketFactory,fetcher,random});this.store=new DetailStore(config.root,config);this.metadata=new Map();this.feeds=[];this.lastReceived={};this.refreshRequested=false;this.failed=null;this.stopping=false;
  }
  async json(url){const response=await this.fetcher(url,{signal:AbortSignal.timeout(15000)});if(!response.ok)throw Error('METADATA_HTTP_'+response.status);const x=await response.json();if(x.error)throw Error('METADATA_API_ERROR');return x;}
  async discover(){
    const next=new Map();
    for(const currency of SYMBOLS){
      const x=await this.json(`https://www.deribit.com/api/v2/public/get_instruments?currency=${currency}&kind=option&expired=false`);
      if(!Array.isArray(x.result)||!x.result.length)throw Error('EMPTY_INSTRUMENT_UNIVERSE');
      this.store.append('METADATA',{received_time_ms:Date.now(),venue:'deribit',currency,raw_response:x});
      for(const d of x.result){if(d.is_active&&d.expiration_timestamp>Date.now()){const m=optionMetadata(d);next.set(m.instrument_id,m);}}
    }
    if(next.size>4000||!SYMBOLS.every(s=>[...next.values()].some(m=>m.underlying===s)))throw Error('INVALID_INSTRUMENT_UNIVERSE');
    this.metadata=next;
    // Stable assignment prevents a newly listed strike from restarting all feeds.
    const assigned=new Set();
    for(const f of this.feeds.filter(f=>f.venue==='deribit')){const names=[...f.names].filter(n=>next.has(n));f.update(names);names.forEach(n=>assigned.add(n));}
    for(const currency of SYMBOLS){
      let additions=[...next.values()].filter(m=>m.underlying===currency&&!assigned.has(m.instrument_id)).map(m=>m.instrument_id).sort();
      for(const f of this.feeds.filter(f=>f.id.startsWith('deribit-'+currency))){const take=additions.splice(0,200-f.names.size);if(take.length)f.update([...f.names,...take]);}
      while(additions.length){const index=this.feeds.filter(f=>f.id.startsWith('deribit-'+currency)).length;
        this.feeds.push(new Feed(this,`deribit-${currency}-${index}`,'deribit',additions.splice(0,200),currency==='BTC'&&index===0));}
    }
    this.discoveryAt=Date.now();this.discoveryError=null;
  }
  fail(error){this.failed=String(error?.stack??error);this.stopping=true;}
  snapshot(){
    const now=Date.now(),feeds=this.feeds.map(f=>f.snapshot());
    return {schema_version:'factory-market-detail-status-v1',session_id:this.store.session,observed_at_ms:now,
      state:this.stopping?(this.failed?'FAILED':'STOPPED'):'RUNNING',error:this.failed,
      native_certification_authority:false,discovery_at_ms:this.discoveryAt??null,discovery_error:this.discoveryError??null,
      feeds,archive_pending:this.store.pending.size,archive_rows_this_process:this.store.archivedRows,rss_bytes:process.memoryUsage().rss,
      lanes:['okx','binance','deribit'].flatMap(venue=>SYMBOLS.map(symbol=>{
        const id=venue+'-'+symbol,related=feeds.filter(f=>venue==='deribit'?f.id.startsWith(id+'-'):f.venue===venue);
        const expected=venue==='deribit'?[...this.metadata.values()].filter(m=>m.underlying===symbol).length:1;
        const received=this.store.received[id]??0,durable=this.store.durable[id]??0;
        const live=related.length&&related.every(f=>f.state==='LIVE');
        return {venue,symbol,product:venue==='deribit'?'OPTION_BBO':'MATCH_TRADE',state:this.stopping?'STOPPED':!live?'CONNECTING':!received?'AWAITING_DATA':now-(this.lastReceived[id]??0)>180000?'NO_RECENT_EVENTS':'LIVE',
          received,persisted:durable,received_at:this.lastReceived[id]??null,durable_write_at:this.store.durableTimes[id]??null,
          expected_instruments:expected,observed_instruments:venue==='deribit'?related.reduce((n,f)=>n+f.observed,0):(received?1:0),
          acknowledged_instruments:venue==='deribit'?related.reduce((n,f)=>n+f.acknowledged,0):(live?1:0),
          reconnects:related.reduce((n,f)=>n+f.reconnects,0),rejections:related.reduce((n,f)=>n+f.rejections,0)};
      }))};
  }
  async run(){
    await this.store.recover();this.store.append('CONTROL',{event:'SESSION_START',received_time_ms:Date.now(),coverage:'UNKNOWN_UNTIL_OBSERVATION'});
    this.feeds.push(new Feed(this,'okx-trades-all','okx'),new Feed(this,'binance-trade','binance'));
    const stop=()=>{this.stopping=true;};process.once('SIGTERM',stop);process.once('SIGINT',stop);
    const start=Date.now();let nextSync=0,nextDiscovery=0,discoveryTask=null;
    try{
      while(!this.stopping){
        const now=Date.now();
        if(this.config.max_runtime_ms&&now-start>=this.config.max_runtime_ms)break;
        if((now>=nextDiscovery||this.refreshRequested&&now-(this.lastDiscoveryAttempt??0)>=10000)&&!discoveryTask){
          this.lastDiscoveryAttempt=now;
          this.refreshRequested=false;nextDiscovery=now+300000;
          discoveryTask=this.discover().catch(e=>{this.discoveryError=String(e);nextDiscovery=Date.now()+30000;}).finally(()=>{discoveryTask=null;});
        }
        for(const feed of this.feeds)feed.tick(now);
        if(now>=nextSync){this.store.sync();atomicJSON(path.join(this.config.root,'status.json'),this.snapshot());nextSync=now+1000;}
        await new Promise(resolve=>setTimeout(resolve,50));
      }
    }catch(e){this.fail(e);}finally{
      this.stopping=true;await discoveryTask;
      for(const feed of this.feeds)try{feed.stop();}catch(e){this.failed??=String(e);}
      try{this.store.append('CONTROL',{event:'SESSION_STOP',received_time_ms:Date.now(),error:this.failed});await this.store.close();}catch(e){this.failed??=String(e);}
      atomicJSON(path.join(this.config.root,'status.json'),this.snapshot());
      atomicJSON(path.join(this.config.root,'sessions',this.store.session+'.json'),this.snapshot());
      process.removeListener('SIGTERM',stop);process.removeListener('SIGINT',stop);
    }
    if(this.failed)throw Error(this.failed);
  }
}

if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
  const config=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
  if(config.schema_version!=='factory-market-detail-config-v1'||!path.isAbsolute(config.root))throw Error('INVALID_CONFIG');
  const collector=new Collector(config);
  // All files have been fsynced/closed before run resolves. Native WebSocket
  // close handshakes can otherwise retain handles indefinitely on a dead peer.
  collector.run().then(()=>process.exit(0),e=>{console.error(e);process.exit(1);});
}
