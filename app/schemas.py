"""Pydantic models shared by agents, orchestrator, API and KPIs. The Handoff is the contract between agents."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

AgentName = Literal["observability", "sre", "rca", "human"]
EvidenceKind = Literal["metric", "trace", "log", "deploy", "runbook"]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


class IncidentState(str, Enum):
    DETECTED = "DETECTED"
    TRIAGING = "TRIAGING"
    FIXING = "FIXING"
    RESOLVED = "RESOLVED"
    ESCALATED_RCA = "ESCALATED_RCA"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    CLOSED = "CLOSED"
    DISMISSED = "DISMISSED"  # false alarm: self-healed before any fix was needed
    FAILED = "FAILED"  # an agent errored (visible error state)


class EvidenceRef(BaseModel):
    """Pointer back to a raw OTel signal so a human can verify any claim."""

    kind: EvidenceKind
    ref: str  # trace_id, "service/metric", log record id, deployment.id or runbook key
    detail: str = ""


class Hypothesis(BaseModel):
    rank: int = Field(ge=1)
    root_cause: str
    confidence: float = Field(ge=0, le=1)
    evidence: list[EvidenceRef] = Field(default_factory=list)
    recommended_fix: str
    fix_action: str | None = None  # action id from ACTION_CATALOG, used to pre-fill the runbook and to apply the fix
    fix_steps: list[str] = Field(default_factory=list)
    symptoms: list[str] = Field(default_factory=list)  # signals identifying this cause (seed for a runbook entry)


class Handoff(BaseModel):
    handoff_id: str = Field(default_factory=lambda: new_id("hnd"))
    incident_id: str
    from_agent: AgentName
    to_agent: AgentName
    created_at: str = Field(default_factory=now_iso)
    summary: str
    evidence: list[EvidenceRef] = Field(default_factory=list)
    actions_taken: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    reason_for_escalation: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class Incident(BaseModel):
    incident_id: str = Field(default_factory=lambda: new_id("inc"))
    state: IncidentState = IncidentState.DETECTED
    severity: Literal["low", "medium", "high", "critical"] = "medium"
    service: str = ""
    title: str = ""
    # Internal ground truth (injected scenario). Used only by KPIs/mock LLM, never in real LLM prompts.
    scenario_id: str | None = None
    opened_at: str = Field(default_factory=now_iso)
    resolved_at: str | None = None
    resolved_by: AgentName | None = None


class RunbookEntry(BaseModel):
    key: str
    title: str
    symptoms: list[str]  # keywords/phrases matched against metrics, log bodies and span errors
    fix_action: str  # action id understood by the simulator's apply_fix
    steps: list[str] = Field(default_factory=list)
    added_by: Literal["seed", "human"] = "seed"


class AgentEvent(BaseModel):
    id: int | None = None
    ts: str = Field(default_factory=now_iso)
    type: str  # e.g. step.started, tool.called, handoff.created, incident.state, system.hello
    agent: str | None = None
    incident_id: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
