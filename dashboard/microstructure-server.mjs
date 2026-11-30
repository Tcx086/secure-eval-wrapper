import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createMicrostructureModel } from './lib/microstructure-model.mjs';

export const HOST = '127.0.0.1';
export const DEFAULT_PORT = 8787;
const directory = dirname(fileURLToPath(import.meta.url));
export const DEFAULT_STATE_ROOT = process.env.DASHBOARD_STATE_ROOT ?? resolve(directory, '../../microstructure-data/runtime-state');
const assets = new Map([
  ['/', ['microstructure-index.html', 'text/html']], ['/app.js', ['microstructure-app.js', 'text/javascript']],
  ['/styles.css', ['styles.css', 'text/css']], ['/microstructure.css', ['microstructure.css', 'text/css']]
]);

export function createMicrostructureServer(options = {}) {
  const model = createMicrostructureModel({ stateRoot: DEFAULT_STATE_ROOT, ...options });
  return createServer(async (request, response) => {
    const send = (status, type, body) => {
      response.writeHead(status, { 'Content-Type': `${type}; charset=utf-8`, 'Cache-Control': 'no-store',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer' });
      response.end(request.method === 'HEAD' ? undefined : body);
    };
    try {
      if (!['GET', 'HEAD'].includes(request.method)) { response.setHeader('Allow', 'GET, HEAD'); return send(405, 'text/plain', 'Method Not Allowed'); }
      const raw = decodeURIComponent(request.url.split('?')[0]);
      if (raw.includes('\\') || raw.includes('\0') || raw.split('/').includes('..')) return send(400, 'text/plain', 'Invalid path');
      if (raw === '/api/dashboard') return send(200, 'application/json', JSON.stringify(model.build()));
      const asset = assets.get(raw);
      if (!asset) return send(404, 'text/plain', 'Not Found');
      send(200, asset[1], await readFile(join(directory, 'public', asset[0])));
    } catch (error) { send(error instanceof URIError ? 400 : 503, 'application/json', JSON.stringify({ state: 'UNAVAILABLE', error: 'Dashboard source unavailable' })); }
  });
}

export function argumentsFrom(argv) {
  const result = { port: DEFAULT_PORT, stateRoot: DEFAULT_STATE_ROOT, runRoot: process.env.MICROSTRUCTURE_RUN_ROOT };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--port') result.port = Number(argv[++i]);
    else if (argv[i] === '--state-root') result.stateRoot = argv[++i];
    else if (argv[i] === '--run-root') result.runRoot = argv[++i];
    else throw new Error(`Unknown argument: ${argv[i]}`);
  }
  if (!Number.isInteger(result.port) || result.port < 1 || result.port > 65535 || !result.stateRoot || (argv.includes('--run-root') && !result.runRoot)) throw new Error('Invalid dashboard arguments');
  return result;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const options = argumentsFrom(process.argv.slice(2));
  const server = createMicrostructureServer(options);
  server.once('error', error => { console.error(error.message); process.exitCode = 1; });
  server.listen(options.port, HOST, () => console.log(`MICROSTRUCTURE DISCOVERY FACTORY\nhttp://${HOST}:${options.port}\nREAD ONLY`));
}
