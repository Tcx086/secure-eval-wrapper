# Capability matrix

Labels describe software scope. They do not confer production qualification.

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
| Strict candle fills, intrabar path, queue, impact, partial fills | UNSUPPORTED | See backlog; never inferred from proxy fills |
| Funding/borrowing/full round-trip instrument economics | UNSUPPORTED | Not included in baseline ledger |
| Research shadow artifacts | BOUNDED | Not real prospective qualification or live readiness |
| Real prospective shadow / paper account | NOT_QUALIFIED | No sustained forward evidence in this release |
| Collector daily history and source health | IMPLEMENTED | Read-only; stale/missing/failed are explicit |
| Research artifact dashboard | BOUNDED | Hash-bound display, not semantic replay |
| Standalone Linux service tooling | BOUNDED | Operator-owned admission/configuration; no automatic deployment |
| External personal acquisition integration | UNSUPPORTED | Private deployment removed; optional adapter fails closed |
| 24-hour / 7-day production operation | NOT_QUALIFIED | No new production evidence; synthetic tests are insufficient |
| Live order submission | UNSUPPORTED | Deliberately outside this edition |
