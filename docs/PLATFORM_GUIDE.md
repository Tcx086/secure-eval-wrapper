# Public platform guide

This guide describes the checked-in public implementation. Code availability,
synthetic correctness tests and sustained production qualification are separate.
See [capabilities](CAPABILITY_MATRIX.md), [verification](VERIFICATION.md) and
[development backlog](BACKLOG.md).

## Quick start and installation

Follow the [root installation instructions](../README.md). Use Python 3.11 and
Node 22.23.2 for the reproducible CI baseline. Node's exact pin is also part of
Linux release admission; changing it requires a new verified release. Windows
PowerShell may require `npm.cmd`. No Docker, database service, credentials or
exchange account is required for offline work. Dependency locks are committed.

Run from the repository root after activating the environment:

```sh
python -m examples.workflow --output ../offline-workflow
node dashboard/research-server.mjs --research-root ../offline-workflow
```

Open `http://127.0.0.1:8788`. The example verifies landed synthetic Parquet bytes,
freezes a snapshot, replays availability cohorts, runs moving-average, momentum,
mean-reversion and signed-trade-imbalance strategies together, reconciles their
accounts, writes immutable artifacts and indexes them for the read-only dashboard.
Each output directory must be new. All parameters are educational constants.
The last positions remain open and marked; terminal liquidation is not implied.

## Architecture and data access

`workstation/` contains exchange adapters and normalized contracts. `runtime/`
owns bounded workers, spool acknowledgment, process ownership, recovery and
capture lifecycle. `backtest/discovery/data/` contains verified factual storage,
snapshots, quality assessment, L2 reconstruction and certification.
`backtest/replay/` handles causal event streams. `backtest/factors/`, `alpha/`,
`validation/`, `engine/` and `portfolio/` provide generic research machinery.
`backtest.data_access` provides read-only native dataset access. Dashboards
project artifacts and statuses; they are not certification authorities.

Immutable Parquet plus verified commit metadata is authoritative. DuckDB and
SQLite indexes retain their existing catalog roles. A rebuilt index cannot
manufacture missing factual files or qualify an interrupted capture.

## Data sources and schemas

| Product | Identity and units | Limits |
|---|---|---|
| Aggregate trade | Native aggregate ID; venue adapter quantity semantics | Not an individual match or an L2 delta |
| OKX matching trade | `trades-all`, native trade ID, optional `seqId`; quantity in contracts | IDs alone do not prove transport completeness; convert contracts only with instrument metadata |
| Binance matching trade | `@trade`, trade ID, base-currency amount | No invented exchange sequence; non-execution zero-size notices stay transport evidence |
| Deribit option BBO | Instrument, expiry, strike, option type, contract size, currencies, bid/ask price and amount | Missing side stays missing; quote sequence continuity is not proven |
| Exact L2 | Snapshot/delta, native sequence fields, recovery cycle and local ordinal | Requires venue-specific reconstruction; BBO is not exact L2 |

The native observation schemas are in `backtest.discovery.data.models` and
`schema`; exact L2 schemas are in `l2_persistence`. Matching detail uses separate
versioned raw+normalized JSONL envelopes and gzip receipts. Its existing
`factory-market-detail-*` schema identifiers are retained for compatibility;
they do not imply private research authority.

