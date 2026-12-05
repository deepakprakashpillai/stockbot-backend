import hashlib
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from app.application.live.algorithms import context_for_fixture_version
from app.application.live.evaluation import Checkpoint, FixtureEvaluation, replay
from app.application.live.warmup import completed_bar_inputs
from app.cli.replay_live_trial import main as replay_main
from app.db.models.algorithms import AlgorithmVersion
from app.domain.algorithms import get_algorithm
from app.domain.live import fixture_algorithm
from app.domain.live.algorithm import EvaluationFrame, IntentAction, State, TrialContext
from app.domain.live.clock import exchange_interval
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.features import CompletedBar, Fidelity, FixtureFeatures
from app.domain.live.fixture_algorithm import FixtureAlgorithm
from app.infrastructure.live.history import fixture_journal

_TIME = datetime(2026, 1, 1, 4, tzinfo=UTC)
_KEY = "FIXTURE|INDEX"
_DESCRIPTOR = FixtureAlgorithm.descriptor


def make_evaluator(identity=_DESCRIPTOR.identity, *, fixture=True):
    return FixtureEvaluation(
        identity,
        TrialContext(UUID(int=3), State.freeze(_DESCRIPTOR.parameter_schema, {}), fixture),
        activation_sequence=1,
    )


def journal_event(sequence, kind, payload, *, origin=InputOrigin.SYSTEM, key=None):
    from app.domain.live.values import canonical_hash, canonical_json

    stamp = _TIME + timedelta(seconds=sequence)
    return (
        canonical_json(
            {
                "schema_version": "stockbot.live-input.v1",
                "stream_id": str(UUID(int=1)),
                "runtime_epoch": str(UUID(int=2)),
                "sequence": sequence,
                "instrument_key": key,
                "kind": kind,
                "origin": origin,
                "received_at": stamp,
                "available_at": stamp,
                "ingress_monotonic_ns": sequence,
                "connection_generation": 1,
                "quality": ["FIXTURE_ONLY"],
                "payload": payload,
                "content_hash": canonical_hash(payload),
            }
        )
        + b"\n"
    )


def test_prefix_replay_hash_is_unchanged_by_later_prices_and_has_no_writeback():
    quote = journal_event(
        1,
        InputKind.QUOTE_PATCH,
        {"fields": {"last_price": "10"}},
        origin=InputOrigin.WS_INITIAL_SNAPSHOT,
        key=_KEY,
    )
    signal = journal_event(
        2,
        InputKind.TIMER,
        {
            "timer_id": "entry-one",
            "scheduled_at": _TIME.isoformat(),
            "fixture_action": "entry",
        },
    )

    def run(last_price):
        tail = journal_event(
            3,
            InputKind.QUOTE_PATCH,
            {"fields": {"last_price": last_price}},
            origin=InputOrigin.WS_UPDATE,
            key=_KEY,
        )
        source = io.BytesIO(quote + signal + tail)
        expected_original = source.getvalue()
        results = list(replay(make_evaluator(), fixture_journal(source)))
        assert source.getvalue() == expected_original
        return results

    original, changed = run("11"), run("999")
    assert original[0].transition.intents == ()
    assert original[1].transition.intents[0].action == IntentAction.ENTRY
    assert [value.evidence_hash for value in original[:2]] == [
        value.evidence_hash for value in changed[:2]
    ]
    assert original[2].evidence_hash != changed[2].evidence_hash
    saved = original[1].checkpoint.state
    assert State(saved.schema, saved.body).digest == saved.digest
    checkpoint = original[1].checkpoint
    observations = {row.sequence: row for row in checkpoint.observations}
    assert Checkpoint.restore(checkpoint.serialize(), observations.__getitem__) == checkpoint


def test_fixture_source_matches_its_pinned_digest():
    source = Path(fixture_algorithm.__file__).read_bytes()
    assert hashlib.sha256(source).hexdigest() == _DESCRIPTOR.artifact_digest


def test_replay_cli_labels_outputs_and_leaves_input_file_unchanged(tmp_path, monkeypatch, capsys):
    path = tmp_path / "fixture.jsonl"
    evidence = journal_event(1, InputKind.METADATA, {})
    path.write_bytes(evidence)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "replay_live_trial",
            str(path),
            "--parameter-version",
            str(UUID(int=3)),
            "--activation-sequence",
            "1",
        ],
    )
    assert replay_main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == "REPLAY_DIAGNOSTIC"
    assert output["fixture_only"] is True and output["sequence"] == 1
    assert path.read_bytes() == evidence


