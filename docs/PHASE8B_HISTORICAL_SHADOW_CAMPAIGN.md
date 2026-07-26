# Phase 8B Historical Shadow Campaign

## Status

The historical shadow campaign is a Phase 8B implementation candidate pending independent audit. It extends the independently accepted public-data and synthetic-account shadow-assurance baseline; it does not replace or reopen that accepted baseline.

This candidate does not establish an operational checkpoint, authorize a real authenticated proof, start Phase 8C or Phase 9, or enable production trading. Operator bootstrap execution and authenticated proof remain unexecuted, real-proof authorization remains `NO`, Phase 8 remains `in_progress`, Phase 8C remains not started, Phase 9 remains `todo`, and production submit/cancel remain disabled and unreachable.

The campaign measures deterministic decision and safety behavior under a long generated sequence. It is not a backtest executor and makes no claim about profit, expected return, Sharpe ratio, strategy edge, or real trading performance.

## Safety boundary

The campaign may use only repository-owned deterministic corpus specifications, generated public-market sequences, synthetic accounts, the accepted guarded-live policy contracts, memory test repositories, disposable PostgreSQL 16 campaign databases, and public-safe aggregate evidence.

It must never:

- read exchange credentials, secrets, passphrases, real fingerprints, UIDs, balances, positions, orders, trade logs, or private strategy parameters;
- call an authenticated or private endpoint;
- access `secure_eval_phase8b`, `secure_eval_wrapper`, another operator database, or a non-loopback database host;
- construct or call production submit, cancel, withdrawal, transfer, borrow, leverage, derivative, flatten, or FIX transport;
- turn a hypothetical intent into a fill or mutate an account snapshot from that intent;
- modify migrations `0001` through `0026` or add migration `0027`.

Every campaign intent remains permanently hypothetical and non-routable. Network writes, production transport calls, authenticated endpoint calls, credential reads, and production writes must remain zero. Production submit and cancel must remain unreachable.

## Architecture

The campaign is a streaming orchestration layer around the accepted `ShadowAssuranceRuntime`:

```text
immutable campaign spec + fixed seed
                |
                v
streaming historical corpus generator ---- deterministic synthetic account timeline
                |                                      |
                +------------------+-------------------+
                                   v
                  existing ShadowAssuranceRuntime
       configuration -> signal -> preflight -> approval -> manifest
                    -> risk -> reservation -> shadow intent
                                   |
                                   v
                  canonical Phase 8B shadow bundle
                                   |
                    +--------------+--------------+
                    |                             |
             memory test repository       audit.run_manifests
                                                  |
                                                  v
                         canonical row/bundle validation
                                                  |
                                                  v
                 reconstructed progress, hashes, and evidence
```

The campaign does not implement a simplified trading decision path. Each event uses the shared configuration, standardized signal, preflight, approval, manifest, live-risk, reservation, bundle, validator, and repository contracts. An accepted shadow intent is recorded as a decision result only; the campaign generates no fills and does not update simulated or real positions.

### Authority boundary versus policy evaluation

Authority denial and policy evaluation are separate layers. Before event zero, the campaign module graph, exact repository type, repository attributes, persistent repository identity, and generated-scenario payload are checked for broker, transport, credential, authenticated endpoint, operator-database, account-power, derivative, production FIX, submit, and cancel authority. Imported module names, imported symbols and aliases, dynamic-import calls, callable dependencies, and nested case variants are part of that structural boundary.

Only after those authority checks may the shared shadow runtime evaluate an expectation-free generated scenario. That policy layer evaluates public/synthetic market, account, request, preflight, approval, risk, reservation, and hypothetical-intent facts. A policy blocker is a decision outcome; it is not permission to add an authority dependency. Regime labels and expected-result or expected-blocker metadata remain test-oracle data and cannot enter the runtime scenario under spelling or case variants.

The CLI output contract is a third, disclosure-only boundary. It cannot grant runtime authority and does not substitute for either structural authority denial or guarded policy evaluation.

## Deterministic corpus

The fixed full profile is `full-90d`:

