# Strict Execution Engine V1 — design baseline

Status: DESIGN ONLY. This PR does not implement these contracts. The existing
price proxy remains `SYNTHETIC_DELAYED_LAST_TRADE_V1`; it must never acquire a
strict label through configuration alone. V1 is an offline execution model,
not an order gateway or a claim that historical liquidity was fillable.

## Reuse and compatibility

| Existing authority | Keep | Compatible extension required |
|---|---|---|
| Acquisition, immutable facts, snapshot/certification readers | All data ownership and integrity gates | Instrument lot/tick/multiplier/currency metadata, with immutable identity |
| `backtest.discovery.data.l2_reconstruction.ReplayBook` | Native decimal book, sequence/recovery validation | Read-only depth projection with epoch, frontier and availability identity; do not build a second factual book |
| `backtest.replay.sources`, `MarketState`, `EventBacktestEngine` | Availability cohorts, causal ordering, bounds, replay-from-start checkpoints | Explicit execution profile and versioned order/liquidity state included in checkpoint digest |
| `Decision`, `EventDecision`, `ArrivedOrder` | Existing proxy callers and serialization | Explicit quantity order intent; legacy reference price is never strict execution evidence |
| `ExecutionSimulator.fill` | Existing proxy behavior and regression fixtures | Separate opt-in strict executor; no silent replacement of the proxy default |
| `backtest.portfolio.ledger.Ledger`, `Position` | One position/P&L authority, allocation and reconciliation | Idempotent fill/cost application, weighted partial additions and explicit mark quality |
| `BacktestEngine._open/_close/execute_arrival` | Legacy callers | Extract shared accounting application; strict fills must not pass through price simulation a second time |
| Artifact manifests, tables and metrics | Existing schemas remain readable | Versioned order/fill/cost/liquidity audit tables; profile/config/input hashes and incomplete-economics flags |

No private repository, alternative collector, alternative L2 reconstruction or
parallel portfolio ledger is a dependency. A backwards-compatibility fixture
must reproduce the existing proxy outputs before the new profile is enabled.

## Proposed interfaces (specifications, not shipped APIs)

All monetary quantities use decimal strings or integer ticks/lots, with explicit
units and rounding. Reject nonfinite/negative inputs and missing conversions.

```text
OrderRequest(order_id, strategy_id, instrument_id, side, quantity, quantity_unit,
             type, limit_price?, stop_price?, time_in_force,
             decision_time, input_frontier, arrival_time, metadata_id)
OrderEvent(order_id, event_id, causal_time, sequence, transition, reason)
FillEvent(fill_id, order_id, instrument_id, quantity, price, time,
          liquidity_claims[], execution_profile, evidence_frontier)
FillBatch(fills[], remaining_quantity, state, reason, ambiguity?)
CostEvent(cost_id, fill_id?, instrument_id, amount, currency, kind,
          effective_time, available_time, schedule_id, evidence_id)
StrictExecutor.submit(request) -> OrderEvent
StrictExecutor.cancel(order_id, request_time, arrival_time) -> OrderEvent
StrictExecutor.on_cohort(cohort, read_only_market_view, shared_liquidity) -> FillBatch[]
LiquidityBudget.reserve(claims, order_id) -> reservation | rejection
LiquidityBudget.commit(reservation, fill_ids) / release(reservation)
Ledger.apply_fill(fill, costs) / apply_cost(cost) -> reconciliation_receipt
```

Identity includes full economic payload, profile/version and stable arrival
sequence. Reusing an ID with different content rejects; an exact replay is a
no-op. Admission reserves capital as well as liquidity across strategies.
Reservation, fill emission and ledger application are one logical transaction:
a failed application cannot spend liquidity or money without an audit event.

## Lifecycle and causal order arrival