def test_activation_duplicate_timer_gap_and_fixture_exit():
    quote = journal_event(
        1,
        InputKind.QUOTE_PATCH,
        {"fields": {"last_price": "10"}},
        origin=InputOrigin.WS_INITIAL_SNAPSHOT,
        key=_KEY,
    )
    timer = {"timer_id": "exit", "scheduled_at": _TIME.isoformat(), "fixture_action": "exit"}
    blob = (
        quote + journal_event(2, InputKind.TIMER, timer) + journal_event(3, InputKind.TIMER, timer)
    )
    blob += journal_event(4, InputKind.GAP, {"cause": "disconnect"})
    blob += journal_event(5, InputKind.TIMER, timer | {"timer_id": "after-gap"})
    evaluator = make_evaluator()
    checkpoint = evaluator.initialize()
    steps = []
    for event in fixture_journal(io.BytesIO(blob)):
        result = evaluator.step(checkpoint, event, open_position=True)
        steps.append(result.transition.intents)
        checkpoint = result.checkpoint
    assert [item.action for item in steps[1]] == [IntentAction.EXIT]
    assert steps[0] == steps[2] == steps[3] == steps[4] == ()
    assert checkpoint.paused and checkpoint.observations == ()


def test_registry_and_frame_refuse_unsupported_algorithms_and_future_data():
    with pytest.raises(LiveDomainError, match="No live adapter"):
        make_evaluator(("historical_algorithm", "1", "1"))
    with pytest.raises(LiveDomainError, match="synthetic"):
        make_evaluator(fixture=False)
    first, future = tuple(
        fixture_journal(
            io.BytesIO(
                journal_event(1, InputKind.METADATA, {}) + journal_event(2, InputKind.METADATA, {})
            )
        )
    )
    with pytest.raises(LiveDomainError, match="future"):
        EvaluationFrame(first, frozenset(), (future,))


def test_saved_fixture_identity_and_historical_registry_stay_independent():
    row = AlgorithmVersion(
        id=UUID(int=3),
        algorithm_key=_DESCRIPTOR.key,
        code_version=_DESCRIPTOR.code_version,
        schema_version=1,
        parameters={},
        archived=False,
        creator_context={
            "fixture_only": "true",
            "adapter_version": _DESCRIPTOR.adapter_version,
            "artifact_digest": _DESCRIPTOR.artifact_digest,
        },
    )
    assert context_for_fixture_version(row, mode="SHADOW").parameter_version_id == row.id
    assert get_algorithm(row.algorithm_key, code_version=row.code_version) is None
    row.creator_context["adapter_version"] = "another"
    with pytest.raises(LiveDomainError, match="exact fixture adapter"):
        context_for_fixture_version(row, mode="SHADOW")


def test_late_bar_and_interval_boundary_preserve_causality_and_reset():
    interval = timedelta(minutes=5)
    assert exchange_interval(_TIME + interval, _TIME, interval)[0] == _TIME + interval
    features = FixtureFeatures(_KEY, Fidelity.PROVIDER_COMPLETE, 3)
    for index, price in enumerate((10, 12, 11)):
        start = _TIME + index * interval
        end = start + interval
        bar = CompletedBar(
            _KEY,
            start,
            end,
            end + timedelta(seconds=2),
            Decimal(price),
            Decimal(price),
            Decimal(price),
            1,
            Fidelity.PROVIDER_COMPLETE,
            index + 1,
        )
        with pytest.raises(LiveDomainError, match="unavailable"):
            features.push(bar, at=end, sequence=index + 1)
        features = features.push(bar, at=bar.available_at, sequence=index + 1)
    assert features.values() == (Decimal(200) / 3, Decimal(11))
    assert features.reset().values() is None


def test_warmup_drops_partial_candle_and_has_no_strategy_trigger():
    rows = [
        [_TIME.isoformat(), 10, 11, 9, 10, 20],
        [(_TIME + timedelta(minutes=1)).isoformat(), 10, 11, 9, 10, 20],
    ]
    result = completed_bar_inputs(
        rows,
        instrument_key=_KEY,
        interval=timedelta(minutes=1),
        received_at=_TIME + timedelta(seconds=61),
        ingress_monotonic_ns=10,
        generation=1,
        warmup=True,
    )
    assert len(result) == 1 and result[0].kind == InputKind.WARMUP
    assert result[0].source_at < result[0].observed_at
    event = next(
        fixture_journal(
            io.BytesIO(
                journal_event(
                    2,
                    InputKind.WARMUP,
                    json.loads(result[0].payload_json),
                    origin=InputOrigin.REST_HISTORY,
                    key=_KEY,
                )
            )
        )
    )
    # Replay time must reflect the time the historical response became available.
    from dataclasses import replace

    event = replace(event, available_at=result[0].observed_at, received_at=result[0].observed_at)
    evaluator = make_evaluator()
    outcome = evaluator.step(evaluator.initialize(), event)
    assert outcome.transition.intents == ()
    assert len(outcome.checkpoint.features.bars) == 1