| Property | Value |
|---|---:|
| Instrument | `BTC-USDT` Spot |
| Timeframe | 5 minutes |
| Equivalent duration | 90 days |
| Event count | 25,920 |
| Segment count | 12 |
| Events per segment | 2,160 |
| 1-day window | 288 events |
| 7-day window | 2,016 events |
| 30-day window | 8,640 events |
| 90-day window | 25,920 events |

The repository stores a compact specification, generator version, fixed seeds, segment specifications, and expected hashes. It does not commit a 25,920-row market-data file. Events are generated on demand in canonical event order.

The twelve fixed segments cover:

1. quiet range;
2. low-volatility uptrend;
3. low-volatility downtrend;
4. high-volatility uptrend;
5. high-volatility downtrend;
6. volatility spike;
7. flash drawdown with bounded rebound;
8. deterministic gaps;
9. illiquid and wide-spread conditions;
10. stale, missing, duplicate, and out-of-order observations;
11. instrument-metadata boundary churn;
12. recovery and normalization.

Every event and segment has a stable ID and canonical hash. The campaign spec, generator implementation, ordered event sequence, segments, and reporting windows are independently hash-bound. For the same spec, seed, and repository SHA, generation is byte-deterministic and independent of process identity, thread completion order, machine identity, database OID, local path, and wall-clock time.

The cross-platform compact profile uses exactly 1,440 events from the same generator/spec family and checks a fixed subset hash. It is a portability gate, not a substitute for the full profile.

## Synthetic account timeline

Account snapshots are deterministic risk inputs and always carry `synthetic_account = true`. The fixed timeline covers clean flat state, near-limit notional, low quote and base balances, existing Spot inventory, pending buy and sell pressure, reserved-notional pressure, daily-loss near-threshold and breached states, active kill switch, and recovery to a clean synthetic state.

Each snapshot has a stable snapshot ID, canonical hash, effective event range, synthetic classification, and expected blocker metadata. Expected blocker metadata is test oracle information and is not a runtime decision input. A shadow intent never changes a later account snapshot.

## Streaming and anti-lookahead

Corpus processing is iterator-based and uses bounded rolling state. The campaign does not permanently materialize all 25,920 event objects in memory, and any worker queue is bounded.

For event index `i`, a decision may observe only events `0..i` and the account snapshot effective at `i`. It cannot inspect event `i+1`, a future segment, future account state, full-sample statistics, regime labels, expected results, or mutation suffixes. Rolling calculations use historical windows only.

Executable anti-lookahead cases require:

- changing the final future event leaves all earlier decision hashes unchanged;
- changing the next segment leaves the current segment hash unchanged;
- truncation at event `N` produces the same first `N` decisions as the full campaign;
- future account mutations leave historical decisions unchanged;
- expected-blocker metadata cannot affect runtime output;
- a different generation traversal that yields the same canonical event order produces the same result.

## Identity and hash chain

A deterministic event run ID binds the campaign ID, event index, event hash, synthetic account snapshot hash, repository SHA, and campaign spec hash. It never incorporates wall clock, process ID, random UUIDs, machine identity, database identity, or local path.

Each event result extends a canonical authority chain over the prior chain hash, event hash, synthetic-account snapshot hash, exact canonical shadow decision hash, exact canonical shadow summary hash, blocker set, durable provenance hash, and safety-facts hash. Segment results bind their first/final authority-chain hashes. The final campaign result binds the ordered segment results, reporting-window hashes, and final canonical decision-chain hash. A separate lineage-free policy projection and policy chain support point-in-time mutation comparisons; they never replace the canonical authority chain in a campaign result.

Mutations preserve event-data, semantic decision, and lineage-free policy-chain values before the mutation point and change the policy chain from the mutation point forward. Mutation records preserve the old canonical evidence and bind the parent full campaign hash, the parent and mutated policy-chain hashes, and a separate lineage hash; they do not claim or persist a child canonical campaign/spec authority. Reusing one run ID with a different payload is a conflict, never an overwrite.

## CLI

Install the `open-core` package to expose `secure-eval-live-shadow-campaign`.

### Plan

```text
secure-eval-live-shadow-campaign plan \
  --campaign full-90d \
  --repository-sha <SHA>
```

`plan` reports the campaign/spec/generator identities, event and segment counts, expected deterministic run IDs, no-write facts, and PostgreSQL target rules. It does not connect to a database or open a socket.

