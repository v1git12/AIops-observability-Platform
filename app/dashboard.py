"""Whole-app snapshot for the Dashboard tab: health, incidents, agents, LLM usage, runbook, service golden signals.

Cheap by design (a handful of indexed queries) because the UI polls it every few seconds. Never includes scenario
ground truth; the active fault is reported by id exactly as `/api/sim/status` already does.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .kpi import PRICE_IN_PER_MTOK, PRICE_OUT_PER_MTOK, _pct

AGENTS = ("observability", "sre", "rca")


def _ts(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


def snapshot(db, orch, sim, runbook, query, settings) -> dict[str, Any]:
    incidents = orch.list_incidents()  # newest first
    by_state: dict[str, int] = {}
    for i in incidents:
        by_state[i["state"]] = by_state.get(i["state"], 0) + 1
    open_inc = next((i for i in incidents if not i["resolved_at"]), None)
    done = [i for i in incidents if i["resolved_at"]]
    mttr = [_ts(i["resolved_at"]) - _ts(i["opened_at"]) for i in done if i["state"] in ("RESOLVED", "CLOSED")]
    real = [i for i in incidents if i["state"] != "DISMISSED"]
    sre_fixed = sum(i["resolved_by"] == "sre" for i in real)

    # agents: live status from the open incident's events, totals from all finished steps
    totals = {r["agent"]: r for r in db.query(
        "SELECT agent, COUNT(*) AS runs, MAX(ts) AS last_ts FROM events WHERE type='step.finished' GROUP BY agent")}
    live: dict[str, dict[str, Any]] = {a: {"started": 0, "finished": 0, "error": False, "tool": None} for a in AGENTS}
    if open_inc:
        for e in db.query("SELECT type, agent, data FROM events WHERE incident_id=? AND agent IS NOT NULL ORDER BY id",
                          (open_inc["incident_id"],)):
            a = live.get(e["agent"])
            if a is None:
                continue
            if e["type"] == "step.started":
                a["started"] += 1
                a["tool"] = None
            elif e["type"] == "step.finished":
                a["finished"] += 1
            elif e["type"] == "agent.error":
                a["error"] = True
            elif e["type"] == "tool.called":
                from .db import loads
                a["tool"] = (loads(e["data"]) or {}).get("tool")
    agents = {}
    for a in AGENTS:
        l = live[a]
        status = "error" if l["error"] else "running" if l["started"] > l["finished"] else "done" if l["started"] else "idle"
        agents[a] = {"status": status, "tool": l["tool"] if status == "running" else None,
                     "runs": totals.get(a, {}).get("runs", 0), "last_ts": totals.get(a, {}).get("last_ts")}
    agents["human"] = {"status": "waiting" if open_inc and open_inc["state"] == "AWAITING_HUMAN" else "idle",
                       "runs": db.query("SELECT COUNT(*) AS n FROM events WHERE type='human.decision'")[0]["n"], "tool": None, "last_ts": None}

    calls = db.query("SELECT agent, latency_ms, input_tokens, output_tokens, retries, error, mock FROM llm_calls ORDER BY id")
    lat = [c["latency_ms"] for c in calls if c["latency_ms"] is not None]
    per_agent = {a: {"calls": 0, "tokens": 0} for a in AGENTS}
    for c in calls:
        if c["agent"] in per_agent:
            per_agent[c["agent"]]["calls"] += 1
            per_agent[c["agent"]]["tokens"] += (c["input_tokens"] or 0) + (c["output_tokens"] or 0)
    cost = sum((c["input_tokens"] or 0) * PRICE_IN_PER_MTOK + (c["output_tokens"] or 0) * PRICE_OUT_PER_MTOK for c in calls) / 1e6
    entries = runbook.all()

    services = []
    for sv in query.live_overview(orch.rules, 60, feed=False)["services"]:
        services.append({"service": sv["service"], "version": sv["version"], "breached": sv["breached"], "red": sv["red"],
                         "breaching_metrics": [m for m, v in sv["metrics"].items() if v["breached"]]})

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": {"mock": settings.mock_mode, "model": settings.model},
        "sim": sim.status(),
        "incidents": {"total": len(incidents), "by_state": by_state, "open": open_inc, "recent": incidents[:8],
                      "awaiting_human": by_state.get("AWAITING_HUMAN", 0), "sre_resolved": sre_fixed,
                      "auto_resolution_rate": round(sre_fixed / len(real), 3) if real else None,
                      "mttr_s": round(sum(mttr) / len(mttr), 1) if mttr else None},
        "agents": agents,
        "llm": {"calls": len(calls), "tokens_in": sum(c["input_tokens"] or 0 for c in calls),
                "tokens_out": sum(c["output_tokens"] or 0 for c in calls), "errors": sum(1 for c in calls if c["error"]),
                "retries": sum(1 for c in calls if c["retries"]), "p95_ms": _pct(lat, 0.95), "est_cost_usd": round(cost, 4),
                "recent_latency_ms": [round(x) for x in lat[-40:]], "by_agent": per_agent,
                "all_mock": bool(calls) and all(c["mock"] for c in calls)},
        "runbook": {"entries": len(entries), "learned": sum(e.added_by == "human" for e in entries)},
        "services": services,
    }
