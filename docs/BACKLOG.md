# Next engineering work

Each item needs a separate design review and synthetic regression suite before
any production claim. No live order permissions are added by this backlog.

| Priority / problem and motivation | Dependencies / proposed interface | Acceptance and verification | Known risks |
|---|---|---|---|
| P1 strict candle execution; caller reference prices are not executable evidence | Immutable bars and decision clocks; `CandleExecutionPolicy.resolve(order, bar)` returning fill/reject/ambiguous | Reject pre-arrival fills; enumerate both intrabar paths; golden tests for gaps and simultaneous stop/target | OHLC cannot identify the actual path |
| P1 volume constraints and partial fills; price proxy ignores capacity | Explicit quantity denomination, market volume, participation policy; `FillResult(fills, remaining, reason)` | Conservation of order quantity/fees across partial fills; zero/unknown volume rejects; analytical examples | Reported volume may not be accessible liquidity |
| P1 L2 depth walking and order latency | Verified book epoch and available time; `DepthExecutor.execute(arrival, trusted_book)` | Walk only visible depth; reject stale/gappy books; sweep conservation; replay deterministic by cohort | Hidden liquidity and adverse selection unobserved |
| P1 complete round-trip economics | Instrument metadata, fee schedule versions, funding/borrow observations; `CostLedger.accrue(event)` | Separate entry/exit fees, funding, borrow, currency conversion; analytical long/short/reversal fixtures | Calendars, FX and inverse contracts change denomination |
| P2 limit order lifecycle and queue models | Partial fills, cancellation/replace clocks, explicit queue policy; `OrderState.transition(event)` | Cancellation races, queue-ahead conservation, no fill before arrival; property tests | L2 does not reveal individual queue positions |
| P2 impact and capacity | Depth executor, participation constraints and calibration provenance; `ImpactModel.quote(request, state)` | Synthetic bounds plus independently held-out calibration; sensitivity reports | Model error cannot be represented as observed execution |
| P2 calendars and sessions | Versioned exchange calendars; `Calendar.is_open(instant, instrument)` | DST, holiday, expiry, breaks and missing-session tests | Venue-specific changes require versioning |
| P2 real prospective shadow | Frozen preregistration, inspection log, immutable feed lineage; `ShadowSession.consume(event)` | Prospectively timestamped data, no holdout reuse, outages retained, fixed terminal verdict rules | A short smoke run is not prospective qualification |
| P2 paper trading | Order lifecycle, ledger, kill switch, sandbox adapters; `PaperBroker.submit(intent)` | Offline end-to-end reconciliation before any public-feed paper session; no credential path to real orders | Users may mistake paper outcomes for fillability |
| P2 external engine integration | Adapter schema, event clocks, fee/position parity suite | Same fixture yields matched inventory/cash under declared model; reject missing semantics | External engines may use different bar timing |
| P2 portable detail durability and ownership | POSIX archive writer, exclusive process lease and Windows durable rename design | Multiwriter rejection, crash/fault injection at every publication step, archive replay parity | OS durability primitives differ; do not silently ignore fsync |
| P2 public upstream / private downstream | Stable interfaces, release provenance, contract tests | Private consumer imports versioned public packages in a separate authorized change | Never merge private history or include private experiments |
| P3 legacy wrapper evaluation | Read-only historical paper/PostgreSQL/guarded-live inventory | Design comparison only; identify reusable interfaces and isolation requirements | Old account permissions and mutable DB assumptions must not return |

Generic utilities still deferred in the parity inventory require dependency and
semantic review before promotion. Existing public factor/statistical modules
should be reused before adding a second research engine.
