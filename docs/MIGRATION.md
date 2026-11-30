# Migration from Secure Eval Wrapper

This is a new public research edition, not a drop-in upgrade of the old
`secure_eval_wrapper` Python API. The repository URL is retained; the project
title changes to Microstructure Research Platform — Open Edition.

The previous public baseline is
`e9729b446791d626c3b79e9ce109a98ec07cd71a`. It remains available in Git history.
Use a separate checkout at that commit if an existing consumer needs its
PostgreSQL, paper or guarded-live interfaces.

The new tree replaces `open-core/`, the legacy runner and phased execution roadmap
with `workstation/`, `runtime/`, `backtest/` and `dashboard/`. It does not migrate,
rewrite or delete an existing PostgreSQL database, account store or local `var/`.
Use a new external data directory and generate a fresh local capture profile.

The Python infrastructure package remains named `microstructure-backtest`;
existing Microstructure imports are preserved. The old wrapper CLI names are not
aliases for new capture commands. Follow the root README for the supported entrypoints.

Private Microstructure Git history, actual campaigns, real datasets and research
results were not imported. SOURCE_MANIFEST.json records the snapshot source and
release inventory. New generic fixes can be ported selectively; do not merge a
private repository wholesale into this public repository.
