
"""Local-only controlled-price UI harness; never mount this in the normal API."""
import os

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.main import create_app
from scripts.model2_continuous_simulation import Simulation
from scripts.verify_model2_http_lifecycle import FRONTEND_ORIGIN
from tests.test_security_observability import FakeAuthStore, FakeRateLimiter

url = os.environ["STOCKBOT_TEST_DATABASE_URL"]
if (
    os.environ.get("STOCKBOT_ENV") != "test"
    or make_url(url).database != "stockbot_test"
    or make_url(url).host != "127.0.0.1"
):
    raise RuntimeError("Requires the isolated loopback test database")
os.environ["MODEL2_ENABLED"] = "true"
get_settings.cache_clear()
settings = get_settings().model_copy(
    update={
        "live_data_enabled": True,
        "live_trials_enabled": True,
        "live_paper_enabled": True,
        "authentication_required": True,
        "cors_origins": [FRONTEND_ORIGIN, "http://127.0.0.1:5174", "http://localhost:5174"],
    }
)
app = create_app(settings=settings)
factory = sessionmaker(create_engine(url), autoflush=False, expire_on_commit=False)
app.state.session_factory = factory
app.state.realtime_ticket_store = FakeAuthStore()
app.state.rate_limiter = FakeRateLimiter()

simulator = Simulation(app, factory, settings)


@app.get("/api/v1/ui-test")
def status():
    return dict(simulator.state)


@app.post("/api/v1/ui-test/{action}")
def control(action: str):
    try:
        return simulator.control(action)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
