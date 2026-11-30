"""M3 cohorts and fresh arrival prices, with the existing Ledger as authority."""
import math
from dataclasses import asdict

from backtest.alpha.economics.costs import trade_reference
from backtest.alpha.search.contracts import require
from backtest.alpha.search.runtime import shifted
from backtest.discovery.identity import canonical_sha256, semantic_id
from backtest.engine.contracts import Intent
from backtest.engine.runner import BacktestEngine
from backtest.execution.simulator import ArrivedOrder
from backtest.metrics.standard import standardized_metrics
from backtest.portfolio.ledger import Ledger
from backtest.replay.contracts import TimerSpec
from backtest.replay.event_runner import EventBacktestEngine, ReplayConfig
from .allocation import desired, allocate, risk_view, violations, age
from .contracts import PortfolioStateObservation, LABELS, STAGE, INCOMPLETE


class PortfolioRuntime:
    """Bounded FIFO lots adapt resizing to existing open/reduce/close accounting.

    Each lot retains its entry channel attribution. Opposing channel forecasts
    are netted before any lot exists. There is no synthetic offsetting fill.
    """
    def __init__(self, plan, auth, *, resume_boundary=None):
        self.plan, self.auth, self.resume_boundary = plan, auth, resume_boundary
        s = plan.spec
        self.engine = BacktestEngine(dict(execution=dict(fee_bps=s.fee_bps, slippage_bps=s.slippage_bps),
            portfolio=dict(initial_equity=s.research_capital, notional_per_trade=1.)))
        self.reset({})

    def describe(self): return dict(strategy_id="m12-portfolio-observer", strategy_version="1", parameters={"policy_id":self.plan.spec.portfolio_construction_id})

    def reset(self, context):
        self.ledger = Ledger(self.plan.spec.research_capital)
        self.desires, self.intents, self.risks, self.states, self.requests = [], [], [], [], []
        self.pending, self.lots, self.prices, self.last_contributions = {}, {}, {}, {}
        self.now = None
        self.verified = self.resume_boundary is None

    def actual_contributions(self):
        values = {c.portfolio_channel_id:0. for c in self.plan.spec.universe.channels}
        for (lot,owner),p in self.ledger.positions.items():
            notional = p.side*p.quantity*self.prices[owner]
            for cid,weight in self.lots[lot]["shares"].items(): values[cid] += notional*weight
        return values

    def on_cohort(self, cohort, market, portfolio):
        self.now = cohort.simulation_time
        s = self.plan.spec
        for owner in sorted({c.instrument for c in s.universe.channels}, key=lambda o:o.identity):
            reference = trade_reference(market.instruments.get(owner), s.rebalance.market_max_age_us, "HEALTHY_ONLY")
            if reference:
                self.prices[owner.identity] = reference["price"]
                self.ledger.mark(list(self.lots), owner.identity, reference["price"])
        if self.now in s.rebalance.times:
            observations = [desired(m, self.auth["authorities"][m.channel.portfolio_channel_id], self.now) for m in s.mappings]
            intent,risk = allocate(s, observations, self.actual_contributions(), self.now)
            self.desires.extend(observations); self.intents.append(intent); self.risks.append(risk)
            self.pending[shifted(self.now,s.rebalance.delay_us)] = intent
        if self.now in self.pending: self._arrive(self.pending.pop(self.now), market)
        require(len(self.lots) <= 1024 and len(self.states) < 10000 and len(self.pending) <= 1, "portfolio runtime bound exceeded")
        self.ledger.record_equity(self.now, [])
        actual = self.actual_contributions()
        view = risk_view(s,actual)
        self.states.append(PortfolioStateObservation(payload=dict(available_time=self.now, cash_equity=s.research_capital+self.ledger.cash_pnl,
            equity=self.ledger.account_equity(), positions=[asdict(p) for _,p in sorted(self.ledger.positions.items())],
            desired_targets=self.intents[-1].payload["per_instrument_targets"] if self.intents else {}, diagnostics=view,
            quality="HEALTHY" if all(trade_reference(market.instruments.get(c.instrument),s.rebalance.market_max_age_us,"HEALTHY_ONLY") for c in s.universe.channels) else "STALE_MARK_RETAINED",
            capital_semantics="RESEARCH_CAPITAL", constraint_state=self.intents[-1].payload["status"] if self.intents else "NOT_EVALUATED")))
        if not self.verified and self.now >= self.resume_boundary["simulation_time"]:
            require(self.checkpoint() == self.resume_boundary, "portfolio restart divergence")
            self.verified = True
        return ()

    def _arrive(self, intent, market):
        s, p = self.plan.spec, intent.payload
        old = self.actual_contributions()
        before = risk_view(s,old)["instruments"]
        target = dict(p["per_instrument_targets"])
        quotes, reasons, requested = {}, [], {}
        channels = {c.portfolio_channel_id:c for c in s.universe.channels}
        for owner in sorted(target):
            c = next(c for c in channels.values() if c.instrument.identity == owner)
            view = market.instruments.get(c.instrument)
            trade = trade_reference(view,s.rebalance.market_max_age_us,"HEALTHY_ONLY")
            book = view.book if view else None
            change = target[owner]-before[owner]
            requested[owner] = change
            if abs(change)<1e-8: continue
            if not trade or not book or book.trust != "LIVE" or book.stale or book.quality.value != "HEALTHY" or book.age_microseconds is None or book.age_microseconds>s.rebalance.market_max_age_us or book.best_bid is None or book.best_ask is None:
                reasons.append("ARRIVAL_MARKET_UNAVAILABLE:"+owner); continue
            # Exact notional turnover includes adverse slippage at the fresh quote.
            side = 1 if change>0 else -1
            price = float(book.best_ask if side>0 else book.best_bid)
            quotes[owner] = dict(mark=trade["price"], quote=price, side=side, book_available_time=book.last_available_time,
                trade_available_time=trade["available_time"], turnover_ratio=price*(1+side*s.slippage_bps/10000)/trade["price"])
            for m in s.mappings:
                if m.channel.instrument.identity != owner: continue
                selected = next(r for r in reversed(self.desires) if r.payload["portfolio_channel_id"] == m.channel.portfolio_channel_id)
                oid = selected.payload["source_economics_observation_id"]
                rows = self.auth["authorities"][m.channel.portfolio_channel_id]["economics"]
                source = next((r for r in rows if r["observation_id"] == oid),None)
                if source and age(self.now,source["payload"]["available_time"]) <= m.eligibility.max_age_us: break
            else: reasons.append("ARRIVAL_CAPACITY_STALE:"+owner)
        factor = 1.
        total = math.fsum(abs(requested[k])*v["turnover_ratio"] for k,v in quotes.items())
        if total: factor = min(factor,s.rebalance.maximum_turnover/total)
        for owner,q in quotes.items():
            demand = abs(requested[owner])*q["turnover_ratio"]
            if demand: factor = min(factor,(p["capacity_limits"][owner] or 0.)/demand)
        effective = {cid:old[cid]+factor*(p["channel_contributions"][cid]-old[cid]) for cid in channels}
        reasons += violations(s,effective,p["capacity_limits"])
        if p["status"] == "BLOCKED": reasons.append("INTENT_BLOCKED")
        result = dict(available_time=self.now, portfolio_intent_id=intent.observation_id, requested_at=p["available_time"], arrival_time=self.now,
            targets=target, actual_before=before, quotes=quotes, scale=factor, status="BLOCKED" if reasons else "SIMULATED", reasons=sorted(set(reasons)),
            semantics="SYNTHETIC_REBALANCE_REQUEST", fidelity="L1_RESEARCH")
        result["request_id"] = semantic_id("research-rebalance-request",result)
        self.requests.append(result)
        if reasons: return
        final = risk_view(s,effective)["instruments"]
        for owner,q in sorted(quotes.items()):
            delta = (final[owner]-before[owner])/q["mark"]
            if abs(delta)<1e-10: continue
            remaining = abs(delta)
            side = 1 if delta>0 else -1
            for (lot,key),position in sorted(list(self.ledger.positions.items()),key=lambda item:(item[1].entry_time,item[0])):
                if key != owner or position.side == side or remaining<1e-10: continue
                amount = min(position.quantity,remaining)
                self._execute(result,lot,owner,Intent.REDUCE,q["quote"],fraction=amount/position.quantity)
                remaining -= amount
            if remaining>1e-10:
                lot = semantic_id("portfolio-lot",dict(request=result["request_id"], instrument=owner))
                ids = sorted(cid for cid,c in channels.items() if c.instrument.identity == owner)
                net = final[owner]
                require(abs(net)>1e-10,"new lot requires nonzero net target")
                shares = {cid:effective[cid]/net for cid in ids}
                cost_total = math.fsum(abs(effective[cid]) for cid in ids)
                costs = {cid:abs(effective[cid])/cost_total for cid in ids}
                self.lots[lot] = dict(instrument=owner,shares=shares,cost_shares=costs,regimes={cid:next(r.payload["lineage"].get("regime_label") for r in reversed(self.desires) if r.payload["portfolio_channel_id"]==cid) for cid in ids})
                self._execute(result,lot,owner,Intent.ENTER_LONG if side>0 else Intent.ENTER_SHORT,q["quote"],notional=remaining*q["quote"])
                self.ledger.mark([lot],owner,q["mark"])

    def _execute(self, request, lot, owner, intent, price, *, fraction=1., notional=1.):
        decision = semantic_id("portfolio-fill-decision",dict(request=request["request_id"],lot=lot,intent=intent.value,fraction=fraction,notional=notional))
        start = len(self.ledger.fills)
        self.engine.execute_arrival(ArrivedOrder(lot,"1",owner,self.now,intent,price,decision,"REGISTERED_SYNTHETIC_REBALANCE",fraction,notional),self.ledger)
        for fill in self.ledger.fills[start:]:
            side = 1 if fill["order_side"] == "buy" else -1
            mark = request["quotes"][owner]["mark"]
            fill.update(research_request_id=request["request_id"],portfolio_intent_id=request["portfolio_intent_id"],instrument_identity=owner,
                arrival_trade_mark=mark,arrival_quotes=request["quotes"][owner],spread_vs_trade_mark=side*(price-mark)*fill["quantity"],
                signed_fill_cost_vs_trade_mark=side*(fill["price"]-mark)*fill["quantity"],labels=LABELS)

    def checkpoint(self):
        return dict(simulation_time=self.now,state_sha256=canonical_sha256(dict(intents=[v.observation_id for v in self.intents],states=[v.observation_id for v in self.states],
            fills=self.ledger.fills,trades=self.ledger.trades,pending={k:v.observation_id for k,v in self.pending.items()},lots=self.lots)))

    def run(self, *, stop_after=None, checkpoint=None):
        s = self.plan.spec
        times = sorted({s.end_time,*s.rebalance.times,*(shifted(t,s.rebalance.delay_us) for t in s.rebalance.times)})
        result = EventBacktestEngine(ReplayConfig(self.plan.evaluation_snapshot.start_time,s.end_time,stale_after_microseconds=s.rebalance.market_max_age_us,
            max_events=10000,max_cohorts=10000,max_pending_actions=512,max_instruments=8,max_book_levels=1024)).run(
            sources=[self.auth["source"]],strategies=[self],timers=[TimerSpec("m12-"+str(i),t,"m12-portfolio-observer",{}) for i,t in enumerate(times)],stop_after=stop_after,checkpoint=checkpoint)
        require(self.verified,"portfolio restart boundary not reached")
        return result

    def documents(self):
        s, ledger = self.plan.spec,self.ledger
        require(len(self.intents)==len(s.rebalance.times) and not self.pending,"incomplete portfolio evaluation")
        channel = {c.portfolio_channel_id:dict(realized_gross=0.,unrealized_gross=0.,fees=0.,known_cost_adjusted_pnl=0.,
            slippage=0.,spread_vs_trade_mark=0.,crossing_cost=0.,gross_trade_mark_pnl=0.) for c in s.universe.channels}
        regimes = {}
        for lot,info in sorted(self.lots.items()):
            realized = math.fsum(t["gross_pnl"] for t in ledger.trades if t["strategy_id"]==lot)
            fees = math.fsum(f["fee"] for f in ledger.fills if f["strategy_id"]==lot)
            p = ledger.positions.get((lot,info["instrument"]))
            unrealized = p.side*p.quantity*(self.prices[p.symbol]-p.average_entry_price) if p else 0.
            for cid,weight in info["shares"].items():
                values = dict(realized_gross=realized*weight,unrealized_gross=unrealized*weight,fees=fees*info["cost_shares"][cid])
                values["known_cost_adjusted_pnl"] = values["realized_gross"]+values["unrealized_gross"]-values["fees"]
                for name,field in (("slippage","slippage"),("spread_vs_trade_mark","spread_vs_trade_mark"),("crossing_cost","signed_fill_cost_vs_trade_mark")):
                    values[name] = math.fsum(f[field] for f in ledger.fills if f["strategy_id"]==lot)*info["cost_shares"][cid]
                values["gross_trade_mark_pnl"] = values["realized_gross"]+values["unrealized_gross"]+values["crossing_cost"]
                for key,value in values.items(): channel[cid][key] += value
                label = info["regimes"][cid] or "UNAVAILABLE"
                regimes[label] = regimes.get(label,0.)+values["known_cost_adjusted_pnl"]
        instruments,venues = {},{}
        for c in s.universe.channels:
            for collection,key in ((instruments,c.instrument.identity),(venues,c.instrument.venue)):
                if key not in collection: collection[key] = dict.fromkeys(next(iter(channel.values())),0.)
                for metric,value in channel[c.portfolio_channel_id].items(): collection[key][metric] += value
        total = math.fsum(v["known_cost_adjusted_pnl"] for v in channel.values())
        fees = math.fsum(f["fee"] for f in ledger.fills)
        realized = math.fsum(t["gross_pnl"] for t in ledger.trades)
        unrealized = math.fsum(v["unrealized_gross"] for v in channel.values())
        require(math.isclose(total,ledger.account_equity()-s.research_capital,abs_tol=1e-7) and math.isclose(ledger.cash_pnl,realized-fees,abs_tol=1e-7),"Ledger/attribution reconciliation failed")
        baseline = standardized_metrics(initial_equity=s.research_capital,trades=ledger.trades,fills=ledger.fills,equity=ledger.equity)
        complete = all(m.economic_source=="FULL_NET_EDGE" and m.eligibility.require_complete_costs for m in s.mappings) and all(
            d.payload["missing_reason"]=="AVAILABLE" for d in self.desires) and all(r["status"]=="SIMULATED" for r in self.requests)
        summary = dict(stage=STAGE if complete else INCOMPLETE,labels=LABELS,capital_semantics="RESEARCH_CAPITAL",round_trip_cost_completeness="INCOMPLETE",
            entry_economics_complete=complete,exit_cost_completeness="INCOMPLETE",impact_completeness="SYNTHETIC_PROXY_ONLY_NOT_IN_LEDGER",
            capacity_status="DECLARED_SHARED_PROXY_NO_DEPTH_GUARANTEE",execution_fidelity="L1_RESEARCH",final_liquidation=False,
            accounting_reconciled=True,selection="ALL_REGISTERED_VARIANTS",stability_method="EXACT_SEMANTIC_REPLAY_FROM_ANCHOR",claims="TECHNICAL_SYNTHETIC_RESEARCH_ONLY")
        crossing_cost = math.fsum(f["signed_fill_cost_vs_trade_mark"] for f in ledger.fills)
        metrics = dict(gross_fill_price_mtm_return=(realized+unrealized)/s.research_capital,known_cost_adjusted_return=total/s.research_capital,
            gross_trade_mark_mtm_return=(realized+unrealized+crossing_cost)/s.research_capital,
            **{k:baseline[k] for k in ("fees","slippage","turnover","maximum_drawdown","exposure","ending_equity")},
            net_sharpe=None,round_trip_cost_completeness="INCOMPLETE",mark_convention=s.marking,
            gross_semantics="FILL_PRICE_MTM_BEFORE_FEES_CONTAINS_SPREAD_AND_SLIPPAGE",unmodelled="IMPACT_EXIT_COST_UNCERTAINTY")
        records = lambda rows:[r.to_record() for r in rows]
        return {"portfolio/intents.json":records(self.intents),"portfolio/targets.json":records(self.desires),"portfolio/states.json":records(self.states),
            "portfolio/constraint-audit.json":[dict(intent_id=r.observation_id,audit=r.payload["constraint_audit"]) for r in self.intents],
            "portfolio/risk-diagnostics.json":records(self.risks),"portfolio/capacity-audit.json":[dict(intent_id=r.observation_id,limits=r.payload["capacity_limits"]) for r in self.intents],
            "portfolio/turnover.json":[dict(intent_id=r.observation_id,turnover=r.payload["turnover_estimate"]) for r in self.intents],
            "execution/rebalance-requests.json":self.requests,"execution/fills.json":ledger.fills,"accounting/trades.json":ledger.trades,
            "accounting/positions.json":[asdict(p) for _,p in sorted(ledger.positions.items())],"accounting/equity.json":ledger.equity,
            "accounting/reconciliation.json":dict(initial_capital=s.research_capital,cash_pnl=ledger.cash_pnl,realized_gross=realized,unrealized_gross=unrealized,
                fees=fees,ending_equity=ledger.account_equity(),attributed_pnl=total,residual=total-(ledger.account_equity()-s.research_capital)),
            "attribution/channel.json":channel,"attribution/instrument.json":instruments,"attribution/venue.json":venues,"attribution/regime.json":regimes,
            "attribution/lots.json":self.lots,"attribution/costs.json":dict(known_fees=fees,recorded_slippage=baseline["slippage"],
                signed_crossing_cost_vs_trade_mark=crossing_cost,spread_vs_trade_mark=math.fsum(f["spread_vs_trade_mark"] for f in ledger.fills),round_trip_cost_completeness="INCOMPLETE"),
            "metrics/portfolio.json":metrics,"evidence/m12-evidence.json":summary,"audit/restart.json":self.checkpoint()}
