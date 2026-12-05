"""One-connection subscription union and completed-candle preparation."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, time, timedelta
from uuid import uuid4

import pytest

from app.application.live.ingestion import PendingInput
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_calendar import ScheduledKind, ScheduledOptionAction
from app.domain.live.option_strategy import OptionFrame, OptionModel
from app.domain.live.values import canonical_json
from app.domain.model2.calendar import Model2Calendar
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.model2_provider import Subscription
from app.infrastructure.live.option_market_runtime import OptionSubscription
from app.infrastructure.live.option_provider import entry_candles, option_provider_source
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_preparation import Broker
from tests.live.test_option_strategy import event_for


def targets():
    calendar = calendar_for()
    day = datetime(2026, 11, 30, 14, tzinfo=EXCHANGE_ZONE)
    core = calendar.calendar
    legacy_calendar = Model2Calendar(
        core.version,
        day.date(),
        day.date() + timedelta(days=1),
        tuple(
            row
            for row in core.sessions
            if day.date() <= row.session_date <= day.date() + timedelta(days=1)
        ),
        (day.date() + timedelta(days=1),),
        core.provenance,
        core.expiry_reference,
    )
    legacy = Subscription(
        uuid4(),
        legacy_calendar,
        ("NSE_INDEX|OLD", "NSE_INDEX|VIX"),
        "NSE_INDEX|OLD",
        "NSE_INDEX|VIX",
        (),
    )
    profile = Broker().profile()
    expanded = OptionSubscription(
        uuid4(), uuid4(), profile, calendar, ("NSE_INDEX|PINNED", "NSE_INDEX|VIX"), ()
    )
    return day, legacy, expanded


def test_legacy_and_expanded_share_one_connection_and_close_cleanly():
    async def exercise():
        now, legacy, expanded = targets()
        opened, closed = [], []

        async def connect(keys, generation):
            opened.append((keys, generation))
            try:
                yield (
                    PendingInput(
                        InputKind.QUOTE_PATCH,
                        InputOrigin.WS_UPDATE,
                        now,
                        1,
                        generation,
                        canonical_json({"fields": {"last_price": "10"}}),
                        instrument_key=keys[0],
                    ),
                )
                await asyncio.Event().wait()
            finally:
                closed.append(keys)

        source = option_provider_source(
            lambda: None, lambda: legacy, lambda: (expanded,), connect, cap=4, clock=lambda: now
        )
        try:
            packet = await asyncio.wait_for(anext(source), 2)
            assert packet[0].kind == InputKind.QUOTE_PATCH
            assert opened == [(tuple(sorted(set((*legacy.keys, *expanded.keys)))), 1)]
        finally:
            await source.aclose()
        assert len(closed) == 1

    asyncio.run(exercise())


def test_combined_capacity_block_is_explicit_and_preserves_legacy_feed():
    async def exercise():
        now, legacy, expanded = targets()
        opened = []

        async def connect(keys, generation):
            opened.append(keys)
            yield (
                PendingInput(
                    InputKind.QUOTE_PATCH,
                    InputOrigin.WS_UPDATE,
                    now,
                    1,
                    generation,
                    canonical_json({"fields": {"last_price": "10"}}),
                    instrument_key=keys[0],
                ),
            )
            await asyncio.Event().wait()

        source = option_provider_source(
            lambda: None, lambda: legacy, lambda: (expanded,), connect, cap=2, clock=lambda: now
        )
        try:
            blocked = (await asyncio.wait_for(anext(source), 2))[0]
            body = json.loads(blocked.payload_json)
            assert body["purpose"] == "OPTION_SUBSCRIPTION_BLOCKED"
            assert body["trial_ids"] == [str(expanded.trial_id)]
            assert (await asyncio.wait_for(anext(source), 2))[0].kind == InputKind.QUOTE_PATCH
            assert opened == [tuple(sorted(legacy.keys))]
        finally:
            await source.aclose()

    asyncio.run(exercise())


def test_retry_candle_fetch_uses_its_new_completed_boundary():
    class Candles:
        async def intraday_minutes(self, key, interval):
            return [
                ["2026-11-30T15:15:00+05:30", 10, 10, 10, 10, 0],
                ["2026-11-30T15:20:00+05:30", 20, 20, 20, 20, 0],
            ]

    async def exercise():
        for clock, value in ((time(15, 20), "10"), (time(15, 25), "20")):
            end = datetime.combine(datetime(2026, 11, 30).date(), clock, EXCHANGE_ZONE)
            result = await entry_candles(
                Candles(),
                "NSE_INDEX|PINNED",
                end,
                1,
                clock=lambda end=end: end + timedelta(seconds=1),
            )
            assert len(result) == 1 and result[0].source_at == end
            assert json.loads(result[0].payload_json)["close"] == value

    asyncio.run(exercise())


def test_option_frame_cannot_expose_future_or_other_stream_data():
    cut = event_for(10)
    for observation in (
        replace(cut, sequence=11),
        replace(cut, stream_id=uuid4()),
        replace(cut, available_at=cut.available_at + timedelta(seconds=1)),
    ):
        with pytest.raises(LiveDomainError):
            OptionFrame(cut, (observation,))


def test_monitor_backfill_only_exposes_completed_same_session_vix_bars():
    class Candles:
        async def intraday_minutes(self, key, interval):
            assert key == "NSE_INDEX|VIX" and interval == 5
            return [
                [stamp, 14, 14, 14, 14, 0]
                for stamp in (
                    "2026-11-29T15:20:00+05:30",
                    "2026-11-30T09:10:00+05:30",
                    "2026-11-30T09:15:00+05:30",
                    "2026-11-30T09:20:00+05:30",
                    "2026-11-30T09:25:00+05:30",
                )
            ]

    async def exercise():
        end = datetime(2026, 11, 30, 9, 25, tzinfo=EXCHANGE_ZONE)
        result = await entry_candles(
            Candles(),
            "NSE_INDEX|VIX",
            end,
            1,
            clock=lambda: end + timedelta(seconds=1),
            lookback=timedelta(minutes=35),
        )
        assert [row.source_at for row in result] == [end - timedelta(minutes=5), end]

    asyncio.run(exercise())


def test_held_expanded_model2_fetches_vix_history_using_real_instrument_key():
    async def exercise():
        now, _, expanded = targets()
        action = ScheduledOptionAction(
            index=expanded.profile.index,
            model=OptionModel.MODEL2,
            kind=ScheduledKind.ENTRY,
            at=now - timedelta(days=1),
            expiry=now.date(),
        )
        expanded = replace(expanded, held=True, actions=(action,))
        calls = []

        class Candles:
            async def intraday_minutes(self, key, interval):
                calls.append((key, interval))
                return [["2026-11-30T13:55:00+05:30", 14, 14, 14, 14, 0]]

        async def connect(keys, generation):
            await asyncio.Event().wait()
            yield ()

        source = option_provider_source(
            Candles, lambda: None, lambda: (expanded,), connect, cap=4, clock=lambda: now
        )
        try:
            packet = await asyncio.wait_for(anext(source), 2)
            assert len(packet) == 1 and packet[0].kind == InputKind.BAR_FINAL
            assert calls == [(expanded.profile.vix_key, 5)]
        finally:
            await source.aclose()

    asyncio.run(exercise())


def test_provisional_close_fetch_runs_after_socket_session_without_opening_a_connection():
    async def exercise():
        _, _, expanded = targets()
        close = datetime(2026, 11, 30, 15, 30, tzinfo=EXCHANGE_ZONE)
        expanded = replace(expanded, held=True, keys=(), settlement_close=close)

        class Candles:
            async def intraday_minutes(self, key, interval):
                assert key == expanded.profile.spot_key
                return [["2026-11-30T15:25:00+05:30", 25400, 25400, 25400, 25400, 0]]

        async def connect(keys, generation):
            raise AssertionError("An after-close reference does not require a market socket")
            yield ()

        source = option_provider_source(
            Candles,
            lambda: None,
            lambda: (expanded,),
            connect,
            cap=4,
            clock=lambda: close + timedelta(seconds=1),
        )
        try:
            packet = await asyncio.wait_for(anext(source), 2)
            assert len(packet) == 1 and packet[0].kind == InputKind.BAR_FINAL
            assert (
                packet[0].source_at == close
                and packet[0].instrument_key == expanded.profile.spot_key
            )
        finally:
            await source.aclose()

    asyncio.run(exercise())


def test_model_five_retry_fetches_original_opening_and_current_entry_candles():
    async def exercise():
        _, _, expanded = targets()
        now = datetime(2026, 11, 30, 9, 25, tzinfo=EXCHANGE_ZONE)
        action = ScheduledOptionAction(
            index=expanded.profile.index,
            model=OptionModel.MODEL5,
            expiry=now.date(),
            kind=ScheduledKind.ENTRY,
            at=now,
            attempt=2,
        )
        expanded = replace(expanded, actions=(action,))

        class Candles:
            async def intraday_minutes(self, key, interval):
                return [
                    ["2026-11-30T09:15:00+05:30", 10, 10, 10, 10, 0],
                    ["2026-11-30T09:20:00+05:30", 20, 20, 20, 20, 0],
                ]

        async def connect(keys, generation):
            await asyncio.Event().wait()
            yield ()

        source = option_provider_source(
            Candles, lambda: None, lambda: (expanded,), connect, cap=4, clock=lambda: now
        )
        seen = set()
        try:
            for _ in range(4):
                batch = await asyncio.wait_for(anext(source), 2)
                seen.update((row.instrument_key, row.source_at) for row in batch)
            assert seen == {
                (key, boundary)
                for key in (expanded.profile.spot_key, expanded.profile.vix_key)
                for boundary in (now - timedelta(minutes=5), now)
            }
        finally:
            await source.aclose()

    asyncio.run(exercise())
