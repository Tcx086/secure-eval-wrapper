# Verification record — 2026-11-30

## Main closure and strict IOC slice — 2026-12-02

PR #13 merged as `9d30078fea1c5ad70ca392bce26fd4afb460f9d7` after owner
residual-risk acceptance. Its first main CI failed only the unchanged Workstation
dependency audit after GHSA-37g9-w4hg-h9qr was indexed. PR #14 updated ws to 8.23.1.
Main commit `240f86769285a8fe24b94fe33f56e27ccc93004e` passed both operating systems
in [run 47031888512](https://github.com/Tcx086/secure-eval-wrapper/actions/runs/47031888512);
both checkout logs identify this actual commit. Python targeted tests: 297 passed
plus 10 subtests each; Workstation 323 each. Runtime: Windows 314/1 skip, Linux
300/15 skips. Dashboard: Windows 141, Linux 142. Matching-detail: Windows 6,
Linux 7, with platform durability/refusal skips. Linux operations: 268 passed,
17 skips, 186 subtests. Both npm audits reported zero vulnerabilities. This normal
push workflow is targeted CI, not a fresh full Python regression.

Strict IOC local evidence: 36 synthetic tests pass, including independent random
depth-consumption recurrence, competing strategies, repeated orders, reconnect
and snapshot non-refill, causal delay, deterministic replay, failure/retry,
partial fills, linear multipliers, Decimal fee reconciliation and shared capital.
The affected strict/replay/boundary/synthetic-engine group passed all 162 tests.
The installed offline example produces native quantities 0.8, 0.2, 0 from one
unit of visible depth. The frozen legacy example's decisions/fills/trades/equity/
metrics/audits compare unchanged against the pre-change main baseline.

The implementation PR will record final exact-SHA full Linux/Windows workflow
results, failed attempts and skip reasons after source freeze. These local
focused results do not substitute for that full run. No live orders or production
Collector operations were used.

## Final acceptance gate (PR #13)

The acceptance decision and now-closed historical boundary finding are recorded in
[ACCEPTANCE.md](ACCEPTANCE.md). The earlier results below are historical evidence,
not the final-head full regression result. The first full rerun on `1ce13b7`
was deliberately interrupted when acceptance found the archive durability defect;
it is not a pass. Source changes were made only after stopping that run.

After committing the acceptance fix/documentation/inventory, freeze the exact
HEAD and run:

```sh
python -m pytest backtest/tests -q -ra --basetemp <short-external-root> --junitxml <external-report.xml>
```

Also run the setup/script tests and Linux operations suite. Hosted Linux and
Windows results must correspond to this same HEAD. A manual workflow uses the
PR branch explicitly, and its `head_sha` and checkout commit must match; a run
on default `main` is not acceptable. Inspect raw job summaries/logs, all skipped
tests and any failed attempts. Do not edit source or commit during the full run.

The final, exact-SHA evidence record is maintained in the
[PR #13 verification section](https://github.com/Tcx086/secure-eval-wrapper/pull/13)
and the external local acceptance report. This avoids making an evidence-only
commit after freezing the tested HEAD. This document defines scope and retains
failed/historical evidence; it does not assert a pass for an unexecuted run.

The new parent-directory durability regression failed before the fix with
`Missing expected rejection` and passed afterward. Detail tests: Linux 7 passed,
1 Windows-only skip; Windows 6 passed, 2 POSIX-only skips. No test assertion or
production safety floor was weakened. Both npm audits and the 15-package locked
Python audit were refreshed during acceptance and reported zero known vulnerabilities.

## Environment and installation

Windows, Python 3.11.15, a fresh isolated environment installed from
`requirements.lock.txt` plus `pip install -e './backtest[dev]'`; Node 22.23.2
and npm 11.6.2. Both Node projects were installed with `npm ci`. Runtime and
Workstation TypeScript builds and Workstation's production build passed.
The Python wheel built and imported `backtest.data_access` in isolated mode.
Supplemental local Ubuntu WSL checks used Python 3.14.4 and verified Node
22.23.2. A second fresh Linux virtual environment successfully installed the
same Python lock and editable public package, then ran the new interface and
workflow regressions. Hosted CI uses Python 3.11 on Linux and Windows.

## Local results

Counts overlap where focused checks are also part of larger suites; do not add
them into a single unique-test total.

| Check / command from repository root | Passed | Failed | Skipped |
|---|---:|---:|---:|
| `python -m unittest test_configure test_demo -v` | 5 | 0 | 0 |
| `python -m unittest discover -s scripts -p 'test_*.py' -v` | 7 | 0 | 0 |
| `python check.py --temp-root <short-external-directory>` | PASS | 0 | platform skips below |
| Expanded data/replay/storage Python subset inside `check.py` | 238 | 0 | 2 |
| New gap/detail/execution/workflow Python subset (Windows) | 57 + 10 subtests | 0 | 0 |
| Same subset in the fresh Linux environment | 57 + 10 subtests | 0 | 0 |
| Engine/event/replay-boundary/metrics focused regression | 89 | 0 | 0 |
| `npm test --prefix runtime` | 314 | 0 | 1 |
| `npm test --prefix workstation` | 323 | 0 | 0 |
| `npm test --prefix dashboard` | 141 | 0 | 1 |
| `node --test runtime/market-detail/market-detail.test.mjs` (Windows) | 6 | 0 | 1 |
| Same matching-detail suite (Linux) | 6 | 0 | 1 |
| `node --test monitoring/test/*.test.mjs` (Windows) | 25 | 0 | 0 |
| Linux Python operations suite below | 273 + 183 subtests | 0 | 12 |

Linux operations command:

```sh
python -m pytest runtime/scripts deploy/linux/maintenance dashboard/test/test_mce_observer.py monitoring/test_lifecycle_isolation.py -q
```

Full-suite skips: one absent factual-activation specimen, one Linux-only RSS
test and two unavailable Windows symlink-privilege tests. Other skips are
explicit platform/privilege or fixture applicability boundaries.
Windows cannot run the POSIX directory-fsync detail test or Linux signals;
Linux skips the Windows refusal test. Dashboard symlink creation is skipped on
Windows without the needed privilege; traversal validation still runs.
The fresh WSL run emitted one pytest cache-write permission warning against the
shared Windows checkout; all assertions completed, with artifacts outside source.

Full Python regression before the CI portability follow-up: **1,772 passed,
4 skipped, 10 subtests passed** in 27m15s, using
`python -m pytest backtest/tests -q --basetemp <unique-short-external-directory>`.
The first run produced 1,671 passed, 11 failed, 66 setup errors and 4 skipped while
source files were edited during its execution. Failures included frozen code
identity and semantic-evidence mismatch checks. It is retained as a failed run,
not counted as a full pass; it also predates the final regression additions. The
stable-source complete rerun passed without weakening any provenance check.
The subsequent L2 root-canonicalization fix passed 99 affected persistence,
preparation, trust-boundary and gap-reader tests, with two Windows symlink skips;
these suites are now included in ordinary CI. The full suite was not repeated
after that one-line containment fix.

Initial Linux operations failures from a missing local Node executable and a
test bound to an excluded personal adapter were resolved. Canonical renewal
behavior is tested directly; the final Linux operations rerun above passed.
An intermediate runtime rerun failed to hash a deleted fixture still in Git's
index; staging that deletion resolved it without weakening source hashing.

## Offline end to end

`python -m examples.workflow --output <new-external-directory>` landed and
verified 60 synthetic observations, froze a snapshot, replayed four teaching
strategies, reconciled accounting and wrote metrics/artifacts/dashboard index.
An actual loopback HTTP request to the Research dashboard returned the indexed
event backtest. Artifact-mutation rejection is covered by dashboard tests.
`examples.gap_research` retained two exploratory intervals and zero certified
hours from a synthetic interrupted capture. `examples.safety_boundaries`
rejected look-ahead and demonstrated the absence of a volume constraint.

## Public network smoke

On 2026-11-30 at 11:14:54–11:15:14 America/New_York:

```sh
node examples/market_detail_smoke.mjs --allow-network --output <new-external-report.json>
```

OKX normalized 5 individual matches, Binance 5 individual matches and Deribit
2 option BBO updates. All three WebSockets opened; no normalization errors were
reported. No credentials, account API or order submission was used. This checks
connectivity and normalization only: no durable collector, sequence-continuity
proof or sustained qualification is implied. Raw market data is not committed.

## Boundary, dependency and documentation checks

`python scripts/public_boundary.py` passed across tracked/nonignored release
candidates. `python scripts/check_docs.py` passed relative Markdown file links;
anchors and remote links are outside this checker. The release file hashes are
reproducible with `python scripts/release_inventory.py --check`.
Both `npm audit --prefix runtime --audit-level=low` and the Workstation equivalent
reported zero known vulnerabilities. `pip-audit -r requirements.lock.txt`
reported zero known vulnerabilities across the 15 locked Python packages.
Audit results are point-in-time observations, not guarantees.

## Hosted CI and remaining limits

The review branch is published in [PR #13](https://github.com/Tcx086/secure-eval-wrapper/pull/13).
The first hosted Windows run exposed noncanonical temporary-directory aliases
in the boundary scanner's containment comparison. A local regression reproduced
the failure; canonicalizing the scan root fixes it while traversal still fails.
The next run passed Ubuntu but exposed Windows test temp-path budgets, filesystem
timeouts, the analogous L2 root-canonicalization defect and a delayed rejection
handler in a test. Their focused regressions passed; CI uses short external
paths and retains the 10,000-cycle stress test with a longer Windows harness
deadline. Both **Ubuntu and Windows passed** on implementation commit
`e0d1cec7bd7e1f127eab2e83fd7fd0d3ce8379a9` in
[GitHub Actions run 46467070770](https://github.com/Tcx086/secure-eval-wrapper/actions/runs/46467070770).
Subsequent evidence-only commits do not change the tested implementation; their
latest checks are attached to the PR. The workflow installs
from scratch, builds, exercises offline examples and regression suites on
Linux/Windows, and runs full Python regression on weekly/manual invocations.
Logs and synthetic outputs are retained outside Git.

No production collector was accessed or deployed. No 24-hour/7-day certification,
realistic queue/depth/volume execution, paper account, real prospective shadow or
profitability verification is claimed. Generic utilities marked DEFERRED in the
parity inventory have not completed extraction or semantic parity validation.
