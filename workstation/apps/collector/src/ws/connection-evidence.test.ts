import { expect, it } from "vitest";
import { ConnectionEvidence, DisconnectPatterns, redactConnectionDiagnostic } from "./connection-evidence";

it("distinguishes observed closure origin while preserving unknown root cause and measured ages", () => {
  let now = 100;
  const evidence = new ConnectionEvidence("connection-1", () => now);
  evidence.event("WS_OPEN"); now = 110; evidence.observe("market"); evidence.observe("frame");
  now = 115; evidence.observe("pong"); now = 120;
  expect(evidence.event("WS_SUBSCRIBE_ACK")).toMatchObject({ connection_id: "connection-1", time_to_subscription_ms: 20 });
  expect(evidence.event("WS_CLOSE", { close_code: 1000 })).toMatchObject({ disconnect_origin: "REMOTE_CLOSE_FRAME", root_cause: "UNKNOWN",
    connection_lifetime_ms: 20, since_last_valid_data_ms: 10, since_last_pong_ms: 5 });
  const local = new ConnectionEvidence("local", () => now);
  local.event("WS_LOCAL_CLOSE_REQUEST", { reason: "PONG_TIMEOUT" });
  expect(local.event("WS_CLOSE", { close_code: 1006 })).toMatchObject({ disconnect_origin: "LOCAL", local_close_reason: "PONG_TIMEOUT", root_cause: "UNKNOWN" });
  const missing = new ConnectionEvidence("unknown", () => now);
  expect(missing.event("WS_CLOSE", { close_code: 1006 })).toMatchObject({ disconnect_origin: "UNKNOWN", since_last_pong_ms: null, connection_lifetime_ms: null });
});

it("bounds failure storms, preserves rejection delivery and isolates concurrent connections", () => {
  const a = new ConnectionEvidence("a", () => 0), b = new ConnectionEvidence("b", () => 0);
  let logs = 0;
  for (let i = 0; i < 10000; i++) if (a.event("WS_HEARTBEAT")) logs++;
  expect(logs).toBe(1);
  for (let i = 0; i < 100; i++) a.event("OTHER");
  expect(a.event("NORMALIZATION_REJECTED", { normalization_count: 42 })).toMatchObject({ normalization_count: 42, log_suppressed: true });
  expect(a.event("WS_ERROR", { error_code: "ECONNRESET" })).toMatchObject({ transport_error_code: "ECONNRESET" });
  expect(b.event("WS_CLOSE", { close_code: 1006 })).toMatchObject({ transport_error_code: null, disconnect_origin: "UNKNOWN" });
  expect(a.event("WS_CLOSE", { close_code: 1006 })).toMatchObject({ suppressed_events: expect.any(Number), root_cause: "UNKNOWN" });
  expect(a.event("WS_CLOSE")).toBeNull();
});

it("reports bounded recurring lifetime correlation without claiming a cause and redacts credentials", () => {
  const pattern = new DisconnectPatterns();
  for (let i = 0; i < 100; i++) pattern.observe(60000 + i);
  expect(pattern.observe(60000)).toMatchObject({ sample_count: 8, recurring_lifetime: true, interpretation: "TIMING_CORRELATION_ONLY" });
  const text = JSON.stringify(redactConnectionDiagnostic({ endpoint: "wss://user:secret@host/path?token=x", reason: "Bearer private password=hunter2", token: "hidden" }));
  for (const secret of ["secret", "private", "hunter2", "hidden", "host/path"]) expect(text).not.toContain(secret);
});
