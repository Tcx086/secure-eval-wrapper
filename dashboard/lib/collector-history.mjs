import { opendirSync, statSync, realpathSync } from 'node:fs';
import { join, relative, isAbsolute } from 'node:path';
import { createArtifactReader } from './microstructure-readers.mjs';
import { whitelistedPath } from './readers.mjs';
import { readV2Readiness } from './v2-inputs.mjs';
import { readContinuousContract, readContinuousTerminal } from './continuous-contract.mjs';

// Bounded run metadata only: no factual rows, segment certificates or recursive walks.
export function createRunHistory() {
  const reader = createArtifactReader();
  let cached, cachedRoot, at = -Infinity;
  return (root, now) => {
    const roots = Array.isArray(root) ? root : root ? [root] : [];
    const cacheKey = JSON.stringify(roots);
    if (cached && cachedRoot === cacheKey && now >= at && now - at < 30000) return cached;
    cachedRoot = cacheKey; at = now;
    let dir;
    try {
      if (!roots.length || roots.length > 16 || roots.some(r => typeof r !== 'string' || !isAbsolute(r))) throw Error('HISTORY_NOT_CONFIGURED');
      const candidates = [], visited = new Set();
      let entries = 0;
      for (const root of roots) {
        const actual = realpathSync(root);
        dir = opendirSync(actual);
        for (let entry = dir.readSync(); entry; entry = dir.readSync()) {
          if (++entries > 512) throw Error('HISTORY_DIRECTORY_LIMIT');
          if (!entry.isDirectory()) continue;
          const run = join(actual, entry.name);
          try {
            whitelistedPath(actual, relative(actual, realpathSync(run)));
            const resolved = realpathSync(run);
            if (visited.has(resolved)) continue;
            visited.add(resolved);
            const contract = ['v2-run-contract.json', 'run-contract.json', 'continuous-session.json'].map(name => {
              try { return { name, mtime: statSync(join(run, name)).mtimeMs }; } catch { return null; }
            }).find(Boolean);
            if (contract) candidates.push({ run, ...contract });
          } catch { /* inaccessible run stays outside the bounded history */ }
        }
        dir.closeSync(); dir = null;
      }
      const rows = [];
      let reportBytes = 0;
      for (const candidate of candidates.sort((a,b) => b.mtime - a.mtime).slice(0,32)) {
        const continuous = candidate.name === 'continuous-session.json';
        const c = continuous ? readContinuousContract(reader,candidate.run,now).data : reader.read(candidate.run, candidate.name).data;
        if (!c?.run_id) continue;
        const v2 = candidate.name === 'v2-run-contract.json' || continuous;
        const reportName = continuous ? 'continuous-session-terminal.json' : v2 ? 'v2-acquisition-terminal.json' : 'combined-report.json';
        try { reportBytes += statSync(join(candidate.run, reportName)).size; } catch { continue; }
        if (reportBytes > 32 * 1024 * 1024) throw Error('HISTORY_REPORT_BYTE_LIMIT');
        const report = reader.read(candidate.run, reportName, {
          limit: 16 * 1024 * 1024,
          project: r => ({ run_id: r.run_id, contract_hash: r.contract_hash, schema_version: r.schema_version, end: r.end, result: r.result,
            readiness_result: r.readiness_result, capture_result: r.capture_result, observability_result: r.observability_result,
            failures: r.failures, readiness_blockers: r.readiness_blockers, certification: r.certification, daily_contract_hashes:r.daily_contract_hashes })
        });
        const r = report.data;
        if (!r || r.run_id && r.run_id !== c.run_id || (continuous ? !readContinuousTerminal(reader,candidate.run,c).available
          : v2 ? r.schema_version !== 'v2-acquisition-terminal-v1' || r.run_id !== c.run_id || r.contract_hash !== c.contract_hash : !r.end)) continue;
        const readiness = v2 ? readV2Readiness(reader, candidate.run, c, report) : { result: r.readiness_result ?? r.result ?? null, blockers: [] };
        const cert = reader.read(candidate.run, 'certification-worker/status.json').data ?? r.certification;
        const findings = [];
        const add = (code,message) => findings.push({ severity:'CRITICAL', code, message:String(message).slice(0,1000), scope:'HISTORICAL_RUN', run_id:c.run_id });
        if (['FAIL','FAILED'].includes(r.result) || ['FAIL','FAILED'].includes(readiness.result)) add('READINESS_FAILED','Native final readiness failed.');
        if (r.capture_result === 'FAIL') add('CAPTURE_FAILED','Native capture failed.');
        if (r.observability_result === 'FAIL') add('OBSERVABILITY_FAILED','Native observability failed.');
        if (cert?.failure) add('CERTIFICATION_FAILED',cert.failure);
        for (const reason of [...(Array.isArray(r.failures) ? r.failures : []), ...(Array.isArray(r.readiness_blockers) ? r.readiness_blockers : []), ...readiness.blockers].slice(0,32)) add('NATIVE_BLOCKER',typeof reason === 'string' ? reason : JSON.stringify(reason));
        rows.push({ run_id:c.run_id, completed:true, status:['FAIL','FAILED'].includes(readiness.result) || r.result === 'FAIL' ? 'FAILED' : r.result === 'PASS' ? 'COMPLETED' : 'UNKNOWN',
          readiness_result:readiness.result, end:r.end ?? (continuous ? r.certification.as_of : report.mtime), findings });
      }
      return cached = { state:candidates.length > 32 ? 'BOUNDED' : 'AVAILABLE', runs:rows.sort((a,b) => Date.parse(b.end) - Date.parse(a.end)),
        note:`Metadata from up to 32 newest runs across ${roots.length} configured history root(s), cached 30 seconds; combined directory limit 512 entries. Not a complete archive or certificate re-verification.` };
    } catch (error) { return cached = { state:'UNKNOWN', runs:[], note:error.code ?? error.message }; }
    finally { dir?.closeSync(); }
  };
}
