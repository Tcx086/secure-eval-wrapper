"""Independent checked hash manifest for the canonical Phase 8B campaign."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from secure_eval_wrapper.data_collection.hashing import sha256_payload

from .shadow_campaign_models import (
    ShadowCampaignCorpusHashes,
    _validate_shadow_campaign_corpus_hashes_authority,
)


_SOURCE_NORMALIZATION_VERSION = "utf8-bom-stripped-crlf-cr-to-lf-v1"

_CONCRETE_PATH_TYPE = type(Path())
EXPECTED_FULL_HASH_MANIFEST_VERSION = "phase8b-shadow-expected-hashes-v1"
EXPECTED_FULL_CAMPAIGN_SPEC_SHA256 = (
    "2cc12c280c9a2c7bf59f118b77dded82498eb736bfa2a4ddaba8a97349ba9c0f"
)
EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256 = (
    "6984f7a02e809aa13e2a3c2b733d111aa6a86babaa9786012637db428b6c3a16"
)
EXPECTED_CORPUS_GENERATOR_SHA256 = (
    "99a930e21c1c0a08e10bc3fe1bab80afdccaf8706de0cb6c2fe3e81a602e4fee"
)
EXPECTED_FULL_EVENT_SEQUENCE_SHA256 = (
    "7a58d2a2984f8722bc3f13cc7f67a1b04d10e11ae21534d7665d2caf6f8eb9a2"
)
EXPECTED_FULL_CORPUS_RESULT_SHA256 = (
    "2f5c235c6cd4dca92d1938791aad73b869bc7183474dcc1937f50fa9e5da1ecc"
)
EXPECTED_COMPACT_EVENT_COUNT = 1_440
EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256 = (
    "c55054bdd7d604273f1dcdc09b6e56a9219cce16a13266d39585632266392c59"
)
EXPECTED_COMPACT_CORPUS_RESULT_SHA256 = (
    "466933e0cff98515fa94042b94c254e778630a9457b9b2986dd250cb0e2a3b96"
)
EXPECTED_COMPACT_SEGMENT_HASHES = MappingProxyType({})
EXPECTED_COMPACT_WINDOW_HASHES = MappingProxyType(
    {
        "1d": "eb3171e97569c582a5dc4e9c39c392f4db8d279032a98a387ba564c4e0747188"
    }
)

EXPECTED_FULL_SEGMENT_HASHES = MappingProxyType(
    {
        "full-90d-segment-01-quiet-range": (
            "34312c52eb7b722685376009a7a74d147550cce44ba85e768a323014ab00d0dc"
        ),
        "full-90d-segment-02-low-volatility-uptrend": (
            "431077f03cc9c31a0e5305bf91f4bd0ec0ee4e871972e9bf6a31034a015ef24a"
        ),
        "full-90d-segment-03-low-volatility-downtrend": (
            "c72358961f6f434bfbfacb3bf4496f25ac00e5f072ffaad53e151df43e61cc04"
        ),
        "full-90d-segment-04-high-volatility-uptrend": (
            "16f851680db8310f59a893f441ed10a3820015a53d1c75ba7d20a561b42a52b4"
        ),
        "full-90d-segment-05-high-volatility-downtrend": (
            "362fdf03af4eee6633f53ce9e0abb65e8a93f85134f5536027db0a00a2d76dc9"
        ),
        "full-90d-segment-06-volatility-spike": (
            "80349e2c3a5c37a30914607f4fe957ed0a927d0e3e079d2c21317b96569327e8"
        ),
        "full-90d-segment-07-flash-drawdown-and-bounded-rebound": (
            "219412b4ee724d5d0c93326634f833168871dea1767b88dad8b012f3ca75a81d"
        ),
        "full-90d-segment-08-deterministic-gap-sequence": (
            "4cc780f8ac577fe9a3acc4736c6a3e195937971ee22385158638b321eac13479"
        ),
        "full-90d-segment-09-illiquid-wide-spread-conditions": (
            "b8c1763af98d80f9aa777cd97f2993bdde1d2002f07aac7ccd2daccd34c51cef"
        ),
        "full-90d-segment-10-stale-missing-duplicate-out-of-order-sequence": (
            "ff02d27289b3a7756faa654890cfa0944537b3b7b398911034f50d0e9fcd1770"
        ),
        "full-90d-segment-11-instrument-metadata-boundary-churn": (
            "f6688ab95cb0e08c32c74738c903f2b74423243215cbc1e0f99b1a3ec226541b"
        ),
        "full-90d-segment-12-recovery-and-normalization": (
            "8f3155743750afc9532ad60837f92bf29fbd664bc685211c2d12bb6e0abb283c"
        ),
    }
)
EXPECTED_FULL_WINDOW_HASHES = MappingProxyType(
    {
        "1d": "eb3171e97569c582a5dc4e9c39c392f4db8d279032a98a387ba564c4e0747188",
        "7d": "baad30f6ecd49f184a2b68b16a09e9edb758933d454ad136590a50aaf1c429cc",
        "30d": "ecf548a22c2ddc125afdc00424a9fce4adb3ffd539cdb6eb167d625dc20d008c",
        "90d": "7a58d2a2984f8722bc3f13cc7f67a1b04d10e11ae21534d7665d2caf6f8eb9a2",
    }
)
EXPECTED_GENERATOR_SOURCE_SHA256S = MappingProxyType(
    {
        "shadow_campaign_corpus.py": (
            "897eaf39406b807f3c53cb25ca1285b737b7373adb6393cd593e3f4eef1389ce"
        ),
        "shadow_campaign_accounts.py": (
            "4ccfcfb9cae77c555f09761e16f302eeb163aa2df59f137b51b2b01e3e15a8cc"
        ),
        "shadow_campaign_models.py": (
            "8840d336d56176da27eb09aa4fe8fd84ebe558d83cf0f66d3f29945050e89a18"
        ),
    }
)
EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256 = (
    "eb6161e005beba49abab0413781a59d1ce3491a6e7b4191cda2a67350fe7374f"
)

_EXPECTED_FULL_HASH_MANIFEST_CORE = {
    "manifest_version": EXPECTED_FULL_HASH_MANIFEST_VERSION,
    "campaign_spec_sha256": EXPECTED_FULL_CAMPAIGN_SPEC_SHA256,
    "synthetic_account_timeline_sha256": (
        EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256
    ),
    "corpus_generator_sha256": EXPECTED_CORPUS_GENERATOR_SHA256,
    "generator_source_implementation_sha256": (
        EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256
    ),
    "event_sequence_sha256": EXPECTED_FULL_EVENT_SEQUENCE_SHA256,
    "corpus_result_sha256": EXPECTED_FULL_CORPUS_RESULT_SHA256,
    "segment_hashes": dict(EXPECTED_FULL_SEGMENT_HASHES),
    "window_hashes": dict(EXPECTED_FULL_WINDOW_HASHES),
    "compact": {
        "event_count": EXPECTED_COMPACT_EVENT_COUNT,
        "event_sequence_sha256": EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256,
        "corpus_result_sha256": EXPECTED_COMPACT_CORPUS_RESULT_SHA256,
        "segment_hashes": dict(EXPECTED_COMPACT_SEGMENT_HASHES),
        "window_hashes": dict(EXPECTED_COMPACT_WINDOW_HASHES),
    },
    "generator_source_sha256s": dict(EXPECTED_GENERATOR_SOURCE_SHA256S),
}
EXPECTED_FULL_HASH_MANIFEST_SHA256 = (
    "bef3093164d30263251932714811c1519706fd20e0107f138d32c8d3f8c0f390"
)


def normalized_source_sha256(source: bytes) -> str:
    """Hash UTF-8 source after deterministic cross-platform line normalization."""

    if type(source) is not bytes:
        raise TypeError("generator source must be exact bytes")
    if source.startswith(b"\xef\xbb\xbf"):
        source = source[3:]
    normalized = source.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    normalized.decode("utf-8", errors="strict")
    return hashlib.sha256(normalized).hexdigest()


def calculate_generator_source_sha256s(
    source_directory: str | Path | None = None,
) -> Mapping[str, str]:
    """Read only the three repository-owned generator inputs and hash their source."""

    if source_directory is None:
        root = Path(__file__).resolve().parent
    else:
        if type(source_directory) not in (str, _CONCRETE_PATH_TYPE):
            raise TypeError(
                "generator source directory must be exact text or an exact Path"
            )
        root = Path(source_directory)
    observed = {
        name: normalized_source_sha256((root / name).read_bytes())
        for name in EXPECTED_GENERATOR_SOURCE_SHA256S
    }
    return MappingProxyType(observed)


def _generator_source_implementation_sha256(
    source_sha256s: Mapping[str, str],
) -> str:
    return sha256_payload(
        {
            "operation": "phase8b-shadow-generator-source-implementation-v1",
            "normalization": _SOURCE_NORMALIZATION_VERSION,
            "source_sha256s": dict(source_sha256s),
        }
    )


def calculate_generator_source_implementation_sha256(
    source_directory: str | Path | None = None,
) -> str:
    """Return the real normalized implementation hash from current source bytes."""

    return _generator_source_implementation_sha256(
        calculate_generator_source_sha256s(source_directory)
    )


def validate_generator_source_implementation(
    source_directory: str | Path | None = None,
) -> str:
    """Fail closed if current generator source differs from the committed manifest."""

    observed = calculate_generator_source_sha256s(source_directory)
    if dict(observed) != dict(EXPECTED_GENERATOR_SOURCE_SHA256S):
        raise ValueError("historical campaign generator source manifest mismatch")
    implementation_sha256 = _generator_source_implementation_sha256(observed)
    if implementation_sha256 != EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256:
        raise ValueError("historical campaign generator implementation hash mismatch")
    return implementation_sha256


def validate_expected_hash_manifest() -> str:
    """Validate the independently committed checksum of all expected corpus facts."""

    observed = sha256_payload(_EXPECTED_FULL_HASH_MANIFEST_CORE)
    if observed != EXPECTED_FULL_HASH_MANIFEST_SHA256:
        raise ValueError("historical campaign expected hash manifest is inconsistent")
    return observed


def validate_expected_corpus_results(
    *,
    campaign_spec_sha256: str,
    synthetic_account_timeline_sha256: str,
    corpus_generator_sha256: str,
    full_result: object,
    compact_result: object,
) -> str:
    """Validate executed full and compact corpus results against fixed expectations."""

    for name, value in (
        ("campaign_spec_sha256", campaign_spec_sha256),
        ("synthetic_account_timeline_sha256", synthetic_account_timeline_sha256),
        ("corpus_generator_sha256", corpus_generator_sha256),
    ):
        if (
            type(value) is not str
            or len(value) != 64
            or any(character not in "0123456789abcdef" for character in value)
        ):
            raise TypeError(f"{name} must be an exact lowercase SHA-256 digest")
    _validate_shadow_campaign_corpus_hashes_authority(full_result)
    _validate_shadow_campaign_corpus_hashes_authority(compact_result)

    validate_expected_hash_manifest()
    if (
        campaign_spec_sha256 != EXPECTED_FULL_CAMPAIGN_SPEC_SHA256
        or synthetic_account_timeline_sha256
        != EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256
        or corpus_generator_sha256 != EXPECTED_CORPUS_GENERATOR_SHA256
    ):
        raise ValueError("historical campaign fixed identity manifest mismatch")
    full_observed = {
        "event_count": full_result.event_count,
        "event_sequence_sha256": full_result.event_sequence_sha256,
        "corpus_result_sha256": full_result.campaign_result_sha256,
        "segment_hashes": dict(full_result.segment_hashes),
        "window_hashes": dict(full_result.window_hashes),
        "complete": full_result.complete,
    }
    full_expected = {
        "event_count": 25_920,
        "event_sequence_sha256": EXPECTED_FULL_EVENT_SEQUENCE_SHA256,
        "corpus_result_sha256": EXPECTED_FULL_CORPUS_RESULT_SHA256,
        "segment_hashes": dict(EXPECTED_FULL_SEGMENT_HASHES),
        "window_hashes": dict(EXPECTED_FULL_WINDOW_HASHES),
        "complete": True,
    }
    compact_observed = {
        "event_count": compact_result.event_count,
        "event_sequence_sha256": compact_result.event_sequence_sha256,
        "corpus_result_sha256": compact_result.campaign_result_sha256,
        "segment_hashes": dict(compact_result.segment_hashes),
        "window_hashes": dict(compact_result.window_hashes),
        "complete": compact_result.complete,
    }
    compact_expected = {
        "event_count": EXPECTED_COMPACT_EVENT_COUNT,
        "event_sequence_sha256": EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256,
        "corpus_result_sha256": EXPECTED_COMPACT_CORPUS_RESULT_SHA256,
        "segment_hashes": dict(EXPECTED_COMPACT_SEGMENT_HASHES),
        "window_hashes": dict(EXPECTED_COMPACT_WINDOW_HASHES),
        "complete": False,
    }
    if full_observed != full_expected or compact_observed != compact_expected:
        raise ValueError("executed historical campaign corpus differs from manifest")
    return EXPECTED_FULL_HASH_MANIFEST_SHA256


__all__ = [
    "EXPECTED_COMPACT_CORPUS_RESULT_SHA256",
    "EXPECTED_COMPACT_EVENT_COUNT",
    "EXPECTED_COMPACT_EVENT_SEQUENCE_SHA256",
    "EXPECTED_COMPACT_SEGMENT_HASHES",
    "EXPECTED_COMPACT_WINDOW_HASHES",
    "EXPECTED_CORPUS_GENERATOR_SHA256",
    "EXPECTED_FULL_CAMPAIGN_SPEC_SHA256",
    "EXPECTED_FULL_CORPUS_RESULT_SHA256",
    "EXPECTED_FULL_EVENT_SEQUENCE_SHA256",
    "EXPECTED_FULL_HASH_MANIFEST_SHA256",
    "EXPECTED_FULL_HASH_MANIFEST_VERSION",
    "EXPECTED_FULL_SEGMENT_HASHES",
    "EXPECTED_FULL_WINDOW_HASHES",
    "EXPECTED_GENERATOR_SOURCE_IMPLEMENTATION_SHA256",
    "EXPECTED_GENERATOR_SOURCE_SHA256S",
    "EXPECTED_SYNTHETIC_ACCOUNT_TIMELINE_SHA256",
    "calculate_generator_source_implementation_sha256",
    "calculate_generator_source_sha256s",
    "normalized_source_sha256",
    "validate_expected_corpus_results",
    "validate_expected_hash_manifest",
    "validate_generator_source_implementation",
]
