"""FastAPI app: API routes, SSE stream and static UI."""
from __future__ import annotations

import asyncio
from contextlib import aclosing, asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings, load_settings
from .db import Database
from .events import EventBus, format_sse
from .llm import LLMClient
from .otel.instrument import AgentTelemetry
from .otel.query import TelemetryQuery
from .otel.store import TelemetryStore
from .simulator import Simulator
from .agents.base import AgentContext
from .chatbot import Chatbot
from .autopilot import Autopilot
from .demo import DemoSeeder
from . import kpi
from .orchestrator import Orchestrator
from .routes import router
from .runbook import Runbook
from .thresholds import load_rules


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.db = Database(settings.db_path)
        app.state.bus = EventBus(app.state.db)
        app.state.llm = LLMClient(settings, app.state.db)
        app.state.telemetry = AgentTelemetry(app.state.db, settings.otlp_endpoint)
        app.state.store = TelemetryStore(app.state.db)
        app.state.query = TelemetryQuery(app.state.db)
        app.state.sim = Simulator(app.state.store, settings,
                                  on_event=lambda t, d: app.state.bus.publish(f"sim.{t}", data=d))
        app.state.runbook = Runbook(settings.runbook_path, settings.data_dir / "runbook.json")
        ctx = AgentContext(llm=app.state.llm, bus=app.state.bus, db=app.state.db, telemetry=app.state.telemetry)
        app.state.orch = Orchestrator(ctx, app.state.sim, app.state.query, app.state.runbook, settings,
                                      load_rules(settings.data_dir / "thresholds.json"))
        app.state.chatbot = Chatbot(app.state.llm, app.state.orch, app.state.runbook, app.state.sim,
                                    kpi_summary=lambda: kpi.compact_summary(app.state.db, app.state.sim.scenarios))
        app.state.demo = DemoSeeder(app.state.orch, app.state.sim)
        app.state.autopilot = Autopilot(app.state.orch, app.state.sim, app.state.bus, settings)
        app.state.orch.recover()
        sim_task = None
        if settings.sim_autostart:
            app.state.sim.warmup(20)
            sim_task = asyncio.create_task(app.state.sim.run())
            app.state.orch.start()
            app.state.autopilot.start()
        app.state.bus.publish("system.hello", data={"mock": settings.mock_mode, "model": settings.model})
        yield
        await app.state.autopilot.stop()
        await app.state.demo.stop()
        await app.state.orch.stop()
        if sim_task:
            sim_task.cancel()
            with suppress(asyncio.CancelledError):
                await sim_task
        app.state.sim.shutdown()
        await app.state.llm.aclose()
        app.state.telemetry.shutdown()
        app.state.db.close()

    app = FastAPI(title="AIOps Agents", lifespan=lifespan)
    app.include_router(router)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/config")
    async def config():
        # Never include the API key here.
        return {"mock": settings.mock_mode, "model": settings.model}

    @app.get("/api/events")
    async def events(request: Request):
        bus: EventBus = request.app.state.bus
        try:
            last_id = int(request.headers.get("last-event-id", "0"))
        except ValueError:
            last_id = 0

        async def stream():
            async with aclosing(bus.subscribe(last_id)) as events:  # always unsubscribe on disconnect
                async for ev in events:
                    yield format_sse(ev)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # Static UI last so it never shadows /api routes.
    settings.static_dir.mkdir(exist_ok=True)
    app.mount("/", StaticFiles(directory=settings.static_dir, html=True), name="static")
    return app


app = create_app()
