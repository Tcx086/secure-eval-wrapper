import hashlib
import json
import random
from copy import deepcopy

import pytest

from backtest.discovery.data.l2_reconstruction import ReplayBook
from backtest.tests.test_l2_persistence import _frame


def test_cached_encoding_is_byte_identical_through_updates_deletes_snapshots_and_restore():
    rng = random.Random(9)
    book = ReplayBook("okx")
    for ordinal in range(1, 301):
        snapshot = ordinal % 50 == 1
        price = str(rng.randint(90, 99))
        size = str(rng.randint(0, 8))
        row = _frame(str(ordinal), event="snapshot" if snapshot else "delta", seq_id=str(ordinal), prev_seq_id=str(ordinal-1),
                     bid_prices=["89", price], bid_sizes=["1.00", size if size != "0" or not snapshot else "1"])
        decision = book.step(row)
        assert decision["accepted"]
        original = [[book.sides[side][p] for p in sorted(book.sides[side], reverse=side == "bids")] for side in ("bids", "asks")]
        assert decision["book_hash"] == hashlib.sha256(json.dumps(original, separators=(",", ":")).encode()).hexdigest()
        if ordinal % 30 == 0:
            book.sides = deepcopy(book.sides)  # Canonical checkpoint restore invalidates cached encoding.
            assert book.content_hash() == decision["book_hash"]


@pytest.mark.parametrize("price,size", [("099.00", "0001.00"), ("٩٩.٠٠", "٢.٥"), ("９９.００", "２.５")])
def test_delta_encoding_preserves_decimal_spelling_and_json_escaping(price, size):
    book = ReplayBook("okx")
    assert book.step(_frame("1", event="snapshot"))["accepted"]
    row = _frame("2", seq_id="11", prev_seq_id="10", bid_prices=[price], bid_sizes=[size])
    decision = book.step(row)
    assert decision["accepted"]
    original = [[book.sides[side][p] for p in sorted(book.sides[side], reverse=side == "bids")] for side in ("bids", "asks")]
    assert decision["book_hash"] == hashlib.sha256(json.dumps(original, separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize("price,size,reason", [
    ('99"', "1", "INVALID_DECIMAL"), ("99", "1\\0", "INVALID_DECIMAL"),
    ("99", "1e2", "INVALID_DECIMAL"), ("-99", "1", "INVALID_PRICE"),
    ("99", "-1", "INVALID_SIZE"), ("99", "1\n", "INVALID_DECIMAL"),
])
def test_invalid_delta_cannot_reach_cached_encoding_or_mutate_book(price, size, reason):
    book = ReplayBook("okx")
    assert book.step(_frame("1", event="snapshot"))["accepted"]
    original = deepcopy(book.sides)
    content = book.content_hash()
    decision = book.step(_frame("2", seq_id="11", prev_seq_id="10", bid_prices=[price], bid_sizes=[size]))
    assert decision == dict(accepted=False, reason=reason, trustBefore="LIVE", trustAfter="UNTRUSTED", book_hash=None)
    assert book.sides == original and book.content_hash() == content
