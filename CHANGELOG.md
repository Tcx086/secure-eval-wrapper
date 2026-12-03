# Changelog

## Unreleased

- Start opt-in conservative native L2 IOC execution with shared capacity across strategies and successive orders, partial fills, Decimal fee accounting and replay checkpoints.
- Retain unavailable valuations and incomplete-economics labels; keep default proxy behavior.
- Close A-01 by owner residual-risk acceptance after attribution review; merge PR #13.
- Restore green Linux/Windows main CI after updating the Workstation ws dependency.

- Persist matching-detail directory parents before archive retirement; retain staging on sync failure.
- Complete deferred-item acceptance triage and strict execution V1 design.

- Extract verified strict and exploratory Trade/L2 reading into `backtest.data_access`.
- Port OKX TLS endpoint, continuous-renewal identity/status and dashboard history fixes.
- Add distinct matching-trade/option-BBO collection, readers and dashboard projections.
- Reject invalid execution numbers and OHLC values; retain explicit failed worker state.
- Add offline strategy/portfolio workflow and hash-bound dashboard inspection.
- Remove personal deployment snapshots/defaults; keep optional external adapters fail-closed.
- Update vulnerable Node locks; add cross-platform CI, boundary and documentation checks.

No production qualification, profitability or live-trading claim is made.
