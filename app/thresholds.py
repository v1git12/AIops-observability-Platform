"""Deterministic threshold evaluation (used by the Observability agent and SRE verify_recovery). No LLM here."""
from __future__ import annotations

import json
import operator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .otel.query import TelemetryQuery

_OPS = {">": operator.gt, "<": operator.lt}


@dataclass
class Breach:
    service: str
    rule_id: str
    metric: str
    stat: str | None
    op: str
    threshold: float
    value: float  # latest value
    severity: str
    consecutive: int
    since_ns: int
    unit: str = ""

    @property
    def text(self) -> str:
        stat = f" {self.stat}" if self.stat else ""
        return (f"{self.service}: {self.metric}{stat} = {self.value:.3g}{self.unit and ' ' + self.unit} "
                f"({self.op} {self.threshold:g}) for {self.consecutive} consecutive samples")

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "text": self.text}


def load_rules(path: Path) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text())["rules"]


def evaluate(q: TelemetryQuery, rules: list[dict[str, Any]], now_ns: int | None = None,
             services: list[str] | None = None, min_consecutive: int | None = None) -> list[Breach]:
    """Breaches = rules whose last N samples all violate. `min_consecutive` overrides the rule's value."""
    out: list[Breach] = []
    for rule in rules:
        need = min_consecutive or rule.get("min_consecutive", 3)
        cmp = _OPS[rule["op"]]
        for svc in q.services_with_metric(rule["metric"], now_ns):
            if services and svc not in services:
                continue
            pts = q.tail(svc, rule["metric"], 40, rule.get("stat"), now_ns)
            run = 0
            for _, v in reversed(pts):
                if cmp(v, rule["value"]):
                    run += 1
                else:
                    break
            if run >= need:
                since = pts[-run][0]
                out.append(Breach(svc, rule["id"], rule["metric"], rule.get("stat"), rule["op"], rule["value"],
                                  pts[-1][1], rule["severity"], run, since, rule.get("unit", "")))
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    return sorted(out, key=lambda b: (order.get(b.severity, 9), b.service, b.rule_id))
