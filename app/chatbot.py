"""Chatbot grounded in app state only: open incidents, latest handoffs, runbook, sim status and KPI summary."""
from __future__ import annotations

import re
from typing import Any, Callable

from pydantic import BaseModel, Field

from .agents.prompts import compact, costar
from .llm import LLMClient, register_mock
from .orchestrator import Orchestrator
from .runbook import Runbook
from .schemas import IncidentState
from .simulator import Simulator

HISTORY_LIMIT = 6  # prior turns included in the prompt


class ChatReply(BaseModel):
    answer: str
    cited_incidents: list[str] = Field(default_factory=list)


class Chatbot:
    def __init__(self, llm: LLMClient, orch: Orchestrator, runbook: Runbook, sim: Simulator,
                 kpi_summary: Callable[[], dict[str, Any]] | None = None) -> None:
        self.llm, self.orch, self.runbook, self.sim, self.kpi_summary = llm, orch, runbook, sim, kpi_summary

    # ---- context pack (the ONLY facts the model may use) --------------------------------------
    def context_pack(self) -> dict[str, Any]:
        incidents = self.orch.list_incidents()
        open_ = [i for i in incidents if i["state"] in {s.value for s in (
            IncidentState.DETECTED, IncidentState.TRIAGING, IncidentState.FIXING, IncidentState.ESCALATED_RCA,
            IncidentState.AWAITING_HUMAN)}]
        detail = {}
        for inc in (open_ + incidents)[:3]:
            d = self.orch.get_incident(inc["incident_id"])
            if d and inc["incident_id"] not in detail:
                detail[inc["incident_id"]] = [self._brief(h) for h in d["handoffs"][-3:]]
        return {
            "simulator": self.sim.status()["active"],
            "open_incidents": open_,
            "recent_incidents": incidents[:8],
            "latest_handoffs_by_incident": detail,
            "runbook": [{"key": e.key, "title": e.title, "symptoms": e.symptoms, "fix_action": e.fix_action,
                         "added_by": e.added_by} for e in self.runbook.all()],
            "kpis": self.kpi_summary() if self.kpi_summary else None,
        }

    @staticmethod
    def _brief(h: dict[str, Any]) -> dict[str, Any]:
        out = {"from": h["from_agent"], "to": h["to_agent"], "summary": h["summary"], "confidence": h["confidence"],
               "reason_for_escalation": h.get("reason_for_escalation"), "actions_taken": h.get("actions_taken", [])}
        if h["from_agent"] == "rca":
            out["hypotheses"] = [{"rank": x["rank"], "root_cause": x["root_cause"], "confidence": x["confidence"],
                                  "fix_action": x.get("fix_action")} for x in h["payload"].get("hypotheses", [])]
        return out

    def system_prompt(self) -> str:
        return costar(
            context="You are the assistant inside an AIOps incident-response app. Three agents (Observability, SRE, RCA) "
                    "and a human handle incidents on a synthetic production system. You are given a JSON STATE SNAPSHOT.",
            objective="Answer the user's question about incidents, agent handoffs, the runbook, KPIs, or how the system "
                      "works, using ONLY the state snapshot. If the snapshot lacks the answer, say so plainly and suggest "
                      "where to look (Live Agents, KPIs or Runbook tab). Never invent incident ids, metrics or causes.",
            style="Concise, scannable; short paragraphs or bullets; cite incident ids (inc_xxxxxxxx) when relevant.",
            tone="Calm, precise, incident-commander.",
            audience="An on-call engineer or manager watching the demo.",
            response="JSON with: answer (markdown allowed) and cited_incidents (list of incident ids you referred to).")

    def user_prompt(self, message: str, history: list[dict[str, str]], pack: dict[str, Any]) -> str:
        turns = "\n".join(f"{t['role']}: {t['content']}" for t in history[-HISTORY_LIMIT:])
        return f"STATE SNAPSHOT:\n{compact(pack, 9000)}\n\nCONVERSATION SO FAR:\n{turns or '(none)'}\n\nUSER QUESTION: {message}"

    async def reply(self, message: str, history: list[dict[str, str]] | None = None) -> ChatReply:
        pack = self.context_pack()
        out, _ = await self.llm.complete_json("chatbot", self.system_prompt(), self.user_prompt(message, history or [], pack),
                                              ChatReply, mock_context={"message": message, "pack": pack})
        known = {i["incident_id"] for i in pack["recent_incidents"]}
        return out.model_copy(update={"cited_incidents": [i for i in out.cited_incidents if i in known]})


