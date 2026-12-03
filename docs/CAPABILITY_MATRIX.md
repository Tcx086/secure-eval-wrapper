# Capability matrix

Labels describe software scope. They do not confer production qualification.

PR #13 was accepted with non-blocking limitations and merged; historical
metadata received owner residual-risk acceptance after attribution review.
See [acceptance](ACCEPTANCE.md). The new opt-in execution slice is scoped below.

| Capability | Status | Boundary / evidence |
|---|---|---|
| Typed ingestion, verified snapshots, duplicate/conflict checks | IMPLEMENTED | Python regression; immutable facts remain authoritative |
| Binance/OKX/Bybit trade and exact-L2 adapters | IMPLEMENTED | Synthetic adapter/reconstruction tests; network availability varies |
| Strict native certificate reading | IMPLEMENTED | Certificate/artifact/continuity gates remain mandatory |
| Gap-aware Trade/L2 reading | BOUNDED | Verified observed subintervals; EXPLORATORY, no OOS promotion |
| Matching trades and option BBO | EXPERIMENTAL | Separate schema, raw wire retention, no invented continuity |
| Matching-detail durable capture on Windows | UNSUPPORTED | POSIX directory fsync required; explicit refusal |
| Matching-detail archive readers | BOUNDED | Sealed gzip + hashes; exhaust iterator for row-count verification |
| Durable spool, compaction, recovery | IMPLEMENTED | Existing safety gates retained; host qualification separate |
| Causal event replay | IMPLEMENTED | Availability cohorts, bounded sources, causal provenance |
| Generic factors/models/research gates | IMPLEMENTED | No private hypotheses, weights or strategies |
| Teaching strategies and combined portfolio | SYNTHETIC_ONLY | Full offline workflow and accounting reconciliation |
| Price-proxy execution | BOUNDED | Fixed fee/slippage; delayed fresh trade proxy or explicit candle reference |
| Shared native-depth market/limit IOC and partial fills | BOUNDED | `CONSERVATIVE_L2_IOC_V1`; one capacity budget across strategies/orders; no snapshot/recovery refill; explicit linear metadata, fee-only ledger |
| Strict candle fills, intrabar path, resting queue and impact | UNSUPPORTED | See backlog; never inferred from IOC or proxy fills |
| Funding/borrowing/full round-trip instrument economics | UNSUPPORTED | Not included in baseline ledger |
| Research shadow artifacts | BOUNDED | Not real prospective qualification or live readiness |
| Real prospective shadow / paper account | NOT_QUALIFIED | No sustained forward evidence in this release |
| Collector daily history and source health | IMPLEMENTED | Read-only; stale/missing/failed are explicit |
| Research artifact dashboard | BOUNDED | Hash-bound display, not semantic replay |
| Standalone Linux service tooling | BOUNDED | Operator-owned admission/configuration; no automatic deployment |
| External personal acquisition integration | UNSUPPORTED | Private deployment removed; optional adapter fails closed |
| 24-hour / 7-day production operation | NOT_QUALIFIED | No new production evidence; synthetic tests are insufficient |
| Live order submission | UNSUPPORTED | Deliberately outside this edition |

Strict Execution Engine V1 has an [implemented IOC slice](STRICT_EXECUTION_V1.md).
Complete lifecycle and round-trip economics remain future work. The default
proxy is unchanged; strict outputs explicitly mark incomplete economics.
All 89 original deferred items now have explicit
[acceptance dispositions](../.project/deferred-triage.json); no file-level parity
claim is made. Matching-detail directory creation/publication now syncs parent
entries before retiring its staging source; actual power-loss qualification and
internal writer exclusion remain unestablished.
