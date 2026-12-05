"""Run and replay the same causal fixture reducer on committed journal inputs."""

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal, DecimalException
from uuid import UUID

from app.domain.live.algorithm import (
    EvaluationFrame,
    LiveAlgorithm,
    State,
    StrategyTransition,
    TrialContext,
    Trigger,
)
from app.domain.live.clock import timer_identity
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.features import CompletedBar, Fidelity, FixtureFeatures
from app.domain.live.registry import resolve_algorithm
from app.domain.live.values import canonical_hash, canonical_json

_TRIGGER = {
    InputKind.QUOTE_PATCH: Trigger.QUOTE,
    InputKind.BAR_FINAL: Trigger.BAR_FINAL,
    InputKind.TIMER: Trigger.TIMER,
    InputKind.MARKET_STATUS: Trigger.SESSION_CHANGE,
}


@dataclass(frozen=True, slots=True)
class Checkpoint:
    state: State
    features: FixtureFeatures
    sequence: int = 0
    available_at: datetime | None = None
    stream_id: UUID | None = None
    runtime_epoch: UUID | None = None
    observations: tuple[InputEnvelope, ...] = ()
    timers: frozenset[str] = frozenset()
    paused: bool = False

    def serialize(self) -> bytes:
        """Store bounded state and bar history, with immutable references to quotes."""
        body = canonical_json(
            {
                "schema": "stockbot.fixture-checkpoint.v1",
                "state_schema": self.state.schema,
                "state": self.state.read(),
                "sequence": self.sequence,
                "available_at": self.available_at,
                "stream_id": str(self.stream_id) if self.stream_id else None,
                "runtime_epoch": str(self.runtime_epoch) if self.runtime_epoch else None,
                "observations": [[row.sequence, row.content_hash] for row in self.observations],
                "timers": sorted(self.timers),
                "features": asdict(self.features),
                "paused": self.paused,
            }
        )
        if len(body) > 1024 * 1024:
            raise LiveDomainError("Fixture checkpoint exceeded its storage bound")
        return body

    @classmethod
    def restore(
        cls, encoded: bytes, observation_at: Callable[[int], InputEnvelope]
    ) -> "Checkpoint":
        if len(encoded) > 1024 * 1024:
            raise LiveDomainError("Fixture checkpoint exceeds its storage bound")
        try:
            data = json.loads(encoded)
            if data["schema"] != "stockbot.fixture-checkpoint.v1":
                raise LiveDomainError("Unknown fixture checkpoint schema")
            stream = UUID(data["stream_id"]) if data["stream_id"] else None
            epoch = UUID(data["runtime_epoch"]) if data["runtime_epoch"] else None
            available = (
                datetime.fromisoformat(data["available_at"]) if data["available_at"] else None
            )
            observations = tuple(observation_at(sequence) for sequence, _ in data["observations"])
            if len(observations) > 32 or any(
                event.sequence != sequence
                or event.sequence > data["sequence"]
                or event.content_hash != digest
                or event.stream_id != stream
                or event.runtime_epoch != epoch
                or available is None
                or event.available_at > available
                for event, (sequence, digest) in zip(
                    observations, data["observations"], strict=True
                )
            ):
                raise LiveDomainError("Fixture checkpoint observation reference does not match")
            raw_features = data["features"]
            features = FixtureFeatures(
                raw_features["instrument_key"],
                Fidelity(raw_features["required_fidelity"]),
                raw_features["minimum_samples"],
                tuple(
                    CompletedBar(
                        bar["instrument_key"],
                        datetime.fromisoformat(bar["start"]),
                        datetime.fromisoformat(bar["end"]),
                        datetime.fromisoformat(bar["available_at"]),
                        Decimal(bar["high"]),
                        Decimal(bar["low"]),
                        Decimal(bar["close"]),
                        bar["volume"],
                        Fidelity(bar["fidelity"]),
                        bar["input_sequence"],
                    )
                    for bar in raw_features["bars"]
                ),
            )
            if any(
                available is None
                or bar.available_at > available
                or bar.input_sequence > data["sequence"]
                for bar in features.bars
            ):
                raise LiveDomainError("Checkpoint contains future bar evidence")
            checkpoint = cls(
                State.freeze(data["state_schema"], data["state"]),
                features,
                sequence=data["sequence"],
                available_at=available,
                stream_id=stream,
                runtime_epoch=epoch,
                observations=observations,
                timers=frozenset(data["timers"]),
                paused=data["paused"],
            )
        except (KeyError, TypeError, ValueError, DecimalException, RecursionError) as exc:
            raise LiveDomainError("Invalid fixture checkpoint") from exc
        if checkpoint.serialize() != encoded:
            raise LiveDomainError("Fixture checkpoint does not have its canonical shape")
        return checkpoint


@dataclass(frozen=True, slots=True)
class Evaluated:
    checkpoint: Checkpoint
    transition: StrategyTransition
    evidence_hash: str
    parameter_version_id: UUID
    parameter_hash: str