`CREATED -> SCHEDULED -> ACTIVE -> PARTIALLY_FILLED -> FILLED`, with terminal
`REJECTED`, `CANCELED`, `EXPIRED`. A cancel request creates `CANCEL_PENDING`
without erasing the previous active/partial state; eligible fills may occur
until cancel arrival. Cancellation then preserves filled quantity and cancels
only the remainder. Replace is cancel plus a new order ID and loses priority.

Enforce `input_available <= decision_time <= arrival_time <= fill_time` and
`filled + remaining + canceled = requested`. The existing availability cohort
policy remains the outer scheduler. Within an arrival phase use stable
`(arrival_time, admission_sequence, order_id)` ordering, independent of strategy
iteration order. Same-time cancel/fill ordering is versioned and tested; ties
without factual ordering use the declared conservative policy, not hindsight.
Zero-delay decisions can consume only the post-decision phase's remaining
budget. No price/size that became available after arrival can be read early.

V1 supports market and limit IOC, and explicit DAY/GTC limit state with
conservative execution eligibility. Stop-market triggers are observed events;
resting maker queue priority is unknown from aggregate L2. Passive touching
alone never guarantees a fill. Queue modeling remains a separately labeled
extension; unsupported order types reject rather than fall back to the proxy.

## Candle mode and intrabar ambiguity

Bars carry open/close/available times, volume units and source identity. A
decision using a closed bar cannot fill at that bar's close or earlier range.
Orders arriving inside a bar wait for the next wholly eligible bar by default;
the bar's total volume cannot be assigned to its post-arrival part. Fills for an
eligible bar are reported only once its required evidence is available.

OHLC does not determine path or time at price. Enumerate admissible high/low
ordering and gap-at-open cases, carrying order and budget state through each
scenario. Both extreme orderings are a minimum ambiguity check, not proof of
all possible intrabar paths. If fill order/price/quantity differs, return
`AMBIGUOUS` with separate scenario outcomes; the default publishes no definitive
fill or optimistic P&L. An explicit worst-case model may emit a labeled bound,
never an observed result. Stop gaps execute at a modeled eligible open, not the
unreachable stop price. Limits never fill at worse prices than their limit.

Eligible aggregate capacity is `participation_cap * eligible_bar_volume` in
the order's quantity unit, rounded down to lots. Zero or missing volume gives
zero capacity. This is a declared capacity model, not measured queue liquidity.
Resting passive limit capacity is zero unless the selected profile supplies
sufficient execution evidence. Each scenario has its own isolated budget;
strategies in the same scenario share that budget.

## L2 walking and shared liquidity accounting

Use the native trusted book at the causal frontier. Reject crossed, stale,
gappy or unsupported books. Walk asks for buys, bids for sells, best to worst,
stopping at the limit, slippage guard, capacity or requested quantity. Never
invent deeper levels, use midpoint fills or extrapolate unlimited depth.
Keep factual book state immutable; simulated consumption is a separate overlay.

**One budget belongs to the entire simulation scenario, not each strategy or
order.** Keys include venue, instrument, side, price/lot units and supply
provenance. Consumption survives successive orders, strategy switches, hourly
file boundaries and replay checkpoints. Two buys cannot each consume the same
displayed ask independently. Reversals and multi-leg requests also compete for
the same budgets and capital; a reverse cannot open its new leg before its
required closing quantity has filled.

For continuous absolute depth updates let `Q` be historical displayed size and
`R` remaining simulated capacity. Initialize once from an eligible seed.
Before consuming the next order, apply each unique factual update once:

```text
R_new = max(0, min(Q_new, R_old + Q_new - Q_old))
fill_quantity <= R_new
R_after_fill = R_new - fill_quantity
```

An unchanged quote/snapshot grants no new supply. A decrease conservatively
removes capacity; an observed increase supplies at most that increase. This is
an explicit conservative model because aggregate L2 cannot identify which
historical cancellations/trades affected simulated orders. Deduplicate by
native event/frontier identity, not just price or timestamp. Trades used for
passive eligibility must not add a second budget already represented by depth.

