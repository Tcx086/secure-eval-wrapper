# Microstructure Research Platform — Open Edition

[中文快速开始](README.zh-CN.md)

[Platform guide](docs/PLATFORM_GUIDE.md) · [Capability matrix](docs/CAPABILITY_MATRIX.md) ·
[Contributing](CONTRIBUTING.md) · [Verification](docs/VERIFICATION.md)

公开行情采集、校验、持久化、因果回放和可复现研究的基础设施。
This edition evolves the `secure-eval-wrapper` public repository into the
Microstructure research infrastructure. It contains no private strategy library,
fitted trading models, credentials or real research datasets.

## What you can run

- Public trade feeds: Binance, OKX and Bybit BTC/ETH perpetuals; differentiated
  Deribit option and Hyperliquid market-state feeds in the supplied trade profile.
- Exact L2 capture for Binance, OKX and Bybit; sequence-aware reconstruction,
  durable spool, Parquet persistence, checkpoints and bounded compaction.
- Explicit data quality, immutable snapshots, hashes, duplicate/conflict handling
  and causal replay. Missing data remains missing; unhealthy data is not silently repaired.
- Generic research/factor/model interfaces, simulated execution and portfolio accounting.
- Local read-only dashboard and optional advanced Linux service templates.

## Install

Requirements: Python 3.11+ and **Node.js 22.23.2**, with npm. Install Node separately
and confirm `node --version`. No database server or exchange account is needed
for the offline example. Python dependencies include DuckDB and PyArrow.

From the repository root:

```sh
python -m venv .venv
```

Activate it with `.venv\Scripts\Activate.ps1` in Windows PowerShell, or
`source .venv/bin/activate` in Bash, then:

```sh
python -m pip install -r requirements.lock.txt
python -m pip install -e "./backtest[dev]"
npm ci --prefix runtime
npm ci --prefix workstation
npm run build --prefix runtime
npm run build --prefix workstation
```

In PowerShell, use `npm.cmd` if your script execution policy blocks `npm.ps1`.
The internal package name stays `microstructure-backtest` for import compatibility.

## First run: fully offline

For a complete data-to-strategy-to-dashboard workflow, run
`python -m examples.workflow --output ../offline-workflow`, then
`node dashboard/research-server.mjs --research-root ../offline-workflow`.
Open `http://127.0.0.1:8788`. Four teaching strategies share a synthetic portfolio;
all results remain non-evidentiary. See the guide for gap and safety examples.

```sh
python demo.py --output ../microstructure-demo
```

The destination must be new. The example creates 20 synthetic trades, validates
and lands them as Parquet, checks idempotent retry, freezes and verifies a dataset
snapshot, and replays facts using their availability times. `report.json` records
the snapshot ID and checks. Running into another fresh directory produces the
same report. Synthetic results are not evidence of trading performance.

To exercise the existing public factor graph and event-driven strategy simulator:

```sh
python -m backtest.factors.example --output ../microstructure-factor-demo
python -m backtest.replay.example --output ../microstructure-backtest-demo
```

These separate synthetic examples demonstrate factor availability, delayed
inputs, cross-venue event decisions, simulated fills, fees and portfolio artifacts.
They do not require private strategies or real market data.

## Public-network trade capture

Choose an external writable data directory. The configuration generator discovers
this checkout and the active Python interpreter; it does not start acquisition.

```sh
python configure.py --data-root ../microstructure-data --output local/trades.json
node runtime/node_modules/tsx/dist/cli.mjs runtime/src/cli.ts foreground --config local/trades.json --duration-ms 60000
```

This second command connects to public exchanges and writes market data. Exchange
availability and regional access vary. The supplied trade profile retains its
50 GiB free-space safety floor. Capture duration is bounded to at most 24 hours.
Ctrl+C requests graceful draining. The runtime reports failed workers and gaps.
Successful process startup does not imply a certified dataset.

## L2 capture and automatic compaction

```sh
python configure.py --profile l2 --data-root ../microstructure-data --output local/l2.json
node runtime/node_modules/tsx/dist/cli.mjs runtime/src/cli.ts l2-capture --config local/l2.json --run-id demo-l2-001 --venue okx --symbol BTCUSDT --duration-ms 60000
```

Use a fresh run ID each time. The profile retains a 30-second checkpoint cadence,
bounded durable spool, and a five-minute compaction interval. A one-minute run
does not demonstrate periodic compaction. Compaction preserves factual content
and retires source parts only under its existing verified lifecycle. It is not
a retention policy that deletes historical data by age.

The existing L2 CLI uses exit code 2 for a non-FAIL readiness result and 1 for
FAIL; inspect the JSON report. This explicitly does not certify sustained capture.
Do not point either capture profile at an existing private production data tree.

## Tests

Recommended: activate the Python environment and run `python check.py`.
On Windows use a short external temporary root, for example
`python check.py --temp-root E:/ms-test`. Long paths are intentionally rejected
by the production path-admission checks. Add `--full` for all Python research
regressions. The runner selects the active Python interpreter for Node bridges.

```sh
python -m unittest test_configure test_demo -v
python -m pytest backtest/tests -q
npm test --prefix runtime
npm test --prefix workstation
```

For direct runtime tests, set `RUNTIME_TEST_PYTHON` to the absolute Python
executable when the active interpreter is not available as `python` on PATH.

Some system qualification tests require Linux. The unit suite uses synthetic
fixtures; host qualification and live connectivity are separate checks.

## Layout and extension

Start the local read-only collector dashboard with an explicit state directory:

```sh
node dashboard/collector-server.mjs --state-root ../microstructure-data/runtime-state
```

Open http://127.0.0.1:8787. Absent data is reported as unavailable, not healthy.
For existing research artifacts use `node dashboard/research-server.mjs
--research-root <external-artifact-directory>` on port 8788.

`workstation/` owns source acquisition; `runtime/` owns process lifecycle and
durability; `backtest/discovery/data/` owns factual storage and readers.
`backtest/replay/`, `factors/`, `alpha/`, `engine/` and `validation/` expose research
and simulation machinery. Implement your strategy outside this repository and
provide its registry explicitly to `python -m backtest.run --help`.

See [public boundary](docs/PUBLIC_BOUNDARY.md), [operations](docs/OPERATIONS.md)
and [implementation status](docs/IMPLEMENTATION_STATUS.md). The
[migration guide](docs/MIGRATION.md) describes compatibility and the preserved
legacy baseline. Existing public
wrapper history remains in Git; its PostgreSQL/paper/live roadmap is superseded
by this research-only edition. No live order submission is provided.
