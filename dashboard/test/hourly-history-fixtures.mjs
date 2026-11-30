import { createHash } from 'node:crypto';
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
export const DAY = 86400000, HOUR = 3600000, START = Date.parse('2026-10-20T18:37:00Z'), NOW = Date.parse('2026-10-23T02:12:00Z');
export const idOf = identity => createHash('sha256').update(JSON.stringify(identity, Object.keys(identity).sort())).digest('hex');
export function historyFixture(root) {
  const write = (path, data) => { mkdirSync(dirname(join(root, path)), {recursive:true}); writeFileSync(join(root, path), JSON.stringify(data)); };
  const contracts = [], entries = [];
  write('continuous-session.json', {schema_version:'v2-continuous-session-v1',run_id:'history-fixture',commit:'a'.repeat(40),start_ms:START});
  for (let day = Math.floor(START/DAY)*DAY; day <= NOW; day += DAY) {
    const expected_segments = [];
    for (let hour = Math.floor(Math.max(day, START)/HOUR)*HOUR; hour < day+DAY; hour += HOUR) {
      const identity = {run_id:'history-fixture',venue:'deribit',product:'option_trade',instrument:'BTC',capability:'OPTION_TRADE',start_ms:hour,end_ms:hour+HOUR};
      expected_segments.push(identity);
      if (hour+HOUR <= NOW) {
        const state = hour < START ? 'TERMINAL_UNCERTIFIED' : hour === day+19*HOUR ? 'FAILED' : 'COMPLETED';
        const entry = {schema_version:'v2-certification-state-v1',id:idOf(identity),job:{identity},state,certificate_hash:'c'.repeat(64),updated_at:new Date(hour+HOUR).toISOString(),...(state!=='COMPLETED'?{reason:'CONNECTION_LOST',first_failure:'CONNECTION_LOST'}:{})};
        entries.push(entry);write(`certification-worker/states/${entry.id}.json`, entry);
      }
    }
    const contract = {schema_version:'microstructure-v2-run-contract-v1',run_id:'history-fixture',commit_sha:'a'.repeat(40),start_ms:Math.max(day,START),end_ms:day+DAY,continuous_session:{start_ms:START},expected_segments};
    contracts.push(contract);write(`run-contracts/${day}.json`,contract);
  }
  write('certification-worker/recent-states.json',{schema_version:'v2-recent-certification-states-v1',entries:entries.filter(e=>e.job.identity.start_ms>=Math.floor(NOW/DAY)*DAY)});
  write('certification-worker/status.json',{schema_version:'v2-certification-worker-status-v2',completed:entries.filter(e=>e.state==='COMPLETED').length,durable_failed:3,terminal_uncertified:1,blocked_predecessor:0,total_unresolved_debt:4,runnable_active:0,runnable_ready:0});
  return {write, contracts, entries};
}
