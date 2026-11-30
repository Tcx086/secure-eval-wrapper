import { createHash } from 'node:crypto';
const canonical = value => JSON.stringify(value, (_key, item) => item && typeof item === 'object' && !Array.isArray(item)
  ? Object.fromEntries(Object.keys(item).sort().map(k => [k, item[k]])) : item);
const digest = value => createHash('sha256').update(canonical(value)).digest('hex');
const hash = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const cause = 'ValueError: published segment integrity inventory bound exceeded';
const last = text => typeof text === 'string' ? text.trimEnd().split('\n').at(-1) : null;

export function projectAuditRecovery(contract, entries, receipt, now, verifierCommit) {
  const unavailable = reason => ({ state: 'UNAVAILABLE', reason, recovered: [], count: 0 });
  if (!receipt) return unavailable('NO_RECOVERY_RECEIPT');
  if (receipt.state !== 'VERIFIED') return unavailable('AUDITOR_NOT_VERIFIED');
  const { receipt_hash, ...unsigned } = receipt;
  const age = now - Date.parse(receipt.completed_at);
  if (receipt.schema_version !== 'v2-post-seal-audit-recovery-v1' || !hash(receipt_hash) || digest(unsigned) !== receipt_hash
    || receipt.verifier_commit !== verifierCommit || !/^[a-f0-9]{40}$/.test(verifierCommit ?? '')
    || receipt.run_id !== contract?.run_id || receipt.contract_hash !== contract?.contract_hash
    || receipt.acquisition_commit !== contract?.commit_sha || !Number.isFinite(age) || age < 0
    || receipt.audit?.mode !== 'ALL_REFERENCED_BYTES' || !hash(receipt.audit?.inventory_hash)
    || !Number.isSafeInteger(receipt.audit?.bytes) || receipt.audit.bytes < 0
    || !Number.isSafeInteger(receipt.audit?.certificates) || receipt.audit.certificates > contract.expected_segments.length
    || !Array.isArray(receipt.recovered) || receipt.recovered.length > 4096) return unavailable('RECOVERY_PROOF_INVALID');
  const byId = new Map(entries.map(e => [e.id, e])), seen = new Set();
  for (const r of receipt.recovered) {
    const e = byId.get(r.id);
    if (!e || seen.has(r.id) || r.state !== 'AUDIT_RECOVERED' || !hash(r.id) || !hash(r.certificate_hash)
      || !hash(r.failure_hash) || !hash(r.worker_state_hash) || e.state_hash !== r.worker_state_hash
      || e.state !== 'FAILED' || last(e.reason) !== cause || last(e.first_failure) !== cause
      || canonical(e.job?.identity) !== canonical(r.identity)) return unavailable('RECOVERY_STATE_BINDING_MISMATCH');
    seen.add(r.id);
  }
  if (receipt.audit.certificates < seen.size) return unavailable('RECOVERY_INVENTORY_MISMATCH');
  return { state: 'VERIFIED', reason: null, count: seen.size, recovered: [...seen],
    receipt_hash, completed_at: receipt.completed_at, verifier_commit: verifierCommit,
    scope: 'HISTORICAL_SNAPSHOT', age_ms: age, current_bytes_reverified: false,
    audit: receipt.audit, authority: 'Historical full byte audit at completed_at, bound to the exact recorded states and certificate inventory. Current artifact bytes are not rechecked by the dashboard; native failure evidence remains retained.' };
}
