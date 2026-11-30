# Changelog

## Unreleased

- Extract verified strict and exploratory Trade/L2 reading into `backtest.data_access`.
- Port OKX TLS endpoint, continuous-renewal identity/status and dashboard history fixes.
- Add distinct matching-trade/option-BBO collection, readers and dashboard projections.
- Reject invalid execution numbers and OHLC values; retain explicit failed worker state.
- Add offline strategy/portfolio workflow and hash-bound dashboard inspection.
- Remove personal deployment snapshots/defaults; keep optional external adapters fail-closed.
- Update vulnerable Node locks; add cross-platform CI, boundary and documentation checks.

No production qualification, profitability or live-trading claim is made.
