from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_settings_reject_non_positive_dependency_timeout() -> None:
    with pytest.raises(ValidationError):
        Settings(dependency_timeout_seconds=0)


def test_settings_expose_independent_redis_urls() -> None:
    settings = Settings(
        celery_broker_url="redis://localhost:6379/0",
        realtime_redis_url="redis://localhost:6379/2",
    )

    assert settings.celery_broker_url != settings.realtime_redis_url
    assert settings.api_version == "v1"


def test_production_settings_reject_localhost_database() -> None:
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(
            environment="production",
            database_url="postgresql+psycopg://stockbot:stockbot@localhost:5432/stockbot",
        )


@pytest.mark.parametrize(
    ("trials", "paper", "message"),
    [(True, False, "LIVE_TRIALS_ENABLED"), (False, True, "LIVE_PAPER_ENABLED")],
)
def test_live_flags_require_their_prerequisites(trials: bool, paper: bool, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(live_data_enabled=False, live_trials_enabled=trials, live_paper_enabled=paper)


def test_disabled_live_data_does_not_require_a_token_file() -> None:
    settings = Settings(
        live_data_enabled=False,
        live_trials_enabled=False,
        live_paper_enabled=False,
        upstox_token_file=None,
    )
    assert settings.upstox_token_file is None
    assert "upstox_token_file" not in repr(settings)
    assert "upstox_token_file" not in settings.model_dump()
