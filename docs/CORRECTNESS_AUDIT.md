# Correctness audit

This is an evidence-based repair report, not a proof that all defects are absent.

| Finding and root cause | Before / after | Regression evidence |
|---|---|---|
| Fill inputs used comparisons that accept NaN; assumptions lacked validation | Nonfinite/invalid costs could create invalid fills; now rejected at construction/fill boundary, including overflow | `test_execution_boundaries.py`: initial 13 failing cases, then passing |
| OHLC and decision validation omitted finite/positive checks | Invalid prices/volume/scales could enter simulation; now rejected; intent normalized to enum | Additional 14 failing cases reproduced before repair |
| Dashboard inferred recovery from recent traffic despite explicit FAILED state | Fatal worker displayed active; now FAILED remains authoritative | New failing `fatal worker remains` regression, then passing; old incorrect expectation replaced |
| Detail discovery age accepted negative ages; date rendering accepted numbers outside JavaScript's date range | Future discovery could appear fresh and malformed timestamps could crash the panel; now stale/unavailable or an unknown timestamp | Two failing dashboard regressions reproduced before repair |
| Option candidate used arithmetic comparisons on unvalidated clocks | NaN decision time bypassed stale/future rejection; finite clocks/age now required | `test_option_candidate_rejects_nonfinite_clocks` failed before repair |
| Option metadata checked only positivity | Infinite strike/contract size accepted; finite numeric metadata now required | Node nonfinite metadata regression failed before repair |
| Detail timestamp coercion treated boolean `true` as one millisecond | Malformed protocol timestamps were accepted; only numeric/string integer timestamps now pass | Boolean metadata/quote regressions failed before repair |
| Missing standalone gap access | Valid committed intervals discarded with failed hours; public reader now retains verified subintervals and explicit exclusions | Ten synthetic native-reader tests, including mutations, recovery and cross-hour seeds |
| Endpoint/lifecycle drift from source fixes | Supplemental OKX connection used retired port; storage renewal used wrong process identity; status permissions set after publication | Source regressions migrated; production checks retained |
| Public shell and fixture portability | Personal paths and historical host source bundles remained; explicit arguments/PATH and current generic harness replace them | Boundary scan and behavioral canary tests |
| Boundary scanner compared resolved files with an unresolved root | Windows CI short-path aliases falsely appeared to escape; scan root is now canonicalized | New failing noncanonical-root regression, plus unchanged traversal rejection |

Accounting audit exercised partial reductions and reversals. Entry fees are
allocated exactly once and total trade net PnL matches ledger cash after closure.
The offline four-strategy example also uses the event engine's independent signed
inventory/cash/fee/equity reconciliation. No accounting formula was rewritten
where evidence showed the existing behavior was correct.

Data/replay regression covers timestamps, order, duplicates/conflicts, immutable
snapshots and causal boundaries. Existing generic model/research tests cover
lineage, fit/split boundaries and evidence gates. This run does not independently
requalify every research methodology. Newly extracted exploratory data cannot
issue a PASS certificate or grant OOS authority.

Execution remains a price proxy, not an exchange matching engine. Quantity limits,
partial market fills, queues, impact, strict candle paths, funding and borrowing
are unsupported in the baseline. Missing marks and open terminal positions must
not be interpreted as liquidatable equity. Matching detail uses one writer per
root; multiwriter ownership and Windows durable publication remain backlog items.
