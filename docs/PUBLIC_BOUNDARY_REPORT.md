# Public boundary review

**Acceptance correction:** current-tree cleanup is not history removal. The
fresh PR-wide audit found personal directory/host metadata in the published
base and early intermediate trees, including later-deleted files. Release
acceptance remains **BLOCKED** pending A-01 in [ACCEPTANCE.md](ACCEPTANCE.md).
Exact values and locations remain in the local audit only. No discovered
credential value is claimed; the key-header match was a synthetic redaction
fixture. Mechanical clearance of the final tree must not be described as
clearance of every published commit.

The scan enumerates tracked and nonignored release candidates, including source,
configuration, documentation, fixtures, notebooks and generated artifacts. It
rejects common credential patterns, private key markers, personal paths, private
host/repository identifiers and data/model binaries. Suspected secret values are
never echoed. Run `python scripts/public_boundary.py` before publication.

The initial scan found inherited personal shell defaults, a historical canary
source bundle, a personal host label and a pinned external integration. Those
were removed or converted to explicit/unconfigured behavior. Synthetic redaction
and path-budget tests were retained with generic values. Source code excerpts in
the historical bundle were removed; current harness behavioral tests remain.
An additional IPv4 private/shared-network pattern review found only a
documentation-range address in the synthetic clock-recovery test, not a host
configuration. The automated scanner is not an exhaustive network-identity detector.

No private campaigns, hypotheses, fitted models, weights, research datasets,
results, credentials or private Git objects are newly published. The private
working checkout was read for status only; transfer sources came from an isolated
committed snapshot. The source-only inventory uses opaque identifiers in the
public report so excluded research names do not become a side channel.

Automated scanning cannot determine whether a numerical parameter encodes an
alpha or whether an innocuous fixture reproduces private results. Transferred
modules were selected for generic acquisition/storage/reading/projection logic.
Teaching fixtures use explicit synthetic labels. Deferred utilities are not
approved for publication by a clean scan.

## License and dependency inventory

The root MIT license is unchanged. Node lock metadata identifies MIT, Apache-2.0,
ISC, BSD-3-Clause and MPL-2.0 packages; MPL entries are unmodified Lightning CSS
distribution packages. Preserve upstream notices/source terms when redistributing
dependencies. The three unspecified workstation lock entries are internal
workspace links, not unidentified downloaded packages.

Python metadata identifies NumPy's composite permissive notices, pandas/psutil
BSD-3-Clause, PyArrow Apache-2.0 and PyYAML/pytest MIT. DuckDB's installed LICENSE
was inspected and carries the MIT permission grant; its License-Expression
metadata field is not populated. Review package notices when bundling binaries.
This is an inventory review, not
a change of dependency licensing. Dependency security audit outcomes and exact
validation scope are in [verification](VERIFICATION.md).