After a gap or recovery snapshot, invalidate execution until native trust is
restored. Do not refill the overlay from the replacement snapshot. V1 carries
known remaining capacity capped by recovered depth; previously unknown levels
receive zero capacity until a subsequent trusted increase provides new supply.
The initial run seed is the only unconditional initialization. This deliberately
underfills after gaps; a more permissive reset policy needs separate validation.
Repeated or duplicated snapshots, reconnects and new hour files cannot create
capacity. Retain spent-source IDs and tombstones within bounded checkpoint
state; resource exhaustion stops the run instead of forgetting consumption.

For bar/trade volume mode, maintain one consumed counter per canonical supply
event. Splitting a file, rereading a row or using two data sources for the same
execution must not duplicate volume. Different independent scenarios may use
the same history but their outcomes must never be presented as one portfolio.

## Fees and complete economics

V1's first supported economic profile is explicitly denominated linear
instruments. Version fee schedules, quantity multipliers, lot/tick rules and
rounding. Each partial fill incurs its own entry/exit fee; only proven maker
eligibility may use a maker rate. Split reversals into closing/opening fills,
allocate remaining entry fees proportionally and charge each leg exactly once.

Record funding, borrow, settlement and conversion costs when applicable, with
their causal availability and currencies. If a required cost or FX rate is
missing, flag `ECONOMICS_INCOMPLETE` and prohibit a complete-net-P&L claim; never
substitute zero. Inverse contracts and options require validated profile-specific
payoff/expiry/exercise accounting before admission. They are not silently
treated as linear spot. Unknown marks preserve quantity and make valuation
unavailable; the legacy entry-price fallback is not a strict valuation policy.

Reconcile inventory from signed fills; cash P&L from realized linear price
changes minus fees/costs; equity from initial equity plus cash P&L plus valid
unrealized P&L. Combined strategy attribution sums cash P&L and unrealized P&L,
not each strategy's duplicated initial capital. This P&L ledger is not a cash
custody or margin-solvency model. Open terminal positions remain explicit;
liquidation requires eligible liquidity and an actual modeled closing fill.

## Acceptance gates for the next PR

| Gate | Required synthetic result |
|---|---|
| Lifecycle | Partial fill then cancel, expiry, replace, duplicate ID conflict and same-time races preserve quantity; no transition out of terminal state |
| Causality | Perturb all future facts without changing any prior fill; prefix replay and checkpoint replay agree; bar-close decisions cannot fill in the same bar |
| Ambiguity | A bar touching stop and target returns ambiguity with distinct outcomes; gaps never receive the unreachable stop price |
| Volume | Capacity 10, cap 0.2 and orders 1.5 + 1.5 fill at most 2 total; zero/unknown volume fills zero |
| Depth | Asks 2 at 100 and 3 at 101, buy 4 yields 2 + 2; limit 100 yields at most 2; missing depth leaves remainder |
| Shared consumption | Ask size 5, strategy A buys 4 and B requests 4: B receives at most 1; another identical snapshot or hour boundary supplies zero extra |
| Replenishment | After that exhausted size 5, trusted size 7 supplies at most 2 more; duplicate update supplies zero; recovery snapshot never resets capacity |
| Transaction/restart | Crash before/after reserve, fill and ledger commit gives exactly-once fills/costs and the same remaining budget after restart |
| Economics | Buy 2 at 100, sell 2 at 110 with 10 bps each side: gross 20, fees 0.42, net 19.58 before other costs; partial exits and reversal equal explicit split fills |
| Portfolio | Signed fills reproduce positions; sum of attributed P&L equals combined P&L; open inventory, absent marks and missing costs stay visible |
| Compatibility | Existing proxy golden fixtures and full regression pass unchanged; strict profile, identity, assumptions and incomplete states appear in artifacts/dashboard |

Implementation sequence: lifecycle and ledger fill application; shared budgets
and causal scheduling; strict candle/depth policies; economics and end-to-end
reconciliation. Each slice needs the above conservation and future-perturbation
tests before downstream strategy use. No large implementation is part of PR #13.
