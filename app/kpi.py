"""KPI computation for the three agents (System / Process / Quality), from persisted data only.

Sources: `llm_calls` (system), `events` + `incidents` + `handoffs` (process), and the same joined with the scenario
ground truth (quality). Every metric is a dict: key, label, category, value, unit, target, direction, status, series, desc.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .db import Database, loads
from .scenarios import Scenario, score_hypothesis

AGENTS = ("observability", "sre", "rca")
PRICE_IN_PER_MTOK, PRICE_OUT_PER_MTOK = 3.0, 15.0  # USD, Sonnet-class pricing used only for the estimate
SERIES_LEN = 20


def _ts(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _avg(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def _running_rate(flags: list[bool]) -> list[float]:
    out, hits = [], 0
    for i, f in enumerate(flags, 1):
        hits += bool(f)
        out.append(round(hits / i, 3))
    return out[-SERIES_LEN:]


def metric(key: str, label: str, category: str, value: float | None, unit: str, target: float | None = None,
           direction: str = "higher", desc: str = "", series: list[float] | None = None) -> dict[str, Any]:
    status = "na"
    if value is not None and target is not None:
        ok = value >= target if direction == "higher" else value <= target
        near = value >= target * 0.8 if direction == "higher" else value <= target * 1.25
        status = "good" if ok else ("warn" if near else "bad")
    elif value is not None:
        status = "info"
    return {"key": key, "label": label, "category": category, "value": None if value is None else round(value, 4),
            "unit": unit, "target": target, "direction": direction, "status": status, "desc": desc,
            "series": [round(x, 3) for x in (series or [])][-SERIES_LEN:]}


class _Facts:
    """Everything derived once from the DB, shared by the per-agent metric builders."""

    def __init__(self, db: Database, scenarios: dict[str, Scenario]) -> None:
        self.scenarios = scenarios
        self.incidents = []
        for r in db.query("SELECT * FROM incidents ORDER BY opened_at"):
            r["data"] = loads(r["data"]) or {}
            self.incidents.append(r)
        self.events = db.query("SELECT id, ts, type, agent, incident_id, data FROM events ORDER BY id")
        for e in self.events:
            e["data"] = loads(e["data"]) or {}
            e["t"] = _ts(e["ts"])
        self.handoffs = []
        for h in db.query("SELECT data FROM handoffs ORDER BY created_at"):
            self.handoffs.append(loads(h["data"]))
        self.calls = db.query("SELECT * FROM llm_calls WHERE agent IN ('observability','sre','rca') ORDER BY id")
        self.by_inc: dict[str, list[dict[str, Any]]] = {}
        for e in self.events:
            if e["incident_id"]:
                self.by_inc.setdefault(e["incident_id"], []).append(e)
        self.injected = [e for e in self.events if e["type"] == "sim.scenario.injected"]

    def scenario(self, inc: dict[str, Any]) -> Scenario | None:
        return self.scenarios.get(inc["scenario_id"]) if inc["scenario_id"] else None

    def step_times(self, inc_id: str, agent: str, kind: str) -> list[float]:
        return [e["t"] for e in self.by_inc.get(inc_id, []) if e["type"] == f"step.{kind}" and e["agent"] == agent]

    def handoffs_from(self, agent: str) -> list[dict[str, Any]]:
        return [h for h in self.handoffs if h["from_agent"] == agent]

    def inc_handoffs(self, inc_id: str, agent: str) -> list[dict[str, Any]]:
        return [h for h in self.handoffs if h["incident_id"] == inc_id and h["from_agent"] == agent]

    def injection_time(self, inc: dict[str, Any]) -> float | None:
        opened = _ts(inc["opened_at"])
        times = [e["t"] for e in self.injected if e["data"].get("scenario_id") == inc["scenario_id"] and e["t"] <= opened]
        return max(times) if times else None


def _completeness(handoffs: list[dict[str, Any]]) -> tuple[float | None, list[bool]]:
    flags = [bool(h["summary"].strip() and h["evidence"] and h["actions_taken"] and h["confidence"] is not None)
             for h in handoffs]
    return _rate(sum(flags), len(flags)), flags


# ------------------------------------------------------------------------------------------------
def _system(f: _Facts, agent: str) -> list[dict[str, Any]]:
    calls = [c for c in f.calls if c["agent"] == agent]
    lat = [c["latency_ms"] for c in calls if c["latency_ms"] is not None]
    n = len(calls)
    incs = {c["incident_id"] for c in calls if c["incident_id"]}
    cost = sum(c["input_tokens"] * PRICE_IN_PER_MTOK + c["output_tokens"] * PRICE_OUT_PER_MTOK for c in calls) / 1e6
    steps = []
    for inc in f.incidents:
        s, e = f.step_times(inc["incident_id"], agent, "started"), f.step_times(inc["incident_id"], agent, "finished")
        steps += [b - a for a, b in zip(s, e)]
    tool_called = sum(1 for e in f.events if e["type"] == "tool.called" and e["agent"] == agent)
    tool_err = sum(1 for e in f.events if e["type"] == "tool.error" and e["agent"] == agent)
    mock_note = " (mock LLM latency is simulated)" if calls and all(c["mock"] for c in calls) else ""
    return [
        metric("llm_latency_p50", "LLM latency p50", "system", _pct(lat, 0.5), "ms", 3000, "lower", "Median LLM call latency" + mock_note, lat),
        metric("llm_latency_p95", "LLM latency p95", "system", _pct(lat, 0.95), "ms", 8000, "lower", "Tail LLM call latency" + mock_note),
        metric("tokens_per_call", "Tokens per call", "system", _avg([c["input_tokens"] + c["output_tokens"] for c in calls]) if n else None,
               "tokens", None, "lower", "Average input+output tokens",
               [c["input_tokens"] + c["output_tokens"] for c in calls]),
        metric("cost_per_incident", "Est. cost / incident", "system", cost / len(incs) if incs else None, "USD", 0.05, "lower",
               f"Estimated at ${PRICE_IN_PER_MTOK:g}/${PRICE_OUT_PER_MTOK:g} per Mtok in/out"),
        metric("llm_error_rate", "LLM error rate", "system", _rate(sum(1 for c in calls if c["error"]), n), "ratio", 0.02, "lower",
               "Calls that ended in an error after retries"),
        metric("retry_rate", "Retry rate", "system", _rate(sum(1 for c in calls if c["retries"]), n), "ratio", 0.10, "lower",
               "Calls needing an HTTP or schema-repair retry"),
        metric("schema_failure_rate", "Schema validation failures", "system", _rate(sum(1 for c in calls if c["validation_failed"]), n),
               "ratio", 0.05, "lower", "Calls whose first reply failed JSON/schema validation"),
        metric("step_duration_p95", "Agent step duration p95", "system", _pct(steps, 0.95), "s", 30, "lower",
               "Wall time of one agent run, including tool waits (confirmation, verification)", steps),
        metric("tool_error_rate", "Tool error rate", "system", _rate(tool_err, tool_called), "ratio", 0.02, "lower", "Tool calls that raised"),
        metric("runs", "Runs handled", "system", float(len(steps)), "runs", None, "higher", "Completed agent runs"),
    ]


def _process(f: _Facts, agent: str) -> list[dict[str, Any]]:
    incs = f.incidents
    if agent == "observability":
        mttd = [(_ts(i["opened_at"]) - t) for i in incs if (t := f.injection_time(i)) is not None]
        lat = []
        for i in incs:
            h = f.inc_handoffs(i["incident_id"], "observability")
            if h:
                lat.append(_ts(h[0]["created_at"]) - _ts(i["opened_at"]))
        dismissed = [i["state"] == "DISMISSED" for i in incs]
        return [
            metric("mttd", "MTTD", "process", _avg(mttd), "s", 20, "lower", "Scenario onset -> incident opened", mttd),
            metric("triage_latency", "Opened -> handoff", "process", _avg(lat), "s", 15, "lower", "Time Observability needs to hand off (incl. confirmation wait)", lat),
            metric("escalation_rate", "Escalated to SRE", "process", _rate(len(incs) - sum(dismissed), len(incs)), "ratio", None, "higher",
                   "Share of incidents sent on to SRE", _running_rate([not d for d in dismissed])),
            metric("dismissal_rate", "Dismissed as false alarm", "process", _rate(sum(dismissed), len(incs)), "ratio", None, "higher",
                   "Breaches that cleared during the confirmation wait"),
        ]
    if agent == "sre":
        mtta, mttr, hit, resolved, esc = [], [], [], [], []
        for i in incs:
            if i["state"] == "DISMISSED":
                continue
            s = f.step_times(i["incident_id"], "sre", "started")
            if s:
                mtta.append(s[0] - _ts(i["opened_at"]))
                h = f.inc_handoffs(i["incident_id"], "sre")
                fixed = bool(h and h[0]["payload"].get("fix"))
                hit.append(fixed)
                resolved.append(bool(h and h[0]["payload"].get("resolved")))
                esc.append(bool(h and h[0]["to_agent"] == "rca"))
            if i["resolved_by"] == "sre" and i["resolved_at"]:
                mttr.append(_ts(i["resolved_at"]) - _ts(i["opened_at"]))
        return [
            metric("mtta", "MTTA", "process", _avg(mtta), "s", 15, "lower", "Incident opened -> SRE picks it up", mtta),
            metric("mttr_sre", "MTTR (SRE-resolved)", "process", _avg(mttr), "s", 60, "lower", "Opened -> resolved for incidents the SRE closed", mttr),
            metric("runbook_hit_rate", "Runbook hit rate", "process", _rate(sum(hit), len(hit)), "ratio", None, "higher",
                   "Incidents where a runbook fix was applied", _running_rate(hit)),
            metric("auto_resolution_rate", "Auto-resolution rate", "process", _rate(sum(resolved), len(resolved)), "ratio", 0.5, "higher",
                   "Incidents resolved without RCA or a human", _running_rate(resolved)),
            metric("escalation_rate_rca", "Escalated to RCA", "process", _rate(sum(esc), len(esc)), "ratio", None, "higher",
                   "Share of incidents sent on to RCA"),
        ]
    # rca
    ttr, mttr_h, rounds, approved, decided = [], [], [], [], 0
    reached = [i for i in incs if f.inc_handoffs(i["incident_id"], "rca")]
    for i in reached:
        s, e = f.step_times(i["incident_id"], "rca", "started"), f.step_times(i["incident_id"], "rca", "finished")
        if s and e:
            ttr.append(e[0] - s[0])
        rounds.append(float(i["data"].get("rounds", 1)))
        if i["resolved_by"] == "human" and i["resolved_at"]:
            mttr_h.append(_ts(i["resolved_at"]) - _ts(i["opened_at"]))
        for d in i["data"].get("decisions", []):
            if d["decision"] in ("approve", "reject"):
                decided += 1
                approved.append(d["decision"] == "approve")
    human_needed = [i for i in incs if i["state"] != "DISMISSED"]
    entries = sum(1 for e in f.events if e["type"] == "runbook.updated" and e["agent"] == "human" and not e["data"].get("deleted")
                  and not e["data"].get("reset") and e["incident_id"])
    return [
        metric("time_to_hypothesis", "Time to hypotheses", "process", _avg(ttr), "s", 20, "lower", "RCA step duration", ttr),
        metric("mttr_human", "MTTR (human-closed)", "process", _avg(mttr_h), "s", 180, "lower", "Opened -> closed for incidents closed after human action", mttr_h),
        metric("human_intervention_rate", "Human intervention rate", "process",
               _rate(len(reached), len(human_needed)), "ratio", None, "lower", "Share of non-dismissed incidents that needed a human"),
        metric("approval_rate", "Hypotheses approved", "process", _rate(sum(approved), decided), "ratio", None, "higher",
               "Human approvals out of approve/reject decisions", _running_rate(approved)),
        metric("avg_rounds", "Analysis rounds", "process", _avg(rounds), "rounds", 1.3, "lower", "Average RCA rounds per incident (2 = human asked for more)", rounds),
        metric("runbook_entries_learned", "Runbook entries learned", "process", float(entries), "entries", None, "higher",
               "Fixes the human added to the runbook from incident reviews"),
    ]


def _quality(f: _Facts, agent: str) -> list[dict[str, Any]]:
    hs = f.handoffs_from(agent)
    comp, comp_flags = _completeness(hs)
    started = sum(1 for e in f.events if e["type"] == "step.started" and e["agent"] == agent)
    errors = sum(1 for e in f.events if e["type"] == "agent.error" and e["agent"] == agent)
    validity = metric("handoff_validity", "Handoff validity", "quality", _rate(started - errors, started), "ratio", 0.98, "higher",
                      "Runs that produced a schema-valid handoff")
    completeness = metric("handoff_completeness", "Handoff completeness", "quality", comp, "ratio", 0.95, "higher",
                          "Handoffs with summary, evidence, actions and confidence", _running_rate(comp_flags))
    incs = f.incidents
    if agent == "observability":
        real = [e for e in f.injected if not f.scenarios.get(e["data"].get("scenario_id"), Scenario.model_construct(false_alarm=True)).false_alarm]
        detected = sum(1 for e in real if any(i["scenario_id"] == e["data"]["scenario_id"] and _ts(i["opened_at"]) >= e["t"] for i in incs))
        true_inc = [i for i in incs if (s := f.scenario(i)) and not s.false_alarm]
        fa = [i for i in incs if (s := f.scenario(i)) and s.false_alarm]
        loc = [h["payload"].get("suspected_service") == s.service for i in true_inc
               for h in f.inc_handoffs(i["incident_id"], "observability")[:1] if (s := f.scenario(i))]
        return [
            metric("detection_recall", "Detection recall", "quality", _rate(detected, len(real)), "ratio", 0.95, "higher",
                   "Injected real faults that produced an incident"),
            metric("detection_precision", "Alert precision", "quality", _rate(len(true_inc), len(incs)), "ratio", 0.8, "higher",
                   "Incidents opened for real faults (false alarms count against it)"),
            metric("false_alarm_dismissal", "False alarms dismissed", "quality",
                   _rate(sum(i["state"] == "DISMISSED" for i in fa), len(fa)), "ratio", 0.9, "higher",
                   "False-alarm incidents closed without escalating to SRE"),
            metric("localization_accuracy", "Service localisation", "quality", _rate(sum(loc), len(loc)), "ratio", 0.8, "higher",
                   "Suspected service equals the faulty service", _running_rate(loc)),
            completeness, validity]
    if agent == "sre":
        applied, success, correct = [], [], []
        for i in incs:
            for h in f.inc_handoffs(i["incident_id"], "sre")[:1]:
                fix, s = h["payload"].get("fix"), f.scenario(i)
                if fix:
                    applied.append(h)
                    success.append(bool(h["payload"].get("resolved")))
                    if s and s.correct_fix:
                        correct.append(fix["action"] == s.correct_fix)
        return [
            metric("fix_success_rate", "Fix success rate", "quality", _rate(sum(success), len(applied)), "ratio", 0.9, "higher",
                   "Applied runbook fixes that recovered the system", _running_rate(success)),
            metric("fix_correctness", "Fix correctness", "quality", _rate(sum(correct), len(correct)), "ratio", 0.9, "higher",
                   "Applied fix equals the scenario's correct fix"),
            completeness, validity]
    top1, top3, fixok, conf, resolv, agree, n_agree = [], [], [], [], [], 0, 0
    for i in incs:
        s = f.scenario(i)
        for h in f.inc_handoffs(i["incident_id"], "rca"):
            hyps = h["payload"].get("hypotheses", [])
            kept, dropped = len(h["evidence"]), h["payload"].get("dropped_evidence", 0)
            if kept + dropped:
                resolv.append(kept / (kept + dropped))
            if s and hyps and h["payload"].get("analysis_round", 1) == 1:
                top1.append(score_hypothesis(s, hyps[0]["root_cause"]))
                top3.append(any(score_hypothesis(s, x["root_cause"]) for x in hyps))
                fixok.append(bool(s.correct_fix) and hyps[0].get("fix_action") == s.correct_fix)
                conf.append(hyps[0]["confidence"])
        for d in i["data"].get("decisions", []):
            if d["decision"] == "approve":
                n_agree += 1
                agree += d["hypothesis_rank"] == 1 and not d.get("fix_action")
    acc = _rate(sum(top1), len(top1))
    gap = abs(_avg(conf) - acc) if conf and acc is not None else None
    return [
        metric("top1_accuracy", "Top-1 hypothesis accuracy", "quality", acc, "ratio", 0.8, "higher",
               "Highest-ranked hypothesis matches the true root cause", _running_rate(top1)),
        metric("top3_accuracy", "Top-3 hypothesis accuracy", "quality", _rate(sum(top3), len(top3)), "ratio", 0.95, "higher",
               "Any of the hypotheses matches the true root cause"),
        metric("fix_in_top1", "Correct fix in top-1", "quality", _rate(sum(fixok), len(fixok)), "ratio", 0.8, "higher",
               "Top hypothesis recommends the scenario's correct fix"),
        metric("evidence_resolvability", "Evidence resolvable", "quality", _avg(resolv), "ratio", 0.95, "higher",
               "Evidence refs that resolve to stored signals (the rest are dropped)", resolv),
        metric("calibration_gap", "Confidence calibration gap", "quality", gap, "ratio", 0.15, "lower",
               "|average top-1 confidence - top-1 accuracy|"),
        metric("human_agreement", "Human agreement", "quality", _rate(agree, n_agree), "ratio", 0.7, "higher",
               "Approvals that took the top hypothesis without editing the fix"),
        completeness, validity]


def summary(f: _Facts) -> dict[str, Any]:
    incs = f.incidents
    done = [i for i in incs if i["resolved_at"]]
    mttr = [_ts(i["resolved_at"]) - _ts(i["opened_at"]) for i in done if i["state"] in ("RESOLVED", "CLOSED")]
    nd = [i for i in incs if i["state"] != "DISMISSED"]
    return {"incidents": len(incs), "resolved_by_sre": sum(i["resolved_by"] == "sre" for i in incs),
            "closed_by_human": sum(i["resolved_by"] == "human" for i in incs),
            "dismissed": sum(i["state"] == "DISMISSED" for i in incs), "failed": sum(i["state"] == "FAILED" for i in incs),
            "open": sum(not i["resolved_at"] for i in incs),
            "auto_resolution_rate": round(_rate(sum(i["resolved_by"] == "sre" for i in nd), len(nd)), 3) if nd else None,
            "mttr_s": round(_avg(mttr), 1) if mttr else None}


def compute(db: Database, scenarios: dict[str, Scenario]) -> dict[str, Any]:
    f = _Facts(db, scenarios)
    agents = {a: {"system": _system(f, a), "process": _process(f, a), "quality": _quality(f, a)} for a in AGENTS}
    return {"summary": summary(f), "agents": agents, "generated_at": datetime.now().astimezone().isoformat()}


def compact_summary(db: Database, scenarios: dict[str, Scenario]) -> dict[str, Any]:
    """Small digest for the chatbot context pack."""
    k = compute(db, scenarios)
    out: dict[str, Any] = {"summary": k["summary"]}
    for a, cats in k["agents"].items():
        out[a] = {m["key"]: m["value"] for c in cats.values() for m in c if m["value"] is not None and m["key"] in (
            "mtta", "mttd", "mttr_sre", "auto_resolution_rate", "top1_accuracy", "detection_recall", "fix_success_rate",
            "llm_latency_p95", "human_intervention_rate")}
    return out
