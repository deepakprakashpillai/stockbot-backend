"""Synthetic strategy that exercises the live interface with no market assumptions."""

from app.domain.live.algorithm import (
    Descriptor,
    EvaluationFrame,
    FixtureIntent,
    IntentAction,
    State,
    StrategyTransition,
    TrialContext,
    Trigger,
)
from app.domain.live.errors import LiveDomainError
from app.domain.live.fixture_identity import FIXTURE_SOURCE_SHA256

_KEY = "FIXTURE|INDEX"


class FixtureAlgorithm:
    descriptor = Descriptor(
        key="live_fixture",
        code_version="fixture-1",
        adapter_version="1",
        state_schema="stockbot.fixture-state.v1",
        parameter_schema="stockbot.fixture-parameters.v1",
        instruments=(_KEY,),
        triggers=frozenset({Trigger.TIMER, Trigger.FILL}),
        fixture_only=True,
        artifact_digest=FIXTURE_SOURCE_SHA256,
        supported_modes=frozenset({"SHADOW", "PAPER"}),
        feature_versions=("fixture-window-rsi-vwap.v1",),
    )

    def initialize(self, context: TrialContext) -> State:
        if (
            context.parameters.schema != self.descriptor.parameter_schema
            or context.parameters.read()
        ):
            raise LiveDomainError("Fixture requires its exact empty parameter schema")
        return State.freeze(self.descriptor.state_schema, {"last_action_sequence": 0})

    def reduce(self, state: State, frame: EvaluationFrame) -> StrategyTransition:
        if Trigger.TIMER not in frame.triggers:
            return StrategyTransition(state, ("FIXTURE_HOLD",))
        phase = frame.event.payload.get("fixture_action")
        action = None
        if phase == "entry" and not frame.open_position and frame.observations:
            action = IntentAction.ENTRY
        elif phase == "exit" and frame.open_position:
            action = IntentAction.EXIT
        if action is None:
            return StrategyTransition(state, ("FIXTURE_NO_ACTION",))
        updated = State.freeze(state.schema, {"last_action_sequence": frame.event.sequence})
        return StrategyTransition(
            updated, (f"FIXTURE_{action}",), (FixtureIntent(action, _KEY, 1),)
        )
