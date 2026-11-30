import { isAbsolute, join } from 'node:path';
import { createArtifactReader } from './microstructure-readers.mjs';
import { dirname, basename } from 'node:path';

// Independent dashboard releases follow native campaign retargeting without
// changing the acquisition release, source pin or its immutable files.
export function followingModel(options, factory) {
  const reader = createArtifactReader();
  let key, model;
  return () => {
    let selected = options;
    if (options.followCollectorConfig) {
      const path = options.followCollectorConfig;
      const c = reader.read(dirname(path), basename(path), { limit: 65536 }).data;
      if (!c || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(c.run_id) ||
          !['runtime_root', 'factual_root', 'dataset_root'].every(k => typeof c[k] === 'string' && isAbsolute(c[k])))
        throw new Error('Current native dashboard target unavailable');
      selected = { ...options, stateRoot: c.runtime_root, lifecycleRoot: c.runtime_root,
        publicationRoot: c.dataset_root, runRoot: join(c.factual_root, c.run_id) };
    }
    const next = JSON.stringify([selected.stateRoot, selected.lifecycleRoot, selected.publicationRoot, selected.runRoot]);
    if (!model || key !== next) { model = factory(selected); key = next; }
    return model;
  };
}
