import type { OrderBookQualitySnapshot } from "@oml/shared";
import type { WsLiveSmokeReport, WsLiveSmokeVenueReport } from "./live-smoke-runner";

const diagnosticWarning =
  "This is a bounded live WebSocket smoke diagnostic. It is not a venue promotion, not a long canary, and not trading evidence.";

export function renderWsLiveSmokeMarkdown(report: WsLiveSmokeReport): string {
  const lines = [
    "# Phase 6 WebSocket Live Smoke Report",
    "",
    `> ${diagnosticWarning}`,
    "",
    "## Runtime Window",
    "",
    `- Started: ${report.startedAt}`,
    `- Finished: ${report.finishedAt}`,
    `- Duration: ${report.durationMs} ms`,
    `- Stop reason: ${report.stopReason}`,
    "",
    "## Scope",
    "",
    `- Venues: ${report.requestedVenues.join(", ")}`,
    `- Symbols: ${report.requestedSymbols.join(", ")}`,
    `- Max runtime: ${report.guardrails.maxRuntimeMs} ms`,
    `- Max messages: ${report.guardrails.maxMessages}`,
    "",
    "## Guardrails",
    "",
    `- Requires: ${report.guardrails.confirmEnvRequired}`,
    `- CI override: ${report.guardrails.ciOverrideRequired}`,
    `- Hard runtime cap: ${report.guardrails.hardMaxRuntimeMs} ms`,
    `- Private APIs: ${report.guardrails.privateApis ? "enabled" : "disabled"}`,
    `- Account streams: ${report.guardrails.accountStreams ? "enabled" : "disabled"}`,
    `- REST bootstrap: ${report.guardrails.restBootstrap ? "enabled" : "disabled"}`,
    `- Raw payload persistence: ${report.guardrails.rawPayloadPersistence ? "enabled" : "disabled"}`,
    `- Long-running collector: ${report.guardrails.longRunningCollector ? "enabled" : "disabled"}`,
    "",
    "## Venue Summary",
    "",
    "| Venue | Connected | Messages | Book normalized | Trade normalized | Normalization errors | REST bootstrap | Buffered deltas | Aligned deltas | Sequence gaps | Crossed books | Stale books | Quality |",
    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ...report.venues.map(renderVenueSummaryRow),
    "",
    ...report.venues.flatMap(renderVenueDetails),
    "## Payload Policy",
    "",
    "No raw WebSocket frames, raw REST payloads, JSONL, parquet, or CSV message data are included in this report."
  ];

  return `${lines.join("\n")}\n`;
}

export { diagnosticWarning as wsLiveSmokeDiagnosticWarning };

function renderVenueSummaryRow(venue: WsLiveSmokeVenueReport) {
  return [
    venue.exchange,
    venue.connected ? "yes" : "no",
    String(venue.messagesReceived),
    String(venue.bookMessagesNormalized),
    String(venue.tradeMessagesNormalized),
    String(venue.normalizationErrors),
    `${venue.restBootstrapSucceeded}/${venue.restBootstrapRequests}`,
    String(venue.bootstrapBufferedDeltas),
    String(venue.bootstrapAlignedDeltas),
    String(venue.sequenceGaps),
    String(venue.crossedBooks),
    String(venue.staleBooks),
    venue.venueDataQuality.status
  ].join(" | ").replace(/^/, "| ") + " |";
}

function renderVenueDetails(venue: WsLiveSmokeVenueReport) {
  return [
    `## ${venue.exchange} Details`,
    "",
    `- Market type: ${venue.marketType}`,
    `- Symbols: ${venue.symbols.join(", ")}`,
    `- Subscribe acknowledgements: ${venue.subscribeAcks}`,
    `- Reconnects: ${venue.reconnects}`,
    `- REST bootstrap requests: ${venue.restBootstrapRequests}`,
    `- REST bootstrap succeeded: ${venue.restBootstrapSucceeded}`,
    `- REST bootstrap failed: ${venue.restBootstrapFailed}`,
    `- Buffered Binance deltas: ${venue.bootstrapBufferedDeltas}`,
    `- Aligned Binance deltas: ${venue.bootstrapAlignedDeltas}`,
    `- Dropped Binance deltas: ${venue.bootstrapDroppedDeltas}`,
    `- Bootstrap alignment failures: ${venue.bootstrapAlignmentFailures}`,
    `- Connection errors: ${venue.connectionErrors.length}`,
    `- Final venue quality status: ${venue.venueDataQuality.status}`,
    "",
    "### Final Book Quality",
    "",
    renderBookQualityTable(venue.finalBookQuality),
    "",
    "### Notes",
    "",
    ...(venue.notes.length > 0 ? venue.notes.map((note) => `- ${note}`) : ["- None"]),
    ""
  ];
}

function renderBookQualityTable(rows: readonly OrderBookQualitySnapshot[]) {
  if (rows.length === 0) {
    return "No final book quality snapshots were produced.";
  }

  return [
    "| Symbol | Status | Bid levels | Ask levels | Best bid | Best ask | Spread bps | Sequence gap | Reason codes |",
    "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ...rows.map((row) =>
      [
        row.symbol,
        row.status,
        String(row.bidLevels),
        String(row.askLevels),
        formatNullableNumber(row.bestBid),
        formatNullableNumber(row.bestAsk),
        formatNullableNumber(row.spreadBps),
        row.sequenceGap ? "yes" : "no",
        row.reasonCodes.length > 0 ? row.reasonCodes.join(", ") : "none"
      ]
        .join(" | ")
        .replace(/^/, "| ") + " |"
    )
  ].join("\n");
}

function formatNullableNumber(value: number | null) {
  return value === null ? "n/a" : String(Number(value.toFixed(8)));
}
