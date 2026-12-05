"""An explicit live allowlist, independent of the historical strategy catalog."""

from app.domain.live.algorithm import LiveAlgorithm, TrialContext
from app.domain.live.errors import LiveDomainError
from app.domain.live.fixture_algorithm import FixtureAlgorithm

_FIXTURE = FixtureAlgorithm()


def resolve_algorithm(identity: tuple[str, str, str], context: TrialContext) -> LiveAlgorithm:
    if identity != _FIXTURE.descriptor.identity:
        raise LiveDomainError("No live adapter exists for this exact algorithm version")
    if not context.fixture_only or context.mode not in _FIXTURE.descriptor.supported_modes:
        raise LiveDomainError("This live adapter accepts only synthetic trial input")
    return _FIXTURE
