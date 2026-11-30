import { endpoint, requestJson } from './http.mjs';

// AlertSink interface: send(event). Events are operational, never market facts.
export class ConsoleAlertSink {
  send(event) { console.log(JSON.stringify(event)); }
}
export class RecordingAlertSink {
  constructor() { this.events = []; }
  send(event) { this.events.push(structuredClone(event)); this.events = this.events.slice(-256); }
}
export class WebhookAlertSink {
  constructor(url, token) { this.url = endpoint(url); this.token = token; }
  send(event) { return requestJson(this.url, { method: 'POST', token: this.token, body: event }); }
}
