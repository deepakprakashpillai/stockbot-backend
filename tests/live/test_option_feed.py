from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.api.option_feed import transport_status
from tests.live.test_option_execution import NOW


@pytest.mark.parametrize(
    "changes,status",
    [
        ({}, "RECEIVING"),
        ({"lease_valid": False}, "STALE"),
        ({"generation": 2}, "STALE"),
        ({"now": NOW + timedelta(seconds=3)}, "STALE"),
        ({"now": NOW - timedelta(seconds=1)}, "CLOCK_INVALID"),
        ({"ended": True}, "ENDED"),
        ({"scoped": False}, "UNKNOWN_SCOPE"),
        ({"update": None}, "WAITING"),
        ({"recovering": True}, "RECOVERING"),
        ({"gap": SimpleNamespace(sequence=11)}, "INTERRUPTED"),
        ({"gap": SimpleNamespace(sequence=9), "cursor": 8}, "RECOVERING"),
    ],
)
def test_transport_health_is_scoped_and_never_certifies_a_trade(changes, status):
    args = dict(
        now=NOW,
        lease_valid=True,
        ended=False,
        scoped=True,
        update=SimpleNamespace(received_at=NOW, sequence=10, connection_generation=1),
        gap=None,
        generation=1,
        cursor=10,
        recovering=False,
    )
    assert transport_status(**(args | changes)) == status
