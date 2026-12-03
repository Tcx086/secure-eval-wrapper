# Legacy component evaluation

Read-only review used public historical commit `34b8c28`, before the infrastructure
import. No historical code or database migration was restored.

| Historical component | Useful design | Current decision |
|---|---|---|
| Internal paper venue | Explicit acknowledgment/fill/cancel/unknown-recovery transitions; fill-based accounting; request deduplication | Reuse interface ideas after partial-fill/lifecycle design; do not copy an exchange-account adapter |
| PostgreSQL storage | Separate operational evidence/accounting tables and append-only migration discipline | Keep Parquet factual authority; consider an optional operational store only if a future paper service needs transactions |
| Guarded-live foundation | Exact endpoint scope, no implicit account authority, independent read/write controls | UNSUPPORTED here; do not restore credentials, transport or submission permissions |

Historical paper fills are scheduled synthetic/venue events, not an order-book
emulator or proof of market capacity. Old documentation and historical test counts
do not establish current capability. Any future external integration must pass
the new replay/ledger contract tests and remain isolated from real order paths.