### Run

```text
secure-eval-live-shadow-campaign run \
  --campaign full-90d \
  --postgres-host 127.0.0.1 \
  --postgres-database secure_eval_phase8b_shadow_campaign_<safe_suffix>
```

Persistent operations require PostgreSQL 16, a literal host of `127.0.0.1` or `::1`, and a database matching exactly `secure_eval_phase8b_shadow_campaign_<safe_suffix>`. A generic shadow, operator, default, remote, mixed-case, or otherwise unrelated database is rejected before connection. The CLI has no password argument; authentication is delegated to libpq configuration.

For persistent commands, an optional supplied repository SHA is only a confirmation: it must exactly equal the repository identity resolved from the running code before database connection or event generation. It cannot override runtime identity. `plan` remains the connection-free command that requires an explicit reviewed SHA for deterministic planning.

### Resume, inspect, and verify

```text
secure-eval-live-shadow-campaign resume \
  --campaign full-90d \
  --postgres-host 127.0.0.1 \
  --postgres-database secure_eval_phase8b_shadow_campaign_<safe_suffix>

secure-eval-live-shadow-campaign inspect \
  --campaign full-90d \
  --postgres-host 127.0.0.1 \
  --postgres-database secure_eval_phase8b_shadow_campaign_<safe_suffix>

secure-eval-live-shadow-campaign verify \
  --campaign full-90d \
  --postgres-host 127.0.0.1 \
  --postgres-database secure_eval_phase8b_shadow_campaign_<safe_suffix>
```

`resume` derives the completed prefix from canonical validated bundles and resumes from the earliest missing event. It does not trust a caller-provided checkpoint, skip an earlier gap because a later row exists, duplicate authoritative rows, or repair corrupted rows.

`inspect` reports public-safe campaign identity, completed and missing counts, first missing index, validated/invalid bundle counts, segment progress, blocker frequencies, decision-chain hash, and zero-write facts.

`verify` regenerates the corpus and rechecks expected run IDs, stored rows, event/segment/window/campaign hashes, chain reconstruction, safety facts, and no-write facts.

All command responses use a recursively fixed JSON schema, not only a top-level key allowlist. Object key order, array shape, exact primitive type, status and blocker vocabulary, canonical lowercase hash and UUID forms, count relationships, the twelve ordered segment IDs with exact `accepted`/`blocked` children, and the ordered `1d`, `7d`, `30d`, and `90d` hash prefix are validated. Python booleans are not accepted as integers, and benign-looking extra nested keys fail closed. `plan` contains exactly the ordered 26 boundary/sample run IDs derived from the twelve segment starts, twelve segment ends, and fixed reporting boundaries.

Structural schema validation runs before the recursive privacy scan and JSON serialization. The privacy scan therefore operates only on an already classified shape; it remains an additional content control for forbidden paths, connection strings, credentials, account data, and private strategy text rather than a permissive fallback.

Failure responses have one reviewed command/stage/blocker combination and preserve truthful operation-local processed-event, newly committed-row, repository-derived first-gap, and safety counts. A committed but invalid canonical row is reported at its public event index when that index can be safely recovered. Responses exclude raw exceptions, stack traces, paths, DSNs, usernames, passwords, environment dumps, raw market rows, detailed balances, and private strategy information.

## Persistence, replay, and resume

PostgreSQL remains the only authoritative persistent target. Each campaign event is stored as the existing canonical Phase 8B shadow bundle in `audit.run_manifests` and is validated with the accepted bundle and manifest-row validator on write, load, replay, inspect, and verification.

There is intentionally no campaign aggregate table and no `campaign_complete = true` authority. Completion is reconstructed from the deterministic expected event set, exact event/run identities, canonical validated bundles, and a complete hash chain. Exact replay adds no row and reproduces every decision, segment, window, and campaign hash. A corrupt committed row fails closed and is not automatically repaired.

This is also the schema limitation: migrations `0001` through `0026` do not contain a campaign-level persistence model. The implementation therefore uses one validated existing bundle per event and reconstructs aggregate state. No migration is modified, migration count remains 26, migration `0026` retains SHA-256 `698772fb68c5c4981256682d064c3be641193ab10c8dbf55e1a5b390ca7c504a`, and migration `0027` does not exist.

