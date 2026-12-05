from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.domain.live.values import canonical_hash, canonical_json


def test_canonical_values_are_stable_and_use_utc() -> None:
    first = {
        "price": Decimal("1.20"),
        "time": datetime(2026, 1, 1, 5, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
    }
    second = {"time": datetime(2026, 1, 1, tzinfo=UTC), "price": Decimal("1.20")}
    assert canonical_json(first) == b'{"price":"1.20","time":"2026-01-01T00:00:00Z"}'
    assert canonical_hash(first) == canonical_hash(second)


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        1.0,
        Decimal("NaN"),
        Decimal("Infinity"),
        datetime(2026, 1, 1),
        {1: "x"},
    ],
)
def test_invalid_values_are_rejected(value: object) -> None:
    with pytest.raises(ValueError):
        canonical_json(value)
