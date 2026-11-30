from __future__ import annotations

from backtest.discovery.models import T0Reference


_T0_FACTS = {
    "workstation_upstream_head": "c0dd46699503af8da14f458a254408080d66dbc4",
    "protected_patch_sha256": "e23c54b286cccf14ad03e2e9637062ac27c3ddca4c99ceae0052c067a6427f6c",
    "protected_tracked_store_sha256": "48f94387b8c1eb13c3f094a5c7bed2fe53c475131e07a84a241fe669c3f4d7d8",
    "protected_multi_symbol_test_sha256": "b8c11d948c30c9ddca5fd045e3515783aea653d67a8aa4638e0890f4ff16becf",
    "backtest_head": "9c5cd64a0c804ae2d7e608a551dd1e43546d2d3a",
    "canonical_node_version": "22.23.2",
    "accepted_platform_exception": "windows-cross-language-fixture-eol-only",
}

FROZEN_DISCOVERY_T0 = T0Reference(
    schema_version=1,
    **_T0_FACTS,
    audit_reference="d0-r2.1-report",
    audit_sha256="e10654f607856b548ebed702d924a16ac872fbe94bfed2bf4281910c48c4a8e1",
)