class FixtureEvaluation:
    def __init__(
        self, identity: tuple[str, str, str], context: TrialContext, *, activation_sequence: int
    ) -> None:
        if activation_sequence < 1:
            raise LiveDomainError("Evaluation requires an explicit committed activation sequence")
        self._algorithm: LiveAlgorithm = resolve_algorithm(identity, context)
        self._identity = identity
        self._context = context
        self._activation_sequence = activation_sequence

    def initialize(self) -> Checkpoint:
        return Checkpoint(
            self._algorithm.initialize(self._context),
            FixtureFeatures(
                self._algorithm.descriptor.instruments[0], Fidelity.PROVIDER_COMPLETE, 3
            ),
        )

    def step(
        self, prior: Checkpoint, event: InputEnvelope, *, open_position: bool = False
    ) -> Evaluated:
        if "FIXTURE_ONLY" not in event.quality:
            raise LiveDomainError("The fixture evaluator requires synthetic journal evidence")
        if (
            event.sequence <= prior.sequence
            or (prior.stream_id is not None and event.stream_id != prior.stream_id)
            or (prior.runtime_epoch is not None and event.runtime_epoch != prior.runtime_epoch)
            or (prior.available_at is not None and event.available_at < prior.available_at)
        ):
            raise LiveDomainError("Journal order, stream or availability is discontinuous")
        if prior.state.schema != self._algorithm.descriptor.state_schema:
            raise LiveDomainError("Strategy checkpoint schema does not match the live adapter")

        paused = prior.paused or event.kind == InputKind.GAP
        observations = prior.observations if not paused else ()
        features = prior.features.reset() if paused else prior.features
        if not paused and event.kind in {InputKind.WARMUP, InputKind.BAR_FINAL}:
            features = features.push(
                _bar_from_event(event), at=event.available_at, sequence=event.sequence
            )
        if (
            not paused
            and event.kind == InputKind.QUOTE_PATCH
            and event.instrument_key in self._algorithm.descriptor.instruments
            and event.origin in {InputOrigin.WS_INITIAL_SNAPSHOT, InputOrigin.WS_UPDATE}
        ):
            observations = tuple(
                item for item in observations if item.instrument_key != event.instrument_key
            )
            observations += (event,)
        triggers: frozenset[Trigger] = frozenset()
        timers = prior.timers
        candidate = _TRIGGER.get(event.kind)
        if event.kind == InputKind.TIMER:
            if event.origin != InputOrigin.SYSTEM:
                raise LiveDomainError("Timer input requires system provenance")
            timer = timer_identity(event.payload, event.received_at)
            if timer in timers:
                candidate = None
            else:
                if len(timers) >= 4096:
                    raise LiveDomainError("Fixture timer evidence exceeded its bound")
                timers |= frozenset({timer})
        if (
            candidate is not None
            and not paused
            and event.sequence > self._activation_sequence
            and event.origin != InputOrigin.WS_INITIAL_SNAPSHOT
            and (event.origin != InputOrigin.REST_HISTORY or event.kind == InputKind.BAR_FINAL)
        ):
            triggers = frozenset({candidate}) & self._algorithm.descriptor.triggers
        frame = EvaluationFrame(event, triggers, observations, open_position, features.values())
        transition = StrategyTransition(prior.state)
        if triggers:
            try:
                transition = self._algorithm.reduce(prior.state, frame)
                self._validate_transition(transition)
            except Exception as exc:
                raise LiveDomainError("ALGORITHM_CONTRACT_ERROR") from exc
        checkpoint = replace(
            prior,
            state=transition.state,
            sequence=event.sequence,
            available_at=event.available_at,
            stream_id=event.stream_id,
            runtime_epoch=event.runtime_epoch,
            observations=observations,
            timers=timers,
            paused=paused,
            features=features,
        )
        digest = canonical_hash(
            {
                "algorithm": self._identity,
                "artifact": self._algorithm.descriptor.artifact_digest,
                "parameter_version": str(self._context.parameter_version_id),
                "parameters_hash": self._context.parameters.digest,
                "input": [
                    str(event.stream_id),
                    str(event.runtime_epoch),
                    event.sequence,
                    event.content_hash,
                    event.received_at,
                    event.available_at,
                ],
                "sources": [[item.sequence, item.content_hash] for item in observations],
                "feature_version": self._algorithm.descriptor.feature_versions,
                "feature_sources": [bar.input_sequence for bar in features.bars],
                "feature_values": frame.feature_values,
                "before": prior.state.digest,
                "after": transition.state.digest,
                "reasons": transition.reasons,
                "intents": [
                    [item.action, item.instrument_key, item.units] for item in transition.intents
                ],
                "open_position": open_position,
            }
        )
        return Evaluated(
            checkpoint,
            transition,
            digest,
            self._context.parameter_version_id,
            self._context.parameters.digest,
        )

    def _validate_transition(self, output: StrategyTransition) -> None:
        if (
            output.state.schema != self._algorithm.descriptor.state_schema
            or len(output.intents) > 16
            or len(output.reasons) > 16
            or any(
                not isinstance(reason, str) or not 1 <= len(reason) <= 80
                for reason in output.reasons
            )
            or any(
                item.instrument_key not in self._algorithm.descriptor.instruments
                or type(item.units) is not int
                or item.units < 1
                for item in output.intents
            )
        ):
            raise LiveDomainError("Invalid fixture transition")


def replay(evaluator: FixtureEvaluation, events: Iterable[InputEnvelope]) -> Iterator[Evaluated]:
    """Replay streams in bounded memory with no persistence or order side effects."""
    checkpoint = evaluator.initialize()
    for event in events:
        result = evaluator.step(checkpoint, event)
        checkpoint = result.checkpoint
        yield result


def _bar_from_event(event: InputEnvelope) -> CompletedBar:
    if not event.instrument_key or event.origin != InputOrigin.REST_HISTORY:
        raise LiveDomainError("Completed bar needs instrument and history provenance")
    body = event.payload
    try:
        return CompletedBar(
            event.instrument_key,
            datetime.fromisoformat(body["start"]),
            datetime.fromisoformat(body["end"]),
            event.available_at,
            Decimal(body["high"]),
            Decimal(body["low"]),
            Decimal(body["close"]),
            body["volume"],
            Fidelity(body["fidelity"]),
            event.sequence,
        )
    except (KeyError, TypeError, ValueError, DecimalException) as exc:
        raise LiveDomainError("Invalid journaled fixture bar") from exc
