import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { buildDashboard, createRollingHistory } from './lib/model.mjs';
import { DEFAULT_STATE_ROOT } from './microstructure-server.mjs';
export { DEFAULT_STATE_ROOT };

export const HOST = '127.0.0.1';
export const DEFAULT_PORT = 8787;

const projectRoot = dirname(fileURLToPath(import.meta.url));
const assets = new Map([
  ['/', ['index.html', 'text/html; charset=utf-8']],
  ['/app.js', ['app.js', 'text/javascript; charset=utf-8']],
  ['/styles.css', ['styles.css', 'text/css; charset=utf-8']]
]);
const apiRoutes = new Set(['/api/dashboard', '/api/status', '/api/lanes', '/api/health']);
const csp = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'";

function headers(type) {
  return {
    'Cache-Control': 'no-store',
    'Content-Type': type,
    'Content-Security-Policy': csp,
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY'
  };
}

function send(response, method, status, type, body) {
  response.writeHead(status, headers(type));
  response.end(method === 'HEAD' ? undefined : body);
}

function apiView(path, dashboard) {
  if (path === '/api/dashboard') return dashboard;
  if (path === '/api/status') return {
    schema_version: dashboard.schema_version,
    captured_at: dashboard.captured_at,
    run: dashboard.run,
    source: dashboard.sources.current_run
  };
  if (path === '/api/lanes') return {
    captured_at: dashboard.captured_at,
    lanes: dashboard.lanes,
    source: dashboard.sources.watermarks
  };
  return {
    captured_at: dashboard.captured_at,
    pipeline: dashboard.pipeline,
    capacity: dashboard.capacity,
    alerts: dashboard.alerts,
    source: dashboard.sources.health
  };
}

export function createDashboardServer({ stateRoot = DEFAULT_STATE_ROOT, history = createRollingHistory() } = {}) {
  return createServer(async (request, response) => {
    try {
      if (!['GET', 'HEAD'].includes(request.method)) {
        response.setHeader('Allow', 'GET, HEAD');
        send(response, request.method, 405, 'text/plain; charset=utf-8', 'Method Not Allowed');
        return;
      }
      const path = new URL(request.url, `http://${HOST}`).pathname;
      if (apiRoutes.has(path)) {
        const dashboard = await buildDashboard(stateRoot, { history });
        send(response, request.method, 200, 'application/json; charset=utf-8', JSON.stringify(apiView(path, dashboard)));
        return;
      }
      const asset = assets.get(path);
      if (!asset) {
        send(response, request.method, 404, 'text/plain; charset=utf-8', 'Not Found');
        return;
      }
      const [name, type] = asset;
      send(response, request.method, 200, type, await readFile(join(projectRoot, 'public', name)));
    } catch (error) {
      send(response, request.method, 503, 'application/json; charset=utf-8', JSON.stringify({
        schema_version: 'f1-runtime-dashboard-v1',
        captured_at: new Date().toISOString(),
        state: 'UNAVAILABLE',
        error: error instanceof Error ? error.message : String(error)
      }));
    }
  });
}

export function argumentsFrom(argv) {
  const result = { port: DEFAULT_PORT, stateRoot: DEFAULT_STATE_ROOT };
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] === '--port') result.port = Number(argv[++index]);
    else if (argv[index] === '--state-root') result.stateRoot = argv[++index];
    else throw new Error(`Unknown argument: ${argv[index]}`);
  }
  if (!Number.isInteger(result.port) || result.port < 1 || result.port > 65_535) throw new Error('Invalid port');
  if (typeof result.stateRoot !== 'string' || !result.stateRoot.trim()) throw new Error('Invalid state root');
  return result;
}

export async function startDashboard(options = {}) {
  const { port = DEFAULT_PORT, stateRoot = DEFAULT_STATE_ROOT } = options;
  const dashboard = await buildDashboard(stateRoot);
  const server = createDashboardServer({ stateRoot });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, HOST, resolve);
  });
  console.log(`Dashboard:\nhttp://${HOST}:${port}\n\nState root:\n${stateRoot}\n\nF1 status:\n${dashboard.run.status}\n\nREAD ONLY:\nTRUE`);
  return server;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  startDashboard(argumentsFrom(process.argv.slice(2))).catch(error => {
    console.error(error instanceof Error ? error.message : String(error));
    process.exitCode = 1;
  });
}
