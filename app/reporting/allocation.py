"""Allocate positive offsets across signed original splits in whole cents."""
from collections.abc import Sequence


def offset_cents(cents: int, splits: Sequence[tuple[int, int]]) -> list[int]:
    """Stable largest remainder, ties by original split identity."""
    weights = [abs(int(amount)) for _, amount in splits]
    total = sum(weights)
    if cents <= 0 or not splits or total <= 0:
        return []
    allocated = [(cents * weight) // total for weight in weights]
    remainder = cents - sum(allocated)
    ranks = sorted(
        range(len(splits)),
        key=lambda index: (
            -((cents * weights[index]) % total),
            splits[index][0],
        ),
    )
    for index in ranks[:remainder]:
        allocated[index] += 1
    return allocated