Official source references: [OKX API](https://www.okx.com/docs-v5/en/),
[OKX WebSocket port migration](https://www.okx.com/docs-v5/log_en/),
[Binance derivatives](https://developers.binance.com/docs/derivatives),
[Deribit API](https://docs.deribit.com/). Endpoint availability and regional access
must be checked independently of synthetic tests.

## Acquisition, storage and compaction

Use `configure.py --profile trades|l2 --data-root <external-directory> --output
<local-config>` and the explicit bounded commands in the README. Do not lower
free-space floors to get a smoke test to pass. Reconnection, failed workers,
backpressure, spool durability, source identity and sequence gaps remain visible.
Preserve exchange event, receipt and availability timestamps independently.

Spool acknowledgment follows durable writes. Commit receipts and hashes qualify
reader inputs. Compaction follows verified lineage and retirement rules; it is
not an age-based deletion policy. Recovery must not silently resolve conflicting
records. Keep runtime state and data outside the checkout.

The optional matching-detail collector has a **POSIX-only durable writer**.
Windows construction fails before capture because Node cannot provide its
required directory fsync. Normalization and archive reading remain portable.
On Linux create an external JSON configuration:

```json
{"schema_version":"factory-market-detail-config-v1","root":"/absolute/new/data-root","max_runtime_ms":60000}
```

```sh
mkdir -p /absolute/new/data-root
flock --nonblock /absolute/new/data-root/owner.lock node runtime/market-detail/collector.mjs /absolute/config.json
```

This explicitly connects to public endpoints. Keep the default 50 GiB free-space
floor. Use one writer per data root: every launcher must use the same external
lock, including during recovery. The library does not enforce process ownership;
direct or differently locked concurrent writers are unsupported. Optional Linux storage UUID verification
must identify the intended filesystem. `DASHBOARD_MARKET_DETAIL_STATUS` selects
its `status.json` for Collector Overview and Sources. Archive readers expose
raw envelopes through `iter_envelopes` and explicit products through
`iter_records` in `backtest.discovery.data.market_detail`. Consume iterators to
completion so terminal row-count verification runs. Unsealed files are excluded.

For an optional bounded network/normalization check (no archive or certification),
run `node examples/market_detail_smoke.mjs --allow-network --output ../public-smoke.json`.
It opens public OKX/Binance matching-trade feeds and one Deribit option quote,
uses at most 20 seconds per WebSocket, and exits unsuccessfully if a product was
not observed or rejected normalization. No API key or trading account is used.
The default offline examples and CI never invoke this network command.

## Quality, certification and gaps

Quality assessments, durable receipts and PASS certificates have distinct roles.
Neither a successful process exit nor an artifact hash alone proves continuous
market capture. Missing, conflicting or unavailable evidence must stay explicit.

```python
from backtest.data_access import load_certified

data = load_certified(
    ['binance/BTCUSDT/perpetual_trades'],
    '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z',
    root='/absolute/read-only-replica', mode='ALLOW_GAPS')
print(data.coverage)
for unit in data.units:
    table = data.rows(unit, joint=False)
```

Default mode is `STRICT_NATIVE_PASS`. `ALLOW_GAPS` recovers verified committed
intervals; it does not interpolate or issue certificates. Coverage is classified
`EXPLORATORY` even when some hours are certified. A recovered unit has no
certificate hash. Its usable intervals, exclusions, missing percentage and
certified duration are reported separately. Trade identity is never relabeled
as an exchange completeness proof. For joint studies, only shared coverage of
the requested lanes is eligible. `joint=False` uses the unit's own intervals.

The optional `verifier_source` / `verifier_manifest` arguments select a reviewed
historical verifier instead of changing current certification rules. This runs
that verifier's Python code in a subprocess: the manifest checks listed source
hashes but is not a sandbox for untrusted code. Omit these arguments for current
public contracts.

L2 continuity crosses an hourly boundary only with a verified predecessor state.
Recovery cycles and gaps require a fresh reconstructible snapshot. Binance
bootstrap deltas are retained while waiting for the snapshot. Reader hashes are
rechecked before use, including predecessor artifacts. Never let rolling windows
bridge separate `data.segments`. Exploration exposes data: journal that exposure
in your experiment accounting and do not reuse it as untouched OOS evidence.
The loader deliberately does not grant OOS or promotion authority.

```sh
python -m examples.gap_research --output ../synthetic-gaps
```

This creates synthetic native-format receipts to exercise recovery. It writes
no PASS certificates and is never real acquisition evidence.

## Causal replay, factors and strategies

Event replay orders observations by availability, not just exchange event time.
Equal-time cohorts are processed together. Decisions bind visible event IDs and
maximum input time. Arrival scheduling resolves a fresh trade-price proxy later;
missing or unhealthy execution data produces a rejection. Checkpoint replay is
bounded and deterministic; it is not arbitrary object deserialization.

```sh
python -m backtest.factors.example --output ../factor-example
python -m backtest.replay.example --output ../event-example
python -m examples.safety_boundaries
```

The factor example demonstrates declared dependencies and availability. The
workflow's `EducationalStrategy` is a complete event-strategy implementation:
`describe`, `reset`, `on_cohort`. The candle interface remains `on_frame` through
an explicit external registry. See `python -m backtest.run --help`.
Signed-trade imbalance in the workflow is not L2 Cont OFI. Generic L2 projections
are available through `backtest.data_access.book.replay_hour`.

## Research validation and shadow

Generic discovery/alpha modules include split accounting, target maturity,
multiple testing, diagnostics, model-fit boundaries, lineage and governed
candidate evidence. Registered experiments and fitted private assets are not
included. Use `backtest.validation` evidence gates; a demo result never satisfies
an untouched holdout or prospective requirement. Shadow modules inspect bounded
research evidence. `SHADOW_PASSED` is not live readiness. No account or order
submission interface is provided.

## Execution assumptions and portfolio accounting

The baseline fill simulator applies adverse fixed-bps slippage and a fee to each
fill. It rejects nonfinite/nonpositive inputs and arithmetic overflow. Market
frames reject nonfinite or nonpositive OHLC and negative/nonfinite volume.
Decision notional scales must be finite and positive.

Entry fees reduce cash immediately. Partial reductions allocate the remaining
entry fee proportionally; closing realizes signed price PnL minus the exit fee.
Reversal closes the old position and opens the opposite side, each with its own
fee. Equity is initial equity plus realized cash PnL plus marked unrealized PnL.
The event engine independently reconciles signed fill inventory, cash and fees.
The ledger's fallback mark is entry price when no mark exists; it does not prove
a liquid or current market. Event replay separately tracks freshness.

The candle interface accepts a caller-supplied reference price. It cannot prove
that this price was executable or resolve intrabar path ambiguity. Neither engine
implements queue position, depth walking, partial market fills, volume limits or
market impact. Fee/slippage inputs do not include funding or borrowing costs.
The safety example intentionally shows that very large valid quantities still
fill in the price proxy: this demonstrates an unsupported constraint.

## Dashboard and Linux deployment

Collector and Research dashboards bind loopback and default to read-only HTTP.
Unknown counters stay unknown; stale records cannot become live health. Explicit
FAILED workers remain failed even if a recent event exists. Daily history reads
one bounded UTC day and does not replace current session health. Research event
backtests check indexed manifest/metric hashes and label synthetic execution;
display is not scientific recomputation.

Linux service/harness templates are advanced tools requiring explicit root-owned
configuration, release/build identity, storage admission, clock health, process
ownership and finite leases. Unit tests do not qualify a host. The author's
external MCE deployment is excluded: its consumer is an unconfigured optional
adapter and fails closed if active external units require it. A standalone
collector does not need that service. Do not install a shared-host maintenance
policy without reviewing all protected units. No service is deployed by tests.

## API reference and troubleshooting

| Interface | Purpose |
|---|---|
| `ObservationEnvelope`, `LandingBatch`, `ParquetLandingLayer.land` | Typed immutable ingestion |
| `freeze_dataset_snapshot`, `verify_dataset_snapshot` | Pinned factual dataset |
| `load_certified`, `CertifiedData.rows`, `segments_for` | Strict/exploratory native reading |
| `EventReplaySource`, `EventBacktestEngine`, `ReplayConfig` | Causal event replay |
| `ExecutionAssumptions`, `ExecutionSimulator.fill` | Bounded price proxy |
| `Ledger`, `BacktestEngine.execute_arrival` | Position and fee accounting |
| `market_detail.iter_records`, `diagnose_records`, `execution_quote` | Explicit products, bounded duplicate/conflict diagnostics, BBO candidate only |

Missing native contracts: select the correct replica root. Empty strict coverage:
inspect exclusions instead of disabling certification. Path budget rejection on
Windows: use a short external data/temp root. Directory fsync unsupported: use
Linux for matching-detail capture. No dashboard rows: pass the generated output
root, not its nested artifact folder. Node pin mismatch: use the pinned version,
rebuild and regenerate release evidence. Storage admission errors: fix the
filesystem/identity/free-space issue; do not suppress the check.
