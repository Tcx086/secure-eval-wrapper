# Capture, durability and recovery

## Trade profile

The README foreground command starts bounded public feed workers and a Python
landing bridge. Normalized facts enter a bounded queue and durable spool. A
spool batch is acknowledged only after landing. Worker failures, backpressure,
timestamp provenance and source gaps remain visible in reports. Raw capture is
at-least-once: downstream validation must handle duplicates and conflicts.

## L2 profile

L2 capture preserves exchange-native sequence semantics. It writes durable
batches, immutable Parquet parts, commit markers and periodic checkpoints.
The existing compactor operates under active-part/index lifecycle controls and
verifies replacements before retiring covered source parts. Never delete spool
or active parts manually to recover disk space during capture. Disk exhaustion
and integrity failures must remain visible rather than becoming silent loss.

The trade foreground and L2 commands are separate bounded entrypoints. L2 periodic
compaction is not a promise that every raw trade file is automatically compacted.
Daily retention deletion is not enabled by this edition.

## Paths and restart

Generate local profiles using configure.py; do not run the historical source
profiles directly. The generator relocates operational paths and recomputes
their canonical identity while retaining capture limits and quality settings.
It refuses to overwrite an existing profile or place data inside the checkout.
Use --node to supply a specific Node binary and run the generator under the
Python environment containing the installed backtest dependencies.

Stop with Ctrl+C and allow durable workers to drain. An interrupted run is not a
successful certification. Preserve its configuration, original code/build,
spool, receipts and diagnostics before investigating. Never restart a managed
capture into an already used run directory with a different configuration.

## Advanced Linux deployment

deploy/linux contains systemd, storage, time-synchronization and read-only export
templates. They are optional advanced interfaces, not executed by setup. Replace
all example identities, paths, filesystem UUIDs and exact source SHA locally.
Use a dedicated non-root collector account; keep the source checkout read-only
and factual writes separate from research replicas. Managed deployment requires
systemd/cgroup ownership, storage admission, clock and maintenance checks.
These protections are intentionally retained. The portable demo does not certify
a production Linux host or sustained 24-hour capture.

## Data interpretation

Cleaning means validation, duplicate classification, conflict detection and
explicit quality/missingness. It does not invent missing trades or book updates.
Freeze and verify a snapshot before research. Replay uses available_time; exchange
timestamps alone do not establish when an observation could have been known.

No order submission or exchange-account integration is provided. Live trading
and production portfolio management remain outside this repository's authority.
