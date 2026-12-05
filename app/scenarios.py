"""Synthetic scenario library. Each scenario carries its ground truth (root cause, correct fix, runbook coverage),
which only the simulator, the mock LLM and KPI scoring may read; it must never reach a real LLM prompt."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

MetricKey = Literal["latency", "error_rate", "cpu", "memory", "disk", "pool_used", "pool_pending", "queue", "cache_hit"]


class Effect(BaseModel):
    service: str
    metric: MetricKey
    to: float


class FaultError(BaseModel):
    type: str
    message: str
    code: int = 500


class Fault(BaseModel):
    """Extra latency and/or errors injected on spans named `span` of `service` (scaled by scenario level)."""
    service: str
    span: str
    extra_ms: float = 0
    prob: float = 1.0
    error: FaultError | None = None


class ScenarioLog(BaseModel):
    service: str
    severity: Literal["INFO", "WARN", "ERROR"]
    body: str
    exception: str | None = None
    span: str | None = None  # correlate with an emitted span of this name when available
    per_tick: int = 1
    min_level: float = 0.3


class Deploy(BaseModel):
    service: str
    to_version: str
    deployment_id: str
    feature_flag: str | None = None


class Scenario(BaseModel):
    id: str
    title: str
    service: str
    severity: Literal["low", "medium", "high", "critical"]
    description: str
    shape: Literal["ramp", "spike"] = "ramp"
    ramp_ticks: int = 6
    duration_ticks: int = 0  # spike only
    false_alarm: bool = False
    ground_truth_root_cause_id: str
    root_cause_text: str
    root_cause_keywords: list[str]
    runbook_key: str | None = None
    correct_fix: str | None = None
    deploy: Deploy | None = None
    effects: list[Effect] = Field(default_factory=list)
    faults: list[Fault] = Field(default_factory=list)
    logs: list[ScenarioLog] = Field(default_factory=list)


def load_scenarios(path: Path) -> dict[str, Scenario]:
    items = [Scenario.model_validate(x) for x in json.loads(Path(path).read_text())]
    return {s.id: s for s in items}


def score_hypothesis(scenario: Scenario, text: str) -> bool:
    """True if free-text root cause matches the scenario's ground truth (keyword hit)."""
    t = text.lower()
    return any(k.lower() in t for k in scenario.root_cause_keywords)
