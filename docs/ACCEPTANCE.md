# PR #13 acceptance and release closure

Final PR #13 decision: **READY_WITH_NON_BLOCKING_LIMITATIONS**; merged by
owner instruction as `9d30078`. The initial audit below is retained as history,
with its A-01 disposition corrected after publication-attribution review.
This is software acceptance, not production qualification or a human review.

## Blocking issues

**A-01 — CLOSED by owner residual-risk acceptance.** Attribution separated
material already public before this release from ordinary local path/account
metadata brought in by the earlier import. PR #13 did not introduce newly
identified sensitive values. No real credential or private research asset leak
was identified in the reviewed scope. Low-risk metadata remains historical;
it is not reclassified as a new PR #13 leak. Exact mappings remain local.
The owner accepted this residual risk and explicitly authorized merging PR #13.
No remote history rewrite or cache removal was required or performed.

Original finding (superseded as a merge blocker): the
published base and early PR trees retain personal path/host metadata subsequently
removed from the current tree. Deleting it in a later commit does not expunge
the earlier public objects. Exact values, locations and the full audit mapping
remain local; this report intentionally does not reproduce them. The reviewed
private-key marker was a synthetic redaction test, not a discovered key. No
credential value or private research result was identified in this review.

The owner-disposition path above closes A-01 without rewriting history.
A rewrite would affect existing main/PR ancestry and other
clones; it must not be improvised as part of a normal PR push. Hosted references
and cached copies require separate verification. GitHub documents the limits of
[history removal](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository).
No history rewrite, force push, remote deletion or support message was performed.

## Correctness issue resolved during acceptance

**A-02 / P0 — archive directory durability.** The matching-detail writer synced
the new date directory but not the parent entry linking it into the archive.
The sealed staging source could then be deleted before that link was durable.
The fix synchronizes newly created directory chains and their parents before
archive publication/source retirement. A POSIX injected parent-fsync failure
failed against the old implementation and passes after the fix: close rejects
and the sealed source remains available for recovery. Linux detail tests pass
7/8 with the Windows-refusal case skipped; Windows passes 6/8 with the two POSIX
durability cases skipped. Actual power-loss hardware qualification is separate.

## Deferred items triage

All 89 originally DEFERRED rows were mapped back to the complete local private
inventory and reviewed by purpose, dependencies and public substitutes. The
[machine-readable dispositions](../.project/deferred-triage.json) contain opaque
IDs, reasons and backlog links, never private names or research parameters.

| Disposition | Count | Acceptance meaning |
|---|---:|---|
| P0 | 0 | No additional correctness/security blocker identified among these excluded files |
| P1 | 0 | No missing file is necessary for a currently promised public workflow |
| P2 | 42 | Optional generic additions; future extraction requires separate contract review |
| REDUNDANT | 9 | Equivalent public workflows, tests or synthetic examples already exist |
| PRIVATE_ONLY | 28 | Research-specific orchestration, definitions or historical evidence stays private |
| NOT_PLANNED | 10 | Excluded/superseded workflow support is not a useful public migration target |

These counts do not hide A-01/A-02: those findings concern already-public
material and are tracked separately above. P1 priorities for the *next* strict
execution milestone are not missing promises of this bounded proxy release.
Original import categories remain in the parity inventory for provenance;
`acceptance_category` and the new triage file supersede its unresolved status.

## Audit coverage and findings

| Area reviewed | Finding / evidence |
|---|---|
| Entire PR history | Reviewed the base plus all seven incoming PR commits, 844 distinct blobs, deleted bundle/defaults, and subsequent acceptance changes. Historical findings persist only in earlier trees; current-tree clearance is not historical clearance |
| Research boundary | Compared excluded private blobs and mapped dependencies; four exact matches are explicitly synthetic contract examples already present in the public base, now REDUNDANT. Reviewed formulas, fixture labels and transferred module callers; no fitted weights, study results or private study entrypoints introduced |
| Public independence | Public imports resolve within this package; external data roots are explicit. The optional historical verifier executes operator-trusted source and is not a sandbox. Personal integration defaults fail closed |
| Gap-aware access | Strict certificate/artifact checks retained; exploratory intervals retain missing/recovery states and never become certified hours. Availability filtering and holdout cutoffs remain enforced |
| L2 continuity | Uses native reconstruction and predecessor state; strict replay checks trace/end-state identities. Exploratory recovery resets on ordinal/cycle breaks and carries verified cross-hour state, with no gap interpolation |
| Matching trades / BBO | Individual matches and BBO are distinct products; native units and IDs preserved, no sequence-completeness claim. Quote candidates require active connection, age, expiry and usable side; they are not guaranteed fills |
| Dashboard | Missing/invalid/future/stale timestamps, failure state, historical daily identity and pinned backtest bytes reviewed. Counts remain observations, not certification or proof of complete option-universe coverage |
| Execution/accounting | Finite-price/quantity guards and reduce/reverse accounting reviewed. Unlimited proxy capacity remains explicitly disclosed; strict economics/lifecycle are design-only |
| Install/config/examples | Locked independent installation, synthetic workflows, explicit external roots and Linux/Windows CI commands reviewed. No private service installer is required by default |
| License/dependencies | Root license unchanged; existing permissive/MPL dependency notices remain required. Current npm/Python vulnerability checks are point-in-time evidence, not a legal or perpetual security guarantee |

The OKX all-trades contract explicitly provides individual updates and contract
units for swaps, consistent with the adapter; see its
[official API specification](https://www.okx.com/docs-v5/en/#order-book-trading-market-data-ws-all-trades-channel).
No network smoke or production collector was run for this acceptance pass.

## Non-blocking limitations

- Experimental matching-detail capture is POSIX-only and requires operator-enforced
  single-writer ownership. There is no internal multiwriter lease or sustained
  production qualification. Archive iterators must be exhausted for row counts.
- Gap-aware exploratory data is incomplete by design; a valid interval does not
  prove exchange-wide completeness. BBO/individual-trade feeds are not guaranteed
  executable liquidity and must not be added to native totals as extra volume.
- The current execution proxy has no strict volume/depth/queue/partial-fill model
  or complete instrument economics. The [V1 design](STRICT_EXECUTION_V1.md) adds
  shared consumption budgets to the next milestone, without implementation here.
- Optional feature/statistical/CI conveniences remain in the bounded backlog.
- The unavailable factual specimen and OS-specific cases are explicit skips,
  never interpreted as passes. No prospective qualification or profitability
  inference follows from synthetic regression.

## Final-head verification protocol

Freeze source and Git HEAD after this closure change, then run the complete
Python suite and inspect every failure/skip. Verify both hosted OS jobs against
the same PR head; record actual checkout SHA as well as the event's head SHA.
The [verification record](VERIFICATION.md) specifies commands and distinguishes
historical results. Exact final-head results and run links are recorded in the
PR's final acceptance evidence and the local release verification artifact, so
recording evidence does not change the commit being tested. Any subsequent
source commit invalidates that final-head result and requires a new gate.

Even passing final regression does not clear A-01. Ready for Review is withheld
until the blocking boundary issue has an approved, verified disposition.
