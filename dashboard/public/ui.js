export const escape = value => String(value).replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
export const value = item => item == null ? '<span class="unknown">NOT_REPORTED</span>' : escape(typeof item === 'object' ? JSON.stringify(item) : item);
export const badge = state => `<span class="badge ${/FAIL|INVALID/.test(state) ? 'critical' : /STALE|DEGRADED|PARTIAL|INSUFFICIENT|NOT_COMPUTABLE/.test(state) ? 'warning' : /^(HEALTHY|ONLINE|PASS|MEASURED)$/.test(state) ? 'healthy' : 'unknown'}">${escape(state ?? 'UNKNOWN')}</span>`;
export const facts = object => `<dl>${Object.entries(object ?? {}).map(([key, item]) => `<dt>${escape(key.replaceAll('_', ' '))}</dt><dd>${value(item)}</dd>`).join('')}</dl>`;
export const panel = (title, body) => `<section class="panel wide"><h2>${escape(title)}</h2>${body}</section>`;
export function details(object) {
  if (object == null || typeof object !== 'object') return value(object);
  return Object.entries(object).map(([key, item]) => item && typeof item === 'object'
    ? `<details><summary>${escape(key.replaceAll('_', ' '))}</summary>${details(item)}</details>`
    : `<div class="evidence-row"><strong>${escape(key.replaceAll('_', ' '))}</strong> ${value(item)}</div>`).join('');
}
export function table(rows, columns) {
  if (!rows?.length) return '<p class="note">No indexed evidence available.</p>';
  return `<div class="table-wrap"><table><thead><tr>${columns.map(c => `<th scope="col">${escape(c.replaceAll('_', ' '))}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr>${columns.map(c => `<td>${value(row[c])}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
export function poll(endpoint, render, interval) {
  if (typeof document === 'undefined') return;
  async function update() {
    try {
      const response = await fetch(endpoint, { signal: AbortSignal.timeout(5000) });
      if (!response.ok) throw new Error('unavailable');
      const model = await response.json();
      // Keep the operator's expanded evidence open across refreshes.
      const open = [...document.querySelectorAll('details[open]')].map(d => d.querySelector('summary')?.textContent);
      document.querySelector('#dashboard').innerHTML = render(model);
      document.querySelectorAll('details').forEach(d => { d.open = open.includes(d.querySelector('summary')?.textContent); });
      document.querySelector('#connection').textContent = `Snapshot ${model.captured_at} · GET only`;
      document.body.classList.remove('offline');
    } catch { document.body.classList.add('offline'); document.querySelector('#connection').textContent = 'Dashboard disconnected · retained evidence is stale · host state UNKNOWN'; }
    finally { setTimeout(update, interval); }
  }
  update();
}
