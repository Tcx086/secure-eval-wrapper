# Public/private boundary

This edition shares the acquisition, storage, integrity, replay, simulation and
generic research machinery. It does not bulk-import the private `research/`
tree. Generic loaders, scanners and validators are eligible for semantic review
and extraction; the directory name alone does not make code private. It excludes
registered real campaigns, study specifications, selected factor combinations,
calibrated policy parameters, fitted weights or real experiment results.

Reference calculations are transparent examples, not a portfolio of validated
alphas. Users supply their own strategies and datasets through explicit paths.
No private Git history is imported. SOURCE_MANIFEST.json records the committed
baseline and original imported file hashes. RELEASE_FILES.json records current
release candidates; release modifications are represented by public Git history.

Original private architecture/history documents were not imported. Synthetic
fixtures retain synthetic labels. Environment files, spools, Parquet, catalogs,
local profiles and generated artifacts are ignored and must not be force-added.

The default demo opens no sockets. Public capture uses public endpoints and does
not require account credentials. Real market data remains external to the repo.

Publication review must inspect added files and generated artifacts, including
notebook outputs and fixtures. Automated scans supplement this review; they do
not prove absence of all confidential information.
