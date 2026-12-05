"""Paper effects written inside the same transaction as the fixture checkpoint."""

import json
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from app.application.live.paper import fixture_intent
from app.db.models.live import LiveInputEvent, LiveInstrumentSnapshot, LiveTrialSession
from app.domain.live.algorithm import IntentAction
from app.domain.live.clock import EXCHANGE_ZONE
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.paper import (
    Contract,
    Fill,
    FixturePaperPolicy,
    Intent,
    Leg,
    Position,
    Side,
    account_fill,
    activation_from_event,
    liquidation,
    match,
)
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteValue, QuoteView
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.input_store import as_envelope


class PaperStore:
    def __init__(self, session: Session, trial: LiveTrialSession, event: InputEnvelope) -> None:
        self.session = session
        self.trial = trial
        self.event = event
        self.key = {"sid": trial.id, "stream": event.stream_id, "cut": event.sequence}
        policies = trial.definition["policies"]
        paper = policies["PAPER"]
        if not paper["fixture_only"] or "FIXTURE_ONLY" not in event.quality:
            raise LiveDomainError(
                "Paper execution currently requires a synthetic policy and journal"
            )
        self.policy = FixturePaperPolicy.model_validate(paper["body"])
        self.contracts: dict[str, Contract] = {}
        self.legs: list[Leg] = []
        roles = policies["INSTRUMENT_MANIFEST"]["body"].get("roles", {})
        for item in trial.definition["instruments"]:
            role = roles.get(item["id"])
            if role not in {"buy", "sell"}:
                continue
            instrument = session.get(LiveInstrumentSnapshot, UUID(item["id"]))
            if (
                instrument is None
                or instrument.tick_size is None
                or instrument.lot_size is None
                or instrument.expiry is None
            ):
                raise LiveDomainError("Synthetic execution leg has no exact units or expiry")
            key = instrument.provider_key
            self.contracts[key] = Contract(
                key, instrument.tick_size, instrument.lot_size, instrument.expiry
            )
            self.legs.append(Leg(key, Side(role.upper()), instrument.lot_size))
        session.execute(
            text("""
            INSERT INTO paper_accounts (session_id, starting_capital, cash)
            VALUES (:sid, :capital, :capital) ON CONFLICT (session_id) DO NOTHING
        """),
            self.key | {"capital": trial.starting_capital},
        )

    def open_position(self) -> Position | None:
        row = (
            self.session.execute(
                text("""
            SELECT id, entry_intent_id, status FROM paper_positions
            WHERE session_id=:sid AND status IN ('OPEN','UNRESOLVED') LIMIT 1
        """),
                self.key,
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        rows = self.session.execute(
            text("""
            SELECT instrument_key,side,units,price,book_sequence,observed_at FROM paper_fills
            WHERE session_id=:sid AND intent_id=:intent ORDER BY leg_ordinal
        """),
            self.key | {"intent": row["entry_intent_id"]},
        ).mappings()
        fills = tuple(
            Fill(
                Leg(item["instrument_key"], Side(item["side"]), item["units"]),
                item["price"],
                item["book_sequence"],
                item["observed_at"],
            )
            for item in rows
        )
        return Position(
            row["id"], fills, self.policy.basket_fee, unresolved=row["status"] == "UNRESOLVED"
        )

    def stage_intent(self, decision_id: UUID, action: IntentAction) -> UUID | None:
        held = self.open_position()
        if (action == IntentAction.ENTRY and held is not None) or (
            action == IntentAction.EXIT and (held is None or held.unresolved)
        ):
            return None
        legs = tuple(self.legs) if held is None else tuple(fill.leg for fill in held.entry)
        intent = fixture_intent(
            self.trial.id,
            self.event.sequence,
            action,
            legs,
            at=self.event.available_at,
            policy=self.policy,
            position_id=held.id if held else None,
        )
        intent.validate(self.contracts, self.event.available_at.astimezone(EXCHANGE_ZONE).date())
        body = [{"key": leg.key, "side": leg.side, "units": leg.units} for leg in intent.legs]
        return self.session.execute(
            text("""
            INSERT INTO paper_intents
                (session_id,id,decision_id,policy_id,position_id,action,state,stream_id,
                 expires_at,legs,legs_hash)
            VALUES (:sid,:id,:decision,:policy,:position,:action,'PENDING_ACTIVATION',:stream,
                    :expires,CAST(:legs AS jsonb),:legs_hash)
            ON CONFLICT DO NOTHING RETURNING id
        """),
            self.key
            | {
                "id": intent.id,
                "decision": decision_id,
                "policy": self.trial.paper_policy_id,
                "position": intent.position_id,
                "action": action.value,
                "expires": intent.expires_at,
                "legs": canonical_json(body).decode(),
                "legs_hash": canonical_hash(body),
            },
        ).scalar_one_or_none()

    def _books(self) -> dict[str, QuoteView]:
        views = {}
        for key in self.contracts:
            row = self.session.scalar(
                select(LiveInputEvent)
                .where(
                    LiveInputEvent.stream_id == self.event.stream_id,
                    LiveInputEvent.connection_generation == self.event.connection_generation,
                    LiveInputEvent.sequence <= self.event.sequence,
                    LiveInputEvent.available_at <= self.event.available_at,
                    LiveInputEvent.instrument_key == key,
                    LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                    text(
                        "(payload -> 'fields') ?| ARRAY['bid_price','ask_price','bid_units','ask_units']"
                    ),
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            if row is None or "FIXTURE_ONLY" not in row.quality:
                continue
            fields: dict[QuoteField, QuoteValue] = {}
            for field in (
                QuoteField.BID_PRICE,
                QuoteField.ASK_PRICE,
                QuoteField.BID_UNITS,
                QuoteField.ASK_UNITS,
            ):
                value = row.payload["fields"].get(field)
                fields[field] = (
                    Decimal(value)
                    if value is not None and field in (QuoteField.BID_PRICE, QuoteField.ASK_PRICE)
                    else value
                )
            views[key] = QuoteView(key).apply(
                QuotePatch(key, row.received_at, InputOrigin(row.origin), fields), row.sequence
            )
        return views

    def advance(self) -> bool:
        event = self.event
        params = self.key | {"at": event.available_at}
        self.session.execute(
            text("""
            UPDATE paper_intents SET state='EXPIRED', reason='INTENT_EXPIRED'
            WHERE session_id=:sid AND state IN ('PENDING_ACTIVATION','ACTIVE') AND expires_at<=:at
        """),
            params,
        )
        held = self.open_position()
        if held is not None and any(
            row.leg.key not in self.contracts
            or self.contracts[row.leg.key].expiry
            < event.available_at.astimezone(EXCHANGE_ZONE).date()
            for row in held.entry
        ):
            self.session.execute(
                text("""
                UPDATE paper_positions SET status='UNRESOLVED' WHERE session_id=:sid AND id=:id
            """),
                params | {"id": held.id},
            )
            return True
        if event.kind == InputKind.GAP:
            cancel_outstanding(self.session, self.trial.id, "SESSION_GAP")
            return held is not None
        if event.kind == InputKind.INTENT_ACTIVATION:
            identity = UUID(str(event.payload.get("intent_id")))
            row = (
                self.session.execute(
                    text("""
                SELECT i.*, d.source_sequence FROM paper_intents i
                JOIN live_decisions d ON (d.session_id,d.id) = (i.session_id,i.decision_id)
                WHERE i.session_id=:sid AND i.id=:intent AND i.state='PENDING_ACTIVATION'
            """),
                    params | {"intent": identity},
                )
                .mappings()
                .one_or_none()
            )
            if row is not None:
                activation_from_event(self._intent(row), event, self.policy)
                self.session.execute(
                    text("""
                    UPDATE paper_intents SET state='ACTIVE',activation_sequence=:cut
                    WHERE session_id=:sid AND id=:intent
                """),
                    params | {"intent": identity},
                )
            return held is not None
        if event.kind != InputKind.QUOTE_PATCH:
            return held is not None
        status = self.session.scalar(
            select(LiveInputEvent)
            .where(
                LiveInputEvent.stream_id == event.stream_id,
                LiveInputEvent.connection_generation == event.connection_generation,
                LiveInputEvent.sequence < event.sequence,
                LiveInputEvent.kind.in_((InputKind.MARKET_STATUS, InputKind.GAP)),
            )
            .order_by(LiveInputEvent.sequence.desc())
            .limit(1)
        )
        session_ready = (
            status is not None
            and status.kind == InputKind.MARKET_STATUS
            and status.payload.get("segment_status", {}).get("FIXTURE") == "NORMAL_OPEN"
        )
        books = self._books() if session_ready else {}
        rows = (
            self.session.execute(
                text("""
            SELECT i.*, d.source_sequence FROM paper_intents i
            JOIN live_decisions d ON (d.session_id,d.id) = (i.session_id,i.decision_id)
            WHERE i.session_id=:sid AND i.state='ACTIVE' ORDER BY d.source_sequence,i.id LIMIT 16
        """),
                params,
            )
            .mappings()
            .all()
        )
        for row in rows:
            intent = self._intent(row)
            activation_row = self.session.get(LiveInputEvent, row["activation_sequence"])
            if activation_row is None:
                raise LiveDomainError("Activation evidence is unavailable")
            activation = activation_from_event(intent, as_envelope(activation_row), self.policy)
            consumed = self.session.execute(
                text("""
                SELECT book_sequence, side, sum(units) AS units FROM paper_fills
                WHERE session_id=:sid AND stream_id=:stream AND book_sequence > :activation
                GROUP BY book_sequence,side
            """),
                params | {"activation": activation.sequence},
            ).mappings()
            fills = match(
                intent,
                activation,
                event,
                books,
                self.contracts,
                self.policy,
                session_date=event.available_at.astimezone(EXCHANGE_ZONE).date(),
                session_ready=session_ready,
                used_depth={(r["book_sequence"], Side(r["side"])): r["units"] for r in consumed},
            )
            if fills:
                held = self._commit_fill(intent, fills, held)
        if held is not None and not held.exit:
            gross = liquidation(held, books, now=event.available_at, policy=self.policy)
            self.session.execute(
                text("""
                INSERT INTO paper_marks (session_id,position_id,stream_id,input_sequence,gross,
                    net_estimate,reason,evidence)
                VALUES (:sid,:position,:stream,:cut,:gross,:net,:reason,CAST(:evidence AS jsonb))
            """),
                params
                | {
                    "position": held.id,
                    "gross": gross,
                    "net": gross - self.policy.basket_fee if gross is not None else None,
                    "reason": None if gross is not None else "UNPRICED",
                    "evidence": json.dumps({key: view.sequence for key, view in books.items()}),
                },
            )
        return held is not None and not held.exit

    @staticmethod
    def _intent(row: RowMapping) -> Intent:
        return Intent(
            row["id"],
            row["position_id"],
            IntentAction(row["action"]),
            tuple(Leg(item["key"], Side(item["side"]), item["units"]) for item in row["legs"]),
            row["source_sequence"],
            row["expires_at"],
        )

    def _commit_fill(
        self, intent: Intent, fills: tuple[Fill, ...], held: Position | None
    ) -> Position | None:
        cash = self.session.execute(
            text("SELECT cash FROM paper_accounts WHERE session_id=:sid FOR UPDATE"), self.key
        ).scalar_one()
        params = self.key | {"intent": intent.id, "position": intent.position_id}
        try:
            _, position = account_fill(intent, fills, self.policy, cash, held)
        except LiveDomainError:
            self.session.execute(
                text("""
                UPDATE paper_intents SET state='REJECTED',reason='INVALID_BASKET_OR_CAPITAL'
                WHERE session_id=:sid AND id=:intent
            """),
                params,
            )
            return held
        persist_paper_fill(
            self.session,
            self.trial.id,
            self.event.stream_id,
            intent,
            fills,
            fee=self.policy.basket_fee,
            realized_gross=position.realized_gross,
            realized_net=position.realized_net,
            filled_at=max(item.observed_at for item in fills),
            simulator_version="stockbot.fixture-paper.v1",
        )
        return position


def persist_paper_fill(
    session: Session,
    session_id: UUID,
    stream_id: UUID,
    intent: Intent,
    fills: tuple[Fill, ...],
    *,
    fee: Decimal,
    realized_gross: Decimal | None,
    realized_net: Decimal | None,
    filled_at: datetime,
    simulator_version: str,
) -> None:
    """Write a validated basket within its caller's fenced transaction."""
    if not fills or tuple(fill.leg for fill in fills) != intent.legs:
        raise LiveDomainError("Paper persistence requires the full intent basket")
    params = {
        "sid": session_id,
        "stream": stream_id,
        "intent": intent.id,
        "position": intent.position_id,
    }
    if (
        session.execute(
            text("""
        UPDATE paper_intents SET state='FILLED'
        WHERE session_id=:sid AND id=:intent AND stream_id=:stream
          AND position_id=:position AND state='ACTIVE' RETURNING id
        """),
            params,
        ).scalar_one_or_none()
        is None
    ):
        raise LiveDomainError("Paper fill requires the current active intent")
    for ordinal, fill in enumerate(fills):
        session.execute(
            text("""
            INSERT INTO paper_fills (session_id,intent_id,leg_ordinal,stream_id,book_sequence,
                instrument_key,side,units,price,observed_at,filled_at,simulator_version)
            VALUES (:sid,:intent,:ordinal,:stream,:book,:instrument,:side,:units,:price,
                :observed,:filled,:simulator)
        """),
            params
            | {
                "ordinal": ordinal,
                "book": fill.book_sequence,
                "instrument": fill.leg.key,
                "side": fill.leg.side.value,
                "units": fill.leg.units,
                "price": fill.price,
                "observed": fill.observed_at,
                "filled": filled_at,
                "simulator": simulator_version,
            },
        )
    for ordinal, amount in enumerate([*(fill.cash_flow for fill in fills), -fee]):
        session.execute(
            text("""
            INSERT INTO paper_ledger_entries (session_id,intent_id,ordinal,kind,amount)
            VALUES (:sid,:intent,:ordinal,:kind,:amount)
        """),
            params
            | {
                "ordinal": ordinal,
                "kind": "FEE" if ordinal == len(fills) else "CASH_FLOW",
                "amount": amount,
            },
        )
    if intent.action == IntentAction.ENTRY:
        session.execute(
            text("""
            INSERT INTO paper_positions (session_id,id,entry_intent_id,status)
            VALUES (:sid,:position,:intent,'OPEN')
        """),
            params,
        )
    else:
        if (
            session.execute(
                text("""
            UPDATE paper_positions SET status='CLOSED',exit_intent_id=:intent,
                realized_gross=:gross,realized_net=:net
            WHERE session_id=:sid AND id=:position AND status IN ('OPEN','UNRESOLVED')
            RETURNING id
        """),
                params | {"gross": realized_gross, "net": realized_net},
            ).scalar_one_or_none()
            is None
        ):
            raise LiveDomainError("Paper exit requires a position that is still open")
    session.execute(
        text("""
        UPDATE paper_accounts SET cash=cash+:delta, revision=revision+1 WHERE session_id=:sid
    """),
        params | {"delta": sum((fill.cash_flow for fill in fills), Decimal(0)) - fee},
    )


def cancel_outstanding(session: Session, session_id: UUID, reason: str) -> None:
    session.execute(
        text("""
        UPDATE paper_intents SET state='CANCELLED', reason=:reason
        WHERE session_id=:sid AND state IN ('PENDING_ACTIVATION','ACTIVE')
    """),
        {"sid": session_id, "reason": reason},
    )