Fresh-process resume coverage includes interruptions after events 1, 17, 288, 2,016, 4,320, 8,640, 12,960, 17,280, 21,600, and 25,919, plus beginning, middle, multiple, and cross-segment sparse gaps.

## Verification matrices and metrics

The executable assurance surface contains the exact ten restart checkpoints plus four sparse-gap cases; eight mutation cases for price, timestamp, spread, instrument metadata, synthetic balance, kill switch, pending order, and daily-loss state; six anti-lookahead cases; all ten required concurrency semantics; all nine shared shadow-runtime crash points; and all ten campaign lifecycle crash points. Case identities, ordered catalogs, executed checks, and result hashes are part of the verifier result rather than caller-supplied pass counters.

The campaign result, inspection, verifier, and evidence views collectively report:

- total, processed, committed, completed, persisted, replayed, accepted, blocked, and hypothetical-intent counts;
- blocker frequencies and exact per-segment accepted/blocked counts;
- segment, 1-day, 7-day, 30-day, 90-day, event-sequence, decision-chain, and campaign hashes;
- restart, replay, mutation, anti-lookahead, concurrency, crash, and corrupted-bundle verification outcomes;
- network read/write, production transport, authenticated endpoint, credential read, production write, submit/cancel reachability, real-account use, and operator-database access facts.

No duration observation enters a deterministic hash or constitutes a throughput promise. Public evidence omits P&L, Sharpe ratio, CAGR, expected return, strategy edge, private alpha parameters, and account details.

## Executable verifier and public evidence

The executable verifier is `phase8b-historical-shadow-campaign-verifier-v1`. It executes the campaign, replay, restart, mutation, anti-lookahead, concurrency, and crash logic itself; it does not accept caller-supplied passed counts. Its result binds repository and implementation identities, corpus/account hashes, event and segment counts, sequence/segment/window/chain/campaign hashes, individual case results, zero-write facts, and PostgreSQL classification.

The public candidate artifact is:

`docs/evidence/phase8b_historical_shadow_campaign_public.json`

Its keys and order are fixed, and its self-hash binds every other field. Validation reruns the verifier and compares the complete result. Three consecutive generations for one repository SHA must be byte-identical. Validation also scans exact keys/order, forbidden keys, secret patterns, local paths, account data, private strategy data, and unclassified high-entropy values.

The checked artifact remains `implemented_pending_independent_audit`. Artifact generation performs no real public-network smoke, operator bootstrap, authenticated proof, credential read, or production write. Unless artifact generation itself ran a real disposable PostgreSQL campaign, it must report `POSTGRESQL_CAMPAIGN_NOT_EXECUTED_DURING_ARTIFACT_GENERATION` and zero PostgreSQL campaign events; a separate CI result cannot be backfilled into the artifact.

## Verification profiles and CI

The existing six-job GitHub Actions shape is preserved:

- Ubuntu Python 3.11, Ubuntu Python 3.13, and Windows Python 3.12 run the exact 1,440-event compact profile;
- Ubuntu Python 3.12 runs the full 25,920-event offline verifier, all focused campaign suites, and evidence reproducibility;
- PostgreSQL 16 runs at least 2,016 persisted events with replay, restart, sparse gaps, conflict, corruption, concurrent run/resume, campaign-level crash recovery, and canonical validation;
- the public/private runtime-boundary job checks that campaign imports and injected dependencies cannot reach credentials, authenticated endpoints, operator databases, arbitrary transports, production brokers, submit/cancel, account powers, derivatives, or production FIX.

These are configured validation obligations, not a statement that branch-head, merge-ref, PostgreSQL, or independent-audit checks have already passed. CI is offline and may not use exchange access or GitHub secrets.

## Independent-audit checkpoint

Independent review must verify the implementation, deterministic hashes, checked public evidence, migration zero-diff, exact event thresholds, canonical committed rows, anti-lookahead behavior, restart/replay/gap behavior, mutation lineage, concurrency/crash classifications, and the no-authority import graph before the candidate can be accepted.

Until that review is complete, the only truthful status is implementation candidate pending independent audit.
