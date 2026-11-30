import { createCollectorModel } from './lib/collector-model.mjs';
import { DEFAULT_STATE_ROOT } from './microstructure-server.mjs';
import { readOnlyServer, argumentsFrom, launch } from './lib/http.mjs';
import { createRemoteHealthReader } from './lib/remote-health.mjs';
import { createMceObservation } from './lib/mce-observation.mjs';
import { followingModel } from './lib/follow-collector.mjs';

export function createCollectorServer(options = {}) {
  const model = followingModel({ stateRoot: DEFAULT_STATE_ROOT, ...options }, createCollectorModel);
  const mce = createMceObservation(options.hostObservationRoot, options.now);
  const remote = createRemoteHealthReader({ url: options.remoteStatusUrl, token: options.remoteReadToken,
    collectorId: options.collectorId, now: options.now });
  return readOnlyServer({ assets: new Map([
    ['/market-detail.js', ['market-detail.js', 'text/javascript']],
    ['/', ['collector-index.html', 'text/html']], ['/app.js', ['collector-app.js', 'text/javascript']],
    ['/microstructure-app.js', ['microstructure-app.js', 'text/javascript']], ['/ui.js', ['ui.js', 'text/javascript']],
    ['/collector.css', ['collector.css', 'text/css']],
    ['/styles.css', ['styles.css', 'text/css']], ['/microstructure.css', ['microstructure.css', 'text/css']],
  ]), async route(path) {
    if (path === '/api/collector' || path === '/api/dashboard') return { ...model().build(), mce: mce(), remote_health: await remote.read() };
    if (path.startsWith('/api/collector/hourly/')) return model().hourlyHistory(path.slice('/api/collector/hourly/'.length));
    if (path === '/api/mce') return mce();
    if (path === '/api/collector/remote-health') return remote.read();
    if (path === '/api/collector/health') return model().build().health;
  } });
}
export const collectorArguments = argv => argumentsFrom(argv, { port: 8787, stateRoot: DEFAULT_STATE_ROOT,
  runRoot: process.env.MICROSTRUCTURE_RUN_ROOT, collectorId: process.env.COLLECTOR_ID,
  remoteStatusUrl: process.env.COLLECTOR_REMOTE_STATUS_URL, remoteReadToken: process.env.COLLECTOR_REMOTE_READ_TOKEN }, { '--port': 'port', '--state-root': 'stateRoot', '--run-root': 'runRoot',
  '--follow-collector-config': 'followCollectorConfig', '--audit-recovery-root': 'auditRecoveryRoot', '--audit-recovery-verifier': 'auditRecoveryVerifier', '--host-health-root': 'hostHealthRoot', '--host-observation-root': 'hostObservationRoot', '--history-config': 'historyConfig', '--storage-config': 'storageConfig', '--lifecycle-root': 'lifecycleRoot', '--publication-root': 'publicationRoot', '--collector-id': 'collectorId' });
launch(import.meta.url, createCollectorServer, () => collectorArguments(process.argv.slice(2)), 'COLLECTOR DASHBOARD');