# ---- deterministic mock: intent matching over the snapshot ------------------------------------
@register_mock("chatbot")
def _mock(ctx: dict[str, Any]) -> dict[str, Any]:
    msg, pack = ctx["message"].lower(), ctx["pack"]
    open_, recent = pack["open_incidents"], pack["recent_incidents"]
    cited: list[str] = []

    def inc_line(i: dict[str, Any]) -> str:
        cited.append(i["incident_id"])
        return f"**{i['incident_id']}** — {i['title']} ({i['severity']}), state `{i['state']}`"

    wanted = re.findall(r"inc_[0-9a-f]{8}", ctx["message"])
    if wanted:
        i = next((x for x in recent if x["incident_id"] == wanted[0]), None)
        if not i:
            return {"answer": f"I don't see an incident `{wanted[0]}` in the current state.", "cited_incidents": []}
        hs = pack["latest_handoffs_by_incident"].get(i["incident_id"], [])
        last = hs[-1] if hs else None
        ans = inc_line(i) + (f"\n\nLatest handoff {last['from']} → {last['to']}: {last['summary']}" if last else "")
        if last and last.get("hypotheses"):
            ans += "\n\nTop hypothesis: " + last["hypotheses"][0]["root_cause"]
        return {"answer": ans, "cited_incidents": cited}
    if "runbook" in msg or "known fix" in msg:
        rows = "\n".join(f"- `{e['key']}`: {e['title']} → `{e['fix_action']}` ({e['added_by']})" for e in pack["runbook"])
        return {"answer": f"The runbook has {len(pack['runbook'])} entries:\n{rows}", "cited_incidents": []}
    if "kpi" in msg or "metric" in msg or "performance" in msg:
        k = pack.get("kpis")
        if not k:
            return {"answer": "No KPI data yet. Run a few scenarios, then open the KPIs tab.", "cited_incidents": []}
        return {"answer": f"KPI snapshot: {compact(k, 600)}. See the KPIs tab for details.", "cited_incidents": []}
    if any(w in msg for w in ("hypothes", "root cause", "why", "cause")):
        for i in recent:
            hs = pack["latest_handoffs_by_incident"].get(i["incident_id"], [])
            rca = next((h for h in reversed(hs) if h.get("hypotheses")), None)
            if rca:
                cited.append(i["incident_id"])
                top = rca["hypotheses"][0]
                return {"answer": f"For **{i['incident_id']}**, the RCA agent's top hypothesis ({top['confidence']:.0%}): "
                                  f"{top['root_cause']}. Suggested fix: `{top['fix_action']}`.", "cited_incidents": cited}
        return {"answer": "No RCA analysis exists yet. Inject a scenario the runbook doesn't cover to trigger one.", "cited_incidents": []}
    if any(w in msg for w in ("status", "happening", "open", "current", "now", "incident")):
        if open_:
            return {"answer": "Open incidents:\n" + "\n".join(f"- {inc_line(i)}" for i in open_), "cited_incidents": cited}
        if recent:
            return {"answer": "No open incidents. Most recent:\n" + "\n".join(f"- {inc_line(i)}" for i in recent[:3]),
                    "cited_incidents": cited}
        sim = pack["simulator"]
        return {"answer": "No incidents yet. " + (f"A scenario ({sim['scenario_id']}) is active and being monitored." if sim
                                                   else "The system is healthy; inject a scenario to see the agents work."),
                "cited_incidents": []}
    return {"answer": "I can explain incidents, agent handoffs, root-cause hypotheses, the runbook and KPIs. "
                      "Try: \"what's the current status?\", \"why did the last incident happen?\" or \"show the runbook\".",
            "cited_incidents": []}
