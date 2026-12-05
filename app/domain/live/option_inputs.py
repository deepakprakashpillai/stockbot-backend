"""Causal five-minute references and explicit, bounded live-price fallbacks."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, DecimalException, localcontext

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.features import Fidelity

_BAR = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class EntryReference:
    value: Decimal
    input_sequence: int
    source: str
    reference_end: datetime


@dataclass(frozen=True, slots=True)
class OptionEntryInputs:
    spot: EntryReference
    vix: EntryReference


def _visible(event: InputEnvelope, cut: InputEnvelope, key: str) -> bool:
    return (
        event.instrument_key == key
        and event.stream_id == cut.stream_id
        and event.runtime_epoch == cut.runtime_epoch
        and event.sequence <= cut.sequence
        and event.available_at <= cut.available_at
    )


def _reference(
    *,
    cut: InputEnvelope,
    key: str,
    end: datetime,
    bars: tuple[InputEnvelope, ...],
    live: InputEnvelope | None,
    max_live_age: timedelta,
) -> EntryReference | None:
    matches = []
    for bar in bars:
        if not _visible(bar, cut, key) or (
            bar.kind != InputKind.BAR_FINAL
            or bar.origin != InputOrigin.REST_HISTORY
            or bar.payload.get("fidelity") != Fidelity.PROVIDER_COMPLETE
            or bar.source_at != end
        ):
            continue
        try:
            start = datetime.fromisoformat(bar.payload["start"])
            actual_end = datetime.fromisoformat(bar.payload["end"])
            value = Decimal(bar.payload["close"])
        except (KeyError, ValueError, TypeError, DecimalException):
            continue
        if start == end - _BAR and actual_end == end and value.is_finite() and value > 0:
            matches.append((bar, value))
    if matches:
        # A conflicting revision cannot silently replace a completed reference.
        if len({value for _, value in matches}) != 1:
            raise ValueError("Conflicting completed candle observations")
        bar, value = min(matches, key=lambda item: item[0].sequence)
        return EntryReference(value, bar.sequence, "COMPLETED_CANDLE", end)
    if (
        live is None
        or not _visible(live, cut, key)
        or (
            live.kind != InputKind.QUOTE_PATCH
            or live.origin != InputOrigin.WS_UPDATE
            or live.connection_generation != cut.connection_generation
            or not timedelta(0) <= cut.available_at - live.received_at < max_live_age
        )
    ):
        return None
    try:
        value = Decimal(live.payload["fields"]["last_price"])
    except (KeyError, ValueError, TypeError, DecimalException):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return EntryReference(value, live.sequence, "LIVE_FALLBACK", end)


def select_option_entry_inputs(
    *,
    cut: InputEnvelope,
    decision_at: datetime,
    spot_key: str,
    vix_key: str,
    bars: tuple[InputEnvelope, ...],
    live: Mapping[str, InputEnvelope],
) -> OptionEntryInputs | None:
    """A retry passes its own decision time, selecting the next completed candle."""
    if decision_at.utcoffset() is None or decision_at.second or decision_at.microsecond:
        raise ValueError("An exact timezone-aware decision boundary is required")
    if decision_at.minute % 5 or not spot_key or spot_key == vix_key:
        raise ValueError("Distinct pinned input keys and a five-minute boundary are required")
    if not decision_at <= cut.available_at < decision_at + timedelta(seconds=60):
        return None
    spot = _reference(
        cut=cut,
        key=spot_key,
        end=decision_at,
        bars=bars,
        live=live.get(spot_key),
        max_live_age=timedelta(seconds=10),
    )
    vix = _reference(
        cut=cut,
        key=vix_key,
        end=decision_at,
        bars=bars,
        live=live.get(vix_key),
        max_live_age=timedelta(minutes=5),
    )
    return OptionEntryInputs(spot, vix) if spot is not None and vix is not None else None


def normalized_opening_gap(
    opening_spot: Decimal,
    previous_official_close: Decimal,
    opening_vix: Decimal,
    *,
    volatility_ratio: Decimal,
) -> Decimal:
    """The caller explicitly supplies 1 for NIFTY/Sensex or qualified Bank Nifty R."""
    values = (opening_spot, previous_official_close, opening_vix, volatility_ratio)
    if any(not value.is_finite() or value <= 0 for value in values):
        raise ValueError("Gap inputs must be positive finite observations")
    with localcontext() as context:
        context.prec = 34
        move = opening_spot * opening_vix * volatility_ratio / Decimal(100) / Decimal(252).sqrt()
        return (opening_spot - previous_official_close) / move
