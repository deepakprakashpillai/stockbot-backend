"""Official underlying settlement evidence, never an option premium or quote fill."""

import csv
import io
from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.live.option_calendar import OptionCalendar
from app.domain.live.option_strategy import Digest, FrozenModel, OptionBasket, OptionIndex
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE


class SettlementEvidence(FrozenModel):
    version: Literal["stockbot.official-index-settlement.v1"] = (
        "stockbot.official-index-settlement.v1"
    )
    index: OptionIndex
    expiry: date
    price: Decimal = Field(gt=0, allow_inf_nan=False)
    source_url: str = Field(min_length=8, max_length=2000)
    source_reference: str = Field(min_length=1, max_length=500)
    source_sha256: Digest
    source_field: str = Field(min_length=1, max_length=100)
    notice_reference: str = Field(min_length=1, max_length=500)
    notice_sha256: Digest
    verified_by: str = Field(min_length=1, max_length=250)
    verified_at: datetime
    published_at: datetime
    available_at: datetime
    method: Literal["VERIFIED_SOURCE", "MANUAL_OFFICIAL"]
    fixture_only: bool = Field(strict=True)

    @model_validator(mode="after")
    def official_source(self) -> Self:
        host = urlsplit(self.source_url).hostname or ""
        domain = "bseindia.com" if self.index == OptionIndex.SENSEX else "nseindia.com"
        if (
            urlsplit(self.source_url).scheme != "https"
            or not (host == domain or host.endswith("." + domain))
            or any(
                t.utcoffset() is None
                for t in (self.published_at, self.verified_at, self.available_at)
            )
            or not self.published_at <= self.verified_at <= self.available_at
            or self.published_at.astimezone(EXCHANGE_ZONE).date() < self.expiry
        ):
            raise ValueError("Settlement needs dated, reviewed official exchange evidence")
        return self

    @property
    def digest(self) -> str:
        return canonical_hash(self.model_dump(mode="json"))


class ReviewedSettlementMapping(FrozenModel):
    """An operator reviews the actual export schema and independent official notice.

    No generic SETTLE/settlement-premium column is trusted merely by its name.
    This record pins the raw file, exact row mapping and independently checked value.
    """

    index: OptionIndex
    expiry: date
    index_field: str
    index_value: str
    date_field: str
    date_format: Literal["%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y"]
    price_field: str
    value_kind: Literal["OFFICIAL_UNDERLYING_INDEX_CLOSE"]
    raw_sha256: Digest
    notice_sha256: Digest
    notice_reference: str
    notice_price: Decimal = Field(gt=0, allow_inf_nan=False)
    verified_by: str

    @model_validator(mode="after")
    def index_identity(self) -> Self:
        names = {
            OptionIndex.NIFTY: {"NIFTY 50", "NIFTY50", "NIFTY"},
            OptionIndex.BANKNIFTY: {"NIFTY BANK", "BANKNIFTY"},
            OptionIndex.SENSEX: {"SENSEX", "BSE SENSEX", "S&P BSE SENSEX"},
        }
        if self.index_value.strip().upper() not in names[self.index] or not all(
            (
                self.index_field,
                self.date_field,
                self.price_field,
                self.verified_by,
                self.notice_reference,
            )
        ):
            raise ValueError(
                "Reviewed row mapping does not identify the requested underlying index"
            )
        return self


def read_official_csv(raw: bytes, mapping: ReviewedSettlementMapping) -> Decimal:
    import hashlib

    if len(raw) > 32 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != mapping.raw_sha256:
        raise ValueError("Official source differs from the reviewed file")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    required = {mapping.index_field, mapping.date_field, mapping.price_field}
    if not required <= set(reader.fieldnames or ()) or len(set(reader.fieldnames or ())) != len(
        reader.fieldnames or ()
    ):
        raise ValueError("Official source schema differs from the reviewed mapping")
    values = []
    for row in reader:
        if row[mapping.index_field].strip() != mapping.index_value:
            continue
        if (
            datetime.strptime(row[mapping.date_field].strip(), mapping.date_format).date()
            == mapping.expiry
        ):
            values.append(Decimal(row[mapping.price_field].strip()))
    if len(values) != 1 or values[0] != mapping.notice_price:
        raise ValueError("Expiry/index value does not uniquely match the official notice")
    return values[0]


def settlement_times(calendar: OptionCalendar, expiry: date) -> tuple[datetime, datetime | None]:
    session = calendar.calendar.session(expiry)
    if session is None or session.closes_at is None:
        raise ValueError("Settlement requires the sourced expiry session")
    close = datetime.combine(expiry, session.closes_at, EXCHANGE_ZONE)
    following = sorted(
        row.session_date
        for row in calendar.calendar.sessions
        if row.session_date > expiry and row.opens_at is not None
    )
    deadline = datetime.combine(following[0], time(10), EXCHANGE_ZONE) if following else None
    return close, deadline


class SettlementResult(FrozenModel):
    position_id: UUID
    evidence: SettlementEvidence
    applied_at: datetime
    leg_cash_flows: tuple[Decimal, ...]
    entry_cash: Decimal
    fees: Decimal

    @property
    def cash_flow(self) -> Decimal:
        return sum(self.leg_cash_flows, Decimal(0))

    @property
    def net_pnl(self) -> Decimal:
        return self.entry_cash + self.cash_flow - self.fees


def settle_basket(
    basket: OptionBasket,
    position_id: UUID,
    entry_cash: Decimal,
    evidence: SettlementEvidence,
    *,
    index: OptionIndex,
    at: datetime,
    closes_at: datetime,
    fixture_only: bool,
) -> SettlementResult:
    if (
        evidence.index != index
        or evidence.expiry != basket.legs[0].expiry
        or evidence.fixture_only != fixture_only
        or at.utcoffset() is None
        or at < max(closes_at, evidence.available_at)
        or evidence.published_at < closes_at
        or not entry_cash.is_finite()
    ):
        raise ValueError("Settlement evidence is unavailable or belongs to another position")
    flows = tuple(
        max(
            Decimal(0),
            evidence.price - leg.strike if leg.option_type == "CE" else leg.strike - evidence.price,
        )
        * leg.lot_size
        * (1 if leg.side == "BUY" else -1)
        for leg in basket.legs
    )
    return SettlementResult(
        position_id=position_id,
        evidence=evidence,
        applied_at=at,
        leg_cash_flows=flows,
        entry_cash=entry_cash,
        fees=Decimal(100 * len(basket.legs)),
    )
