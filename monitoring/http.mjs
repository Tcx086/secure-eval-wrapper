import http from 'node:http';
import https from 'node:https';
import { MAX_BODY, positive } from './contract.mjs';

export function endpoint(value) {
  const url = new URL(value);
  if (url.username || url.password || url.hash || !['http:', 'https:'].includes(url.protocol) ||
      (url.protocol === 'http:' && !['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname))) throw new Error('HTTPS_REQUIRED');
  return url;
}
export function requireToken(token) {
  if (typeof token !== 'string' || token.length < 24 || token.length > 512 || /\s/.test(token)) throw new Error('INVALID_TOKEN_CONFIGURATION');
  return token;
}
// A total deadline includes DNS, TCP, TLS and response body; no redirects/retries.
export function requestJson(url, { method = 'GET', token, body, connectMs = 2000, timeoutMs = 5000, lookup } = {}) {
  url = endpoint(url);
  positive(connectMs, 2000, 'CONNECT_TIMEOUT', 60000); positive(timeoutMs, 5000, 'REQUEST_TIMEOUT', 60000);
  return new Promise((resolve, reject) => {
    const data = body === undefined ? undefined : JSON.stringify(body);
    if (data && Buffer.byteLength(data) > MAX_BODY) return reject(new Error('BODY_LIMIT'));
    let total, connect;
    const request = (url.protocol === 'https:' ? https : http).request(url, { method, agent: false, lookup,
      headers: { Accept: 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(data ? { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(data) } : {}) } }, response => {
      clearTimeout(connect);
      const chunks = []; let size = 0;
      response.on('data', chunk => {
        size += chunk.length;
        if (size > MAX_BODY) {
          clearTimeout(total); reject(new Error('RESPONSE_LIMIT')); request.destroy();
        }
        else chunks.push(chunk);
      });
      response.on('error', reject);
      response.on('end', () => {
        clearTimeout(total);
        if (response.statusCode < 200 || response.statusCode >= 300) return reject(new Error(`HTTP_${response.statusCode}`));
        try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')); } catch { reject(new Error('INVALID_RESPONSE')); }
      });
    });
    request.on('socket', socket => socket.once(url.protocol === 'https:' ? 'secureConnect' : 'connect', () => clearTimeout(connect)));
    request.on('error', error => { clearTimeout(total); clearTimeout(connect); reject(error); });
    connect = setTimeout(() => request.destroy(new Error('CONNECT_TIMEOUT')), Math.min(connectMs, timeoutMs));
    total = setTimeout(() => request.destroy(new Error('REQUEST_TIMEOUT')), timeoutMs);
    request.end(data);
  });
}
