import { readFileSync, lstatSync } from 'node:fs';

export function marketDetailProjection(value, now=Date.now()) {
  if(value?.schema_version!=='factory-market-detail-status-v1'||!Array.isArray(value.lanes)||value.lanes.length!==6
      ||!Number.isFinite(value.observed_at_ms)||!Number.isFinite(new Date(value.observed_at_ms).getTime()))return {state:'UNAVAILABLE',lanes:[]};
  const fresh=now>=value.observed_at_ms&&now-value.observed_at_ms<=15000;
  return {state:fresh?value.state:'STALE',observed_at_ms:value.observed_at_ms,session_id:value.session_id,
    native_certification_authority:false,archive_pending:value.archive_pending,
    discovery_state:value.discovery_error?'ERROR':Number.isFinite(value.discovery_at_ms)&&value.discovery_at_ms>0&&now>=value.discovery_at_ms&&now-value.discovery_at_ms<600000?'FRESH':'STALE',
    lanes:value.lanes.map(l=>({venue:l.venue,symbol:l.symbol,product:l.product,state:fresh&&value.state==='RUNNING'?l.state:fresh?value.state:'STALE',
      received:l.received,persisted:l.persisted,received_at:l.received_at,durable_write_at:l.durable_write_at,
      expected_instruments:l.expected_instruments,acknowledged_instruments:l.acknowledged_instruments,observed_instruments:l.observed_instruments,
      reconnects:l.reconnects,rejections:l.rejections}))};
}
export function readMarketDetail(file,now=Date.now()){
  if(!file)return {state:'NOT_CONFIGURED',lanes:[]};
  try{const s=lstatSync(file);if(!s.isFile()||s.isSymbolicLink()||s.size>262144)throw Error('INVALID_STATUS');
    return marketDetailProjection(JSON.parse(readFileSync(file,'utf8')),now);
  }catch{return {state:'UNAVAILABLE',lanes:[]};}
}
