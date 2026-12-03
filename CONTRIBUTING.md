# Contributing

Use a topic branch and a reviewable pull request. Start with the public
[guide](docs/PLATFORM_GUIDE.md), [capabilities](docs/CAPABILITY_MATRIX.md) and
[boundary policy](docs/PUBLIC_BOUNDARY.md). Preserve repository name and license.

Install the locked Python and Node dependencies from README. Run `python check.py`
and the affected regression suites. Use a short external temporary directory on
Windows. Run `python check.py --full` for the full Python suite. Linux maintenance
tests require Linux and must use synthetic fixtures; never enable production
services to run unit tests. Default CI has no exchange connections.
On Windows, use a root such as `E:/ms-test`; the system temporary directory can
be too long for capture fixtures, and the production path budget is not bypassed.

For correctness fixes, add a failing regression first. Include the root cause,
before/after behavior and actual commands/results in the PR. Keep errors,
durability and causal validation intact. Update both implementation-status files
when changing capabilities. Do not claim unsupported execution fidelity.

Run `python scripts/public_boundary.py`, `python scripts/check_docs.py`,
`npm audit --prefix runtime` and `npm audit --prefix workstation`. Review fixtures,
notebooks and generated outputs semantically; scans cannot identify all private
strategy parameters. Keep research data and verification logs outside Git.

After final edits, run `python scripts/release_inventory.py` and commit
`RELEASE_FILES.json`; CI checks every listed release candidate's SHA-256 and
detects added/removed files. The inventory excludes itself. Keep the source and
Git index stable during long research tests: frozen evidence intentionally
rejects runtime code changes. Commit only after the run finishes.

Compatibility: preserve existing schema IDs; add fields without changing their
meaning. Breaking semantics require a versioned contract and migration notes.
Do not add a runtime dependency for a standard-library operation. Lock dependency
updates and rerun affected builds/tests. CI tests Linux and Windows; weekly and
manual runs include full Python regression. All PR jobs must pass before merge.
