"""Validate and journal completed bar evidence at response receipt time."""

from datetime import datetime, timedelta
from decimal import Decimal, DecimalException
from itertools import pairwise
from typing import Any

from app.application.live.ingestion import PendingInput
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.features import CompletedBar, Fidelity
from app.domain.live.values import canonical_json


def completed_bar_inputs(
    rows: list[Any],
    *,
    instrument_key: str,
    interval: timedelta,
    received_at: datetime,
    ingress_monotonic_ns: int,
    generation: int,
    warmup: bool,
) -> tuple[PendingInput, ...]:
    if (
        not 1 <= len(rows) <= 256
        or not instrument_key
        or interval <= timedelta(0)
        or received_at.utcoffset() is None
        or generation < 1
        or ingress_monotonic_ns < 0
    ):
        raise LiveDomainError("Invalid or oversized history response")
    completed = []
    for raw in rows:
        if not isinstance(raw, (list, tuple)) or len(raw) not in (6, 7):
            raise LiveDomainError("Invalid provider candle row")
        try:
            start = datetime.fromisoformat(raw[0])
            end = start + interval
            if start.utcoffset() is None or start > received_at:
                raise ValueError("Candle starts outside the available response cut")
            prices = tuple(Decimal(str(value)) for value in raw[1:5])
        except (TypeError, ValueError, DecimalException, OverflowError) as exc:
            raise LiveDomainError("Invalid provider candle values") from exc
        if end > received_at:
            continue
        opened, high, low, close = prices
        if (
            not opened.is_finite()
            or not low.is_finite()
            or not high.is_finite()
            or not low <= opened <= high
        ):
            raise LiveDomainError("Invalid provider candle open")
        bar = CompletedBar(
            instrument_key,
            start,
            end,
            received_at,
            high,
            low,
            close,
            raw[5],
            Fidelity.PROVIDER_COMPLETE,
            1,
        )
        completed.append((start, bar, opened))
    completed.sort(key=lambda item: item[0])
    if any(later[0] < earlier[1].end for earlier, later in pairwise(completed)):
        raise LiveDomainError("History response contains overlapping bars")
    output = []
    prior_end = None
    for start, bar, opened in completed:
        output.append(
            PendingInput(
                InputKind.WARMUP if warmup else InputKind.BAR_FINAL,
                InputOrigin.REST_HISTORY,
                received_at,
                ingress_monotonic_ns,
                generation,
                canonical_json(
                    {
                        "start": start,
                        "end": bar.end,
                        "open": opened,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                        "fidelity": bar.fidelity,
                        "missing_from": prior_end if prior_end != start else None,
                    }
                ),
                instrument_key=instrument_key,
                source_at=bar.end,
            )
        )
        prior_end = bar.end
    return tuple(output)
