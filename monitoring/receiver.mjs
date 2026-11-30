import { createServer } from 'node:http';
import { timingSafeEqual } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
import { MAX_BODY, positive } from './contract.mjs';
import { requireToken } from './http.mjs';
import { HeartbeatStore } from './store.mjs';
import { RemoteHealthEvaluator } from './evaluator.mjs';
import { ConsoleAlertSink, WebhookAlertSink } from './alerts.mjs';

function authenticated(request, token) {
  const actual = Buffer.from(request.headers.authorization ?? ''), expected = Buffer.from(`Bearer ${token}`);
  return actual.length === expected.length && timingSafeEqual(actual, expected);
}
export function createReceiver({ evaluator, token, readToken = token, evaluationMs = 30000 } = {}) {
  requireToken(token); if (readToken !== null) requireToken(readToken);
  positive(evaluationMs, 30000, 'EVALUATION_INTERVAL');
  let authRejected = 0, evaluationFailures = 0;
  let lastAuthAudit = -Infinity;
  const server = createServer({ requestTimeout: 5000, headersTimeout: 5000, maxHeaderSize: 8192 }, async (request, response) => {
    const send = (status, data) => { response.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff' }); response.end(JSON.stringify(data)); };
    try {
      const path = new URL(request.url, 'http://localhost').pathname;
      if (path === '/health' && request.method === 'GET') return send(200, { schema_version: 'remote-monitor-self-health-v1',
        state: evaluationFailures || evaluator.alertFailures || evaluator.alertDrops ? 'DEGRADED' : 'HEALTHY',
        evaluation_failures: evaluationFailures, alert_failures: evaluator.alertFailures, alert_drops: evaluator.alertDrops });
      const write = request.method === 'POST' && path === '/heartbeat';
      const read = request.method === 'GET' && (path === '/events' || /^\/collectors\/[A-Za-z0-9._-]+\/(status|events)$/.test(path));
      if (!write && !read) return send(404, { error: 'NOT_FOUND' });
      if ((write || readToken !== null) && !authenticated(request, write ? token : readToken)) {
        authRejected++;
        // Persist at most one rejection per minute; never allocate state from an unauthenticated ID.
        if (evaluator.now() - lastAuthAudit >= 60000) {
          try { evaluator.store.audit({ namespace: 'operational-monitoring-v1', event: 'AUTH_REJECTED', occurred_at: new Date(evaluator.now()).toISOString() }); }
          catch { evaluationFailures++; }
          lastAuthAudit = evaluator.now();
        }
        request.resume(); return send(401, { error: 'UNAUTHORIZED' });
      }
      if (write) {
        if (request.headers['content-type']?.split(';')[0] !== 'application/json') { request.resume(); return send(415, { error: 'JSON_REQUIRED' }); }
        let size = 0; const chunks = [];
        // Explicit body deadline also bounds slow/chunked clients.
        const deadline = setTimeout(() => request.destroy(), 5000);
        try {
          for await (const chunk of request) {
            size += chunk.length;
            if (size > MAX_BODY) { send(413, { error: 'BODY_LIMIT' }); request.destroy(); return; }
            chunks.push(chunk);
          }
        } finally { clearTimeout(deadline); }
        let body;
        try { body = JSON.parse(Buffer.concat(chunks).toString('utf8')); }
        catch { return send(400, { error: 'INVALID_JSON' }); }
        try { return send(200, evaluator.receive(body)); }
        catch (error) {
          if (/^INVALID_|^HEARTBEAT_|^HEALTH_|^UNKNOWN_COLLECTOR|^BODY_LIMIT/.test(error.message)) return send(400, { error: 'INVALID_HEARTBEAT' });
          throw error;
        }
      }
      if (path === '/events') return send(200, { auth_rejected: authRejected, events: evaluator.store.securityEvents });
      const [, , id, resource] = path.split('/');
      const status = evaluator.evaluate(id);
      if (!status) return send(404, { error: 'UNKNOWN_COLLECTOR' });
      return send(200, resource === 'status' ? status : { namespace: 'operational-monitoring-v1', events: evaluator.store.get(id).events });
    } catch { if (!response.headersSent) send(503, { error: 'MONITOR_UNAVAILABLE' }); }
  });
  server.maxConnections = 32;
  server.on('connection', socket => socket.setTimeout(10000, () => socket.destroy()));
  const timer = setInterval(() => {
    for (const id of evaluator.store.ids()) {
      try { evaluator.evaluate(id); } catch { evaluationFailures++; }
    }
  }, evaluationMs);
  timer.unref(); server.once('close', () => clearInterval(timer));
  return server;
}
export function receiverFromEnvironment(env = process.env) {
  if (!env.MONITOR_STORE_FILE) throw new Error('MONITOR_STORE_FILE_REQUIRED');
  const store = new HeartbeatStore({ file: env.MONITOR_STORE_FILE,
    collectorIds: (env.MONITOR_COLLECTOR_IDS ?? 'local-collector').split(','),
    eventLimit: positive(env.MONITOR_EVENT_LIMIT, 128, 'EVENT_LIMIT', 256) });
  const policy = {};
  for (const [name, key] of Object.entries({ WARNING_MS: 'warningMs', OFFLINE_MS: 'offlineMs', REMINDER_MS: 'reminderMs',
    MARKET_STALE_MS: 'marketStaleMs', CERTIFICATION_STALE_MS: 'certificationStaleMs', DEBT_WARNING: 'debtWarning',
    DISK_WARNING_BYTES: 'diskWarningBytes', CLOCK_SKEW_MS: 'skewMs', MAX_HEARTBEAT_AGE_MS: 'maxHeartbeatAgeMs' })) {
    if (env[`MONITOR_${name}`]) policy[key] = Number(env[`MONITOR_${name}`]);
  }
  const evaluator = new RemoteHealthEvaluator({ store, policy, sink: env.MONITOR_ALERT_WEBHOOK
    ? new WebhookAlertSink(env.MONITOR_ALERT_WEBHOOK, env.MONITOR_ALERT_TOKEN) : new ConsoleAlertSink() });
  return createReceiver({ evaluator, token: env.MONITOR_TOKEN,
    readToken: env.MONITOR_ALLOW_UNAUTHENTICATED_READS === 'true' ? null : env.MONITOR_READ_TOKEN || env.MONITOR_TOKEN,
    evaluationMs: positive(env.MONITOR_EVALUATION_MS, 30000, 'EVALUATION_INTERVAL') });
}
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const server = receiverFromEnvironment();
    server.on('error', () => { console.error('MONITOR_LISTEN_FAILED'); process.exitCode = 1; });
    server.listen(positive(process.env.MONITOR_PORT, 8790, 'PORT', 65535), '127.0.0.1', () => console.log('REMOTE_MONITOR_LISTENING_ON_LOOPBACK'));
    for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => server.close());
  } catch { console.error('MONITOR_CONFIGURATION_FAILED'); process.exitCode = 1; }
}
