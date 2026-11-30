# Microstructure research core

Install from the repository root with `python -m pip install -e "./backtest[dev]"`.
Run the offline example with `python demo.py --output ../microstructure-demo`.

The package supplies factual validation, Parquet storage, frozen snapshots,
causal replay, factor interfaces, model/research contracts, execution simulation,
portfolio accounting and evidence tracking. Strategies are external implementations
of `backtest.engine.contracts.Strategy`; load them through an explicit registry.
Examples and reference calculations are educational, not validated trading signals.

Private campaigns, selected compositions, fitted models and real results are not
part of this edition. See the root README and docs/PUBLIC_BOUNDARY.md.
