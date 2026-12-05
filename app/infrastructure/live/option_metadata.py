"""Build daily expanded views from the existing immutable Upstox snapshots."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal, DecimalException

from app.db.models.live import LiveInstrumentSnapshot
from app.domain.live.option_contracts import DailyOptionMaster, ListedOption
from app.domain.live.option_strategy import OptionIndex
from app.domain.live.values import canonical_hash


def daily_master_from_snapshots(
    rows: Sequence[LiveInstrumentSnapshot],
    *,
    index: OptionIndex,
    session_date: date,
    underlying_key: str,
) -> DailyOptionMaster:
    if not underlying_key or "|" not in underlying_key:
        raise ValueError("A pinned underlying provider key is required")
    exchange = "BSE" if index == OptionIndex.SENSEX else "NSE"
    contracts = []
    for row in rows:
        raw = row.raw_metadata
        if not isinstance(raw, dict) or not isinstance(raw.get("record"), dict):
            raise ValueError("Option snapshot requires its original provider record")
        record = raw.get("record", {})
        if (
            row.snapshot_date != session_date
            or row.expiry is None
            or row.expiry < session_date
            or row.instrument_type not in {"CE", "PE"}
            or row.segment != f"{exchange}_FO"
            or row.provider_key.partition("|")[0] != row.segment
            or canonical_hash(raw) != row.content_hash
            or record.get("underlying_key") != underlying_key
            or record.get("instrument_key") != row.provider_key
            or record.get("exchange") != exchange
            or record.get("expiry") != row.expiry.isoformat()
            or record.get("instrument_type") != row.instrument_type
            or type(record.get("lot_size")) is not int
            or record["lot_size"] != row.lot_size
            or row.lot_size is None
            or row.tick_size is None
        ):
            raise ValueError("Option snapshot differs from its pinned daily contract identity")
        try:
            strike = Decimal(str(record["strike_price"]))
            raw_tick = Decimal(str(record["tick_size"]))
            factor = Decimal(str(raw["tick_conversion"]))
            if (
                not all(value.is_finite() and value > 0 for value in (strike, raw_tick, factor))
                or raw_tick * factor != row.tick_size
            ):
                raise ValueError("Option snapshot tick conversion is inconsistent")
        except (KeyError, TypeError, DecimalException) as exc:
            raise ValueError("Option snapshot has no usable strike/tick metadata") from exc
        contracts.append(
            ListedOption(
                snapshot_id=row.id,
                key=row.provider_key,
                index=index,
                snapshot_date=session_date,
                expiry=row.expiry,
                strike=strike,
                option_type=row.instrument_type,
                lot_size=row.lot_size,
                tick_size=row.tick_size,
                source_hash=row.content_hash,
            )
        )
    return DailyOptionMaster(index, session_date, tuple(contracts))
