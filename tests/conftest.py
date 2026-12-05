import pytest

from app.config import Settings
from app.db import Database
from app.events import EventBus


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    return Settings(openrouter_api_key="", db_path=":memory:", sim_autostart=False, mock_delay_seconds=0,
                    runbook_path=str(tmp_path / "runbook.json"))


@pytest.fixture
def db():
    d = Database(":memory:")
    yield d
    d.close()


@pytest.fixture
def bus(db):
    return EventBus(db)


T0 = 1_800_000_000_000_000_000  # fake clock origin (ns)
STEP = 1_000_000_000


class World:
    """Simulator + store + query + rules on a fake 1 s clock, for deterministic telemetry tests."""

    def __init__(self, db, settings, seed=1):
        from app.otel.query import TelemetryQuery
        from app.otel.store import TelemetryStore
        from app.simulator import Simulator
        from app.thresholds import load_rules
        self.db, self.settings = db, settings
        self.store = TelemetryStore(db)
        self.events = []
        self.sim = Simulator(self.store, settings, seed=seed, on_event=lambda t, d: self.events.append((t, d)))
        self.q = TelemetryQuery(db)
        self.rules = load_rules(settings.data_dir / "thresholds.json")
        self.n = 0

    @property
    def now(self):
        return T0 + self.n * STEP

    def tick(self, k=1):
        for _ in range(k):
            self.n += 1
            self.sim.tick(T0 + self.n * STEP)

    def breaches(self, **kw):
        from app.thresholds import evaluate
        return evaluate(self.q, self.rules, self.now, **kw)


@pytest.fixture
def world(db, settings):
    w = World(db, settings)
    w.tick(20)  # healthy history
    yield w
    w.sim.shutdown()
