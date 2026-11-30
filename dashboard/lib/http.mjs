import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';

export const HOST = '127.0.0.1';
export function readOnlyServer({ assets, route }) {
  return createServer(async (request, response) => {
    const send = (status, type, body) => {
      response.writeHead(status, { 'Content-Type': `${type}; charset=utf-8`, 'Cache-Control': 'no-store',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer' });
      response.end(request.method === 'HEAD' ? undefined : body);
    };
    try {
      if (!['GET', 'HEAD'].includes(request.method)) { response.setHeader('Allow', 'GET, HEAD'); return send(405, 'text/plain', 'Method Not Allowed'); }
      if (!/^(127\.0\.0\.1|localhost)(:\d+)?$/.test(request.headers.host ?? '')) return send(403, 'text/plain', 'Loopback host required');
      const raw = decodeURIComponent(request.url.split('?')[0]);
      if (raw.includes('\\') || raw.includes('\0') || raw.split('/').includes('..')) return send(400, 'text/plain', 'Invalid path');
      const result = await route(raw);
      if (result !== undefined) {
        const body = JSON.stringify(result);
        if (Buffer.byteLength(body) > 2 * 1024 * 1024) return send(503, 'application/json', '{"state":"RESPONSE_LIMIT_EXCEEDED"}');
        return send(result === null ? 404 : 200, 'application/json', body);
      }
      const asset = assets.get(raw);
      if (!asset) return send(404, 'text/plain', 'Not Found');
      return send(200, asset[1], await readFile(new URL(`../public/${asset[0]}`, import.meta.url)));
    } catch (error) { return send(error instanceof URIError ? 400 : 503, 'application/json', JSON.stringify({ state: 'UNAVAILABLE', error: 'Dashboard source unavailable' })); }
  });
}
export function argumentsFrom(argv, defaults, flags) {
  const options = { ...defaults };
  for (let i = 0; i < argv.length; i++) {
    const key = flags[argv[i]];
    if (!key || !argv[i + 1] || argv[i + 1].startsWith('--')) throw new Error('Invalid dashboard arguments');
    options[key] = key === 'port' ? Number(argv[++i]) : argv[++i];
  }
  if (!Number.isInteger(options.port) || options.port < 1 || options.port > 65535) throw new Error('Invalid port');
  return options;
}
export function launch(url, factory, options, title) {
  if (!process.argv[1] || resolve(process.argv[1]) !== fileURLToPath(url)) return;
  options = typeof options === 'function' ? options() : options;
  const server = factory(options);
  server.once('error', error => { console.error(error.message); process.exitCode = 1; });
  server.listen(options.port, HOST, () => console.log(`${title}\nhttp://${HOST}:${options.port}\nREAD ONLY`));
}
