import { createArtifactReader } from './microstructure-readers.mjs';
import { freshness } from './display.mjs';

export function createMceObservation(root, now = Date.now) {
  const reader = createArtifactReader();
  return () => {
    const value = root ? reader.read(root, 'mce.json').data : null;
    if (value?.schema_version !== 'dashboard-mce-observation-v1' || value.authority !== 'READ_ONLY_MCE_METADATA')
      return { state: 'UNKNOWN', observation: { state: 'UNKNOWN' }, reason: 'MCE_OBSERVATION_UNAVAILABLE', sources: [] };
    const observation = freshness(value.at, now(), 90000, 'read-only MCE observer');
    return { ...value, state: observation.state === 'FRESH' ? value.state : 'UNKNOWN', observation,
      runtime_observation: freshness(value.runtime_at, now(), 90000, 'MCE last completed cycle') };
  };
}
