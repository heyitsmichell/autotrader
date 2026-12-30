"""Chunks of one split must differ in size (Webull DUPLICATE_ORDER), within the per-order cap."""
from __future__ import annotations

from app.sleeves.rebalance_ops import distinct_chunks
from app.sleeves.strategies.rebalance import chunks


def test_invariants_over_many_sizes():
    for cap in range(1, 31):
        for qty in range(1, 301):
            old = chunks(qty, 1.0, 0, cap)
            new = distinct_chunks(old)
            assert sum(new) == qty
            assert all(isinstance(q, int) and 0 < q <= cap for q in new)
            if len(old) == 1:
                assert new == old
            k = len(old)
            feasible = any(n * (n + 1) // 2 <= qty <= n * cap - n * (n - 1) // 2
                           for n in range(k, cap + 1))
            if feasible:
                assert len(set(new)) == len(new), (qty, cap, new)
            else:
                assert new == old


def test_examples():
    assert distinct_chunks([10, 10, 4]) == [9, 8, 7]
    assert distinct_chunks([2, 2, 1]) == [2, 2, 1]                 # no distinct split exists
    assert distinct_chunks([5000, 382]) == [5000, 382]
    assert distinct_chunks([10, 10]) == [8, 7, 5]                  # cap twice: one more chunk


def test_dollar_cap():
    new = distinct_chunks(chunks(40, 101.0, 1000.0, 5000))
    assert sum(new) == 40 and len(set(new)) == len(new) and max(new) * 101.0 <= 1000.0
