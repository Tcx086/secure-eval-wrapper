// Synthetic fixture used by the Linux lifecycle isolation check. No live source.
import { createServer } from 'node:http';
import { HeartbeatReporter } from '../reporter.mjs';
import { sample, TOKEN, listen } from './fixtures.mjs';
import { requestJson } from '../http.mjs';

const mode = process.argv[2];
const server = createServer((_req, res) => {
  if (mode === 'auth') { res.writeHead(401); res.end('{}'); }
  // timeout leaves request pending until reporter's total deadline
});
let url = await listen(server);
if (mode === 'down') await new Promise(resolve => server.close(resolve));
const transport = mode === 'dns' ? (url, options) => requestJson(url, { ...options,
  lookup: (_name, _options, callback) => callback(Object.assign(Error('dns'), { code: 'ENOTFOUND' })) }) : requestJson;
if (mode === 'dns') url = 'https://synthetic.invalid';
const reporter = new HeartbeatReporter({ enabled: true, url, token: TOKEN, snapshot: () => sample().health,
  connectMs: 30, timeoutMs: 60, intervalMs: 10, transport, log() {} });
await reporter.tick();
console.log(JSON.stringify({ ready: true, ...reporter.telemetry }));
reporter.start();
process.on('SIGTERM', () => { reporter.stop(); server.close(); server.closeAllConnections(); });
