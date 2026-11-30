# Repository parity report

## Baselines and isolation

Remote main references were freshly read on 2026-11-30:

- Public: `1d2ed4a11b1edf8017b6da80f7c89a4e664a368a`.
- Reviewed source: `24ff81f632d83ce0ecd71fb991219fc6cd5582cc`.
- Original import: `42e5b6370e5cf0103767d6e9838eb97eb9279dfc`.

The source has 30 subsequent commits. The public baseline has 727 files, source
1,028: 668 identical, 36 modified common, 324 source-only, 23 public-only.
The public branch was created from public main in an independent clone. No
private objects were fetched into it; the complete Git commit sets have zero
intersection. The existing private checkout and its uncommitted research remain
untouched. No private history was merged or cherry-picked.

Every baseline path has a disposition in
[the inventory](../.project/parity-inventory.json). Private excluded paths have
opaque row identifiers; the full mapping is retained in the local audit directory.
The inventory is a triage record, not a claim that every deferred utility has
completed semantic review. `DEFERRED` explicitly means unfinished extraction.

| Disposition | Paths | Meaning |
|---|---:|---|
| ALREADY_PRESENT | 689 | Identical infrastructure or retained public packaging |
| ADAPT | 186 | Public-safe integration or documentation consolidated into public guides; not necessarily a file-for-file copy |
| PORT | 13 | Selected generic additions |
| PRIVATE_ONLY | 72 | Excluded research assets or deployment-specific implementation |
| OBSOLETE | 2 | Historical canary source bundle/patch replaced by current behavioral tests |
| DEFERRED | 89 | Unfinished extraction/review, including generic methods and CI utilities |
| BLOCKED | 0 | No inventory path silently treated as completed because of an external blocker |

## Selected transfers

| Source improvement | Public disposition |
|---|---|
| Native gap loader, scanner, book projection and cross-hour continuity | ADAPT: `backtest.data_access`; private study runners and default experiment-log paths removed |
| Binance bootstrap delta retention | PORT through native gap replay; synthetic snapshot/delta regression retained |
| OKX supplemental WS port and advisory handling | PORT: 443 endpoints, known advisory distinction, unknown errors fail closed |
| Matching trades / option BBO | PORT/ADAPT: separate raw/normalized archive, reader and dashboard; POSIX writer boundary explicit |
| Continuous renewal storage identity | ADAPT: native service-user admission; pinned personal hotfix adapter excluded |
| Atomic status permissions | PORT: lease publisher sets permissions before rename |
| Daily/hourly certification history | PORT/ADAPT: bounded day projection, cache identity and public routes |
| Long capture receipt totals | PORT: bounded 8,192-receipt / 64 MiB budget; over-budget remains unknown |
| Fixture lifecycle safety | PORT: dependency trail reporting and disposable service configuration |
| External MCE storage/lease/memory/clock fixes | PRIVATE_ONLY for pinned integrations; not copied into standalone collector; active unconfigured external adapter fails closed |
| Private operations/results and registered studies | PRIVATE_ONLY; no evidence imported as public qualification |
| Generic research features/statistical helpers and private CI selectors | DEFERRED where extraction/caller parity is not verified; existing public primitives retained |
| Public paths, configuration, interpreter selection and asset exclusion | ALREADY_PRESENT/ADAPT; preserved instead of overwritten |

Common-file differences were applied as baseline-relative patches. This preserves
public interpreter and configuration changes. The broad `research/` exclusion
was not used to classify all its contents as private: generic loading utilities
were extracted; remaining utilities are deferred or represented by existing
public modules, while registered studies remain excluded.

## Remaining scope

Acceptance has re-triaged all 89 original DEFERRED entries using the complete
local private path mapping: P0 0, P1 0, P2 42, REDUNDANT 9, PRIVATE_ONLY 28,
NOT_PLANNED 10. Per-ID reasons and bounded backlog references are in
[deferred-triage.json](../.project/deferred-triage.json). Original category counts
above describe the import audit; new `acceptance_category` fields resolve their
release disposition. Historical exposure of already-public metadata remains a
separate blocker in [ACCEPTANCE.md](ACCEPTANCE.md).

Full extraction of all generic research/scan/statistical helpers is not complete.
The complete inventory names those decisions without silently presenting them
as parity. Linux external host adapters, sustained qualification and realistic
execution models are also not complete. See [backlog](BACKLOG.md) and
[verification](VERIFICATION.md). Production collectors and account APIs were
never accessed.
