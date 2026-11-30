import fs from 'node:fs';
import path from 'node:path';
import { randomUUID, createHash } from 'node:crypto';
import { createGzip } from 'node:zlib';
import { pipeline } from 'node:stream/promises';

export function syncDirectory(dir) { const fd=fs.openSync(dir,'r'); try {fs.fsyncSync(fd);} finally {fs.closeSync(fd);} }
function durableDirectory(dir) {
  dir=path.resolve(dir);
  const first=fs.mkdirSync(dir,{recursive:true,mode:0o750});
  // Persist every newly created directory entry before publishing or deleting data.
  const parent=path.dirname(first?path.resolve(first):dir);
  for(let current=dir;;current=path.dirname(current)){
    syncDirectory(current);if(current===parent)break;
  }
}
export function atomicJSON(file, value) {
  const temp=file+'.'+randomUUID()+'.tmp', fd=fs.openSync(temp,'wx',0o640);
  try {fs.writeFileSync(fd,JSON.stringify(value)+'\n');fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
  fs.renameSync(temp,file);syncDirectory(path.dirname(file));
}
export async function digest(file) {
  const hash=createHash('sha256');for await(const chunk of fs.createReadStream(file))hash.update(chunk);return hash.digest('hex');
}

// Raw wire payload and normalized records share a durable envelope, avoiding a
// misleading ACK between two independently written copies. Sealed gzip segments
// are published only after fsync and a checksum receipt; .open files are not exports.
export class DetailStore {
  constructor(root,{minimum_free_bytes=50*1024**3,segment_bytes=16*1024**2,segment_ms=60000,storage_uuid=null,maximum_bytes=200*1024**3}={}) {
    if(process.platform==='win32')throw Error('DURABLE_DIRECTORY_SYNC_UNSUPPORTED_ON_WINDOWS');
    this.root=root;this.minimumFree=minimum_free_bytes;this.segmentBytes=segment_bytes;this.segmentMs=segment_ms;this.storageUUID=storage_uuid;this.maximumBytes=maximum_bytes;
    this.session=randomUUID();this.ordinal=0;this.fd=null;this.pending=new Set();this.failure=null;this.received={};this.durable={};this.durableTimes={};this.archivedRows=0;
    for(const d of ['staging','archive','sessions'])durableDirectory(path.join(root,d));
    const size=dir=>fs.readdirSync(dir,{withFileTypes:true}).reduce((n,d)=>n+(d.isDirectory()?size(path.join(dir,d.name)):fs.statSync(path.join(dir,d.name)).size),0);
    this.usedBytes=size(root);this.check();
  }
  check() { if(this.failure)throw this.failure;
    if(this.storageUUID&&fs.statSync(this.root).dev!==fs.statSync('/dev/disk/by-uuid/'+this.storageUUID).rdev)throw Error('STORAGE_DEVICE_CHANGED');
    const s=fs.statfsSync(this.root);if(s.bavail*s.bsize<this.minimumFree)throw Error('STORAGE_FREE_FLOOR');if(this.pending.size>=8)throw Error('ARCHIVE_BACKLOG');if(this.usedBytes>=this.maximumBytes)throw Error('STORAGE_BUDGET_REACHED'); }
  append(kind, payload, lane=null) {
    this.checkFailure();
    if(this.fd===null){this.check();this.started=Date.now();this.file=path.join(this.root,'staging',`${this.started}-${this.session}-${this.ordinal}.open`);this.fd=fs.openSync(this.file,'wx',0o640);this.bytes=0;this.rows=0;this.lanes={};syncDirectory(path.dirname(this.file));}
    const envelope={schema_version:'factory-market-detail-v1',session_id:this.session,ordinal:++this.ordinal,kind,...payload};
    const b=Buffer.from(JSON.stringify(envelope)+'\n');if(b.length>8*1024**2)throw Error('OVERSIZED_ENVELOPE');
    // writeFileSync handles partial writes to this append position.
    fs.writeFileSync(this.fd,b);this.bytes+=b.length;this.usedBytes+=b.length;this.rows++;
    if(lane){const count=payload.records?.length??1;this.received[lane]=(this.received[lane]??0)+count;this.lanes[lane]=(this.lanes[lane]??0)+count;}
    if(this.bytes>=this.segmentBytes)this.seal();
    return envelope;
  }
  checkFailure(){if(this.failure)throw this.failure;}
  acknowledge(){for(const [lane,count] of Object.entries(this.received))if(this.durable[lane]!==count)this.durableTimes[lane]=Date.now();this.durable={...this.received};}
  sync(){this.check();if(this.fd!==null)fs.fsyncSync(this.fd);this.acknowledge();if(this.fd!==null&&Date.now()-this.started>=this.segmentMs)this.seal();}
  seal(){
    if(this.fd===null)return;fs.fsyncSync(this.fd);fs.closeSync(this.fd);this.fd=null;
    const source=this.file.replace(/\.open$/,'.jsonl');fs.renameSync(this.file,source);syncDirectory(path.dirname(source));
    this.acknowledge();
    this.queueArchive(source,{rows:this.rows,lanes:this.lanes,recovered:false});
  }
  queueArchive(source,meta){
    const task=this.archive(source,meta).catch(e=>{this.failure=e;}).finally(()=>this.pending.delete(task));this.pending.add(task);
  }
  async archive(source,meta){
    const dir=path.join(this.root,'archive',new Date(Number(path.basename(source).split('-')[0])).toISOString().slice(0,10));durableDirectory(dir);
    const final=path.join(dir,path.basename(source)+'.gz'), temp=final+'.'+randomUUID()+'.tmp';
    const raw_sha256=await digest(source);
    if(fs.existsSync(final+'.manifest.json')){
      const prior=JSON.parse(fs.readFileSync(final+'.manifest.json','utf8'));
      if(prior.raw_sha256!==raw_sha256||prior.sha256!==await digest(final))throw Error('RECOVERY_ARCHIVE_CONFLICT');
      this.usedBytes-=fs.statSync(source).size;fs.unlinkSync(source);syncDirectory(path.dirname(source));return;
    }
    await pipeline(fs.createReadStream(source),createGzip({level:1}),fs.createWriteStream(temp,{flags:'wx',mode:0o640}));
    const fd=fs.openSync(temp,'r');try{fs.fsyncSync(fd);}finally{fs.closeSync(fd);}
    const sha256=await digest(temp);fs.renameSync(temp,final);syncDirectory(dir);
    atomicJSON(final+'.manifest.json',{schema_version:'factory-market-detail-segment-v1',file:path.basename(final),sha256,raw_sha256,bytes:fs.statSync(final).size,...meta});
    this.usedBytes+=fs.statSync(final).size+fs.statSync(final+'.manifest.json').size-fs.statSync(source).size;
    fs.unlinkSync(source);syncDirectory(path.dirname(source));this.archivedRows+=meta.rows;
  }
  async recover(){
    for(const name of fs.readdirSync(path.join(this.root,'staging')).sort()){
      if(!/\.(open|jsonl)$/.test(name))continue;
      let file=path.join(this.root,'staging',name);const stat=fs.statSync(file);if(stat.size>32*1024**2)throw Error('RECOVERY_SEGMENT_TOO_LARGE');
      const data=fs.readFileSync(file),end=data.lastIndexOf(10)+1;
      if(end<data.length){fs.writeFileSync(file+'.tail',data.subarray(end),{flag:'wx',mode:0o640});fs.truncateSync(file,end);}
      const rows=data.subarray(0,end).toString().split('\n').filter(Boolean).map(line=>JSON.parse(line));
      if(rows.some(r=>r.schema_version!=='factory-market-detail-v1'))throw Error('RECOVERY_SCHEMA');
      if(name.endsWith('.open')){const sealed=file.replace(/\.open$/,'.jsonl');fs.renameSync(file,sealed);file=sealed;}
      await this.archive(file,{rows:rows.length,lanes:{},recovered:true,truncated_tail_bytes:data.length-end});
    }
  }
  async close(){this.seal();await Promise.all(this.pending);this.checkFailure();}
}
