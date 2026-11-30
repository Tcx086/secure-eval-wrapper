# Engineering rules

Use Ponytail full mode for coding work when available.
Read docs/IMPLEMENTATION_STATUS.md and .project/implementation_status.json.
Update both when changing functionality; distinguish tested from unverified claims.

This repository is the public Microstructure research edition. The old
PostgreSQL-only wrapper design is superseded. Immutable Parquet facts and their
verified commit metadata are authoritative; DuckDB/SQLite indexes retain their
existing scoped catalog/index roles. Never silently substitute a mutable index
for verified facts.

Keep private research, secrets, fitted models, real account records, generated
datasets and host operations evidence out of Git. Preserve causal timestamps,
quality gates, bounded resources, durable-write ordering and recovery checks.
Do not turn a failed/gappy capture into PASS or introduce order submission.
Use synthetic fixtures for tests and examples. No live connectivity in default CI.

Do not weaken safety floors or delete historical data to make a demo pass.
Keep external inputs, runtime state and outputs separate from source code.
