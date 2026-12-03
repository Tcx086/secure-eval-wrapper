# Open edition implementation status

## Strict execution V1: first bounded slice

`CONSERVATIVE_L2_IOC_V1` is opt-in and implemented on the existing native book,
causal replay and portfolio ledger. Strategies and successive IOC orders share
one remaining-depth budget; snapshots/recovery never recreate spent capacity.
Explicit linear instrument units, lot/tick/multiplier, depth walking, partial
fills, fees, shared capital, idempotent receipts and checkpoint conservation are
covered by synthetic tests. The default proxy stays unchanged.

Local strict tests: 33 passed; affected replay/engine suite: 159 passed.
Final exact-HEAD full CI evidence will be recorded
in the implementation PR. Do not infer full-suite completion from focused tests.
Run `python -m examples.strict_execution` for the two-strategy conservation example.
Missing/stale valuation stays unavailable; full-net performance is masked because
funding/borrow/settlement/FX are incomplete. Candle/queue/full lifecycle work is
still in the [design and capability boundaries](STRICT_EXECUTION_V1.md).

## Post-merge dependency maintenance

PR #13 merged as `9d30078`. Its Linux/Windows functional checks passed, but
the newly indexed GHSA-37g9-w4hg-h9qr advisory failed the unchanged low-threshold
workstation audit. The collector now requires patched `ws >=8.23.1` within
major 8 and the lockfile pins 8.23.1. PR #14 merged as `240f867`; its exact main
commit passed Linux and Windows in
[run 47031888512](https://github.com/Tcx086/secure-eval-wrapper/actions/runs/47031888512).
The previous exact-HEAD acceptance below remains a historical checkpoint.

## Merged parity revision (PR #13)

Final acceptance is **READY_WITH_NON_BLOCKING_LIMITATIONS**. A-01 closed after
publication-attribution review and owner residual-risk acceptance; the owner
subsequently instructed merging PR #13. The
archive parent-directory durability defect found during acceptance is fixed
and regression-tested. All 89 deferred items are dispositioned; strict
execution V1 was design-only at this historical checkpoint. See [acceptance](ACCEPTANCE.md) and
[design](STRICT_EXECUTION_V1.md). Final exact-HEAD regression evidence is
recorded in PR #13 after source freeze; earlier counts below are historical.

Strict/exploratory data access, matching trades and option BBO, acquisition
renewal fixes, explicit dashboard health and the offline strategy workflow are
implemented within the [documented limits](CAPABILITY_MATRIX.md).
Full Python regression passed: 1,772 tests, 4 platform/fixture skips and 10
subtests. Runtime 314, Workstation 323 and Dashboard 141 tests passed.
The L2 path follow-up passed 99 affected tests; final implementation CI passed
on Linux and Windows in [PR #13](https://github.com/Tcx086/secure-eval-wrapper/pull/13).
See [verification](VERIFICATION.md) for cross-platform checks and publication
status, and [parity](PARITY_REPORT.md) for deferred extraction decisions.

## Previous published baseline

The counts below belong to the previous release. Current parity work is recorded
in [verification](VERIFICATION.md), [parity](PARITY_REPORT.md) and the
[capability matrix](CAPABILITY_MATRIX.md). Deferred utility extraction and
production qualification remain open.

## Completed in the previous release

- Clean-snapshot infrastructure import; no private Git history or real campaigns.
- Portable Trade/L2 profiles, explicit capture configuration and portable V2 interpreters.
- Offline landing/snapshot/replay, factor and event-backtest examples.
- Fresh environment installation and isolated import from the final checkout.
- Setup/demo: 5 passed. Full Python regression: 1713 passed, 4 skipped across initial run and repaired-tail run; all 1717 current tests accounted for.
- Runtime: 312 passed, 1 Linux-only test skipped on Windows.
- Workstation: 323 passed. Read-only dashboard: 127 passed.
- Bounded OKX public L2 smoke: 141 facts persisted, zero sequence mismatches,
  capture and maintenance PASS, pending spool cleared. Readiness remains
  PENDING_VALIDATION; this is not sustained capture certification.
- Final sibling checkout prepared; explicit file inventory and credential-pattern checks passed.
- English/Chinese instructions, locked dependencies, offline CI and public/private boundary.

## Publication and hosted verification

- Published in [PR #12](https://github.com/Tcx086/secure-eval-wrapper/pull/12).
- [Ubuntu CI](https://github.com/Tcx086/secure-eval-wrapper/actions/runs/46450909731) passed on implementation commit `0f13295189778adf603bf3cb2dace7e9ab9c9f17`: clean installation, builds, setup/demo, targeted Python data/replay checks, workstation, runtime and dashboard.
- Full Python regression was performed locally on Windows; hosted CI runs the documented targeted subset.

## Unestablished claims

Production Linux qualification, 24h/7d certification and trading profitability
are not established. No order submission is provided. Raw smoke data and local
test outputs remain outside Git. See `.project/verification.json` for the
aggregate evidence. Legacy guarded-live phase counts do not describe this edition.
