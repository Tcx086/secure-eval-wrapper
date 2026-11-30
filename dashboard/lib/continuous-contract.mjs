// Read-only projection. Native Python remains certification authority.
export function readContinuousContract(reader,root,now) {
  const legacy=reader.read(root,'v2-run-contract.json');
  if (legacy.available) return legacy;
  const session=reader.read(root,'continuous-session.json');
  const value=session.data;
  if (value?.schema_version!=='v2-continuous-session-v1' || !Number.isSafeInteger(value.start_ms)) return legacy;
  const terminal=reader.read(root,'continuous-session-terminal.json').data;
  const ended=terminal?.schema_version==='v2-continuous-session-terminal-v1' && terminal.run_id===value.run_id
    && terminal.result==='STOPPED_WITH_EVIDENCE' && Number.isFinite(Date.parse(terminal.certification?.as_of));
  const day=Math.floor(Math.max(ended ? Date.parse(terminal.certification.as_of) : now,value.start_ms)/86400000)*86400000;
  let receipt=reader.read(root,`run-contracts/${day}.json`);
  if (ended && !receipt.available) receipt=reader.read(root,`run-contracts/${day-86400000}.json`);
  if (receipt.data?.run_id!==value.run_id || receipt.data?.commit_sha!==value.commit
      || receipt.data?.continuous_session?.start_ms!==value.start_ms
      || ended && !readContinuousTerminal(reader,root,receipt.data).available) return legacy;
  return receipt;
}

export function readContinuousTerminal(reader,root,contract) {
  const receipt=reader.read(root,'continuous-session-terminal.json'), value=receipt.data;
  return contract?.continuous_session && value?.schema_version==='v2-continuous-session-terminal-v1'
    && value.run_id===contract.run_id && value.result==='STOPPED_WITH_EVIDENCE'
    && Array.isArray(value.daily_contract_hashes) && /^[a-f0-9]{64}$/.test(contract.contract_hash ?? '')
    && value.daily_contract_hashes.includes(contract.contract_hash)
    && Array.isArray(value.failures) && Number.isFinite(Date.parse(value.certification?.as_of))
    && Date.parse(value.certification.as_of)>=contract.continuous_session.start_ms
    ? receipt : {...receipt,available:false,data:null};
}
