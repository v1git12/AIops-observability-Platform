"""CO-STAR structured system prompts and prompt helpers. Nothing here may contain scenario ground truth."""
from __future__ import annotations

import json
from typing import Any

from ..remediation import ACTION_CATALOG


def costar(*, context: str, objective: str, style: str, tone: str, audience: str, response: str) -> str:
    return (f"# CONTEXT\n{context}\n\n# OBJECTIVE\n{objective}\n\n# STYLE\n{style}\n\n# TONE\n{tone}\n\n"
            f"# AUDIENCE\n{audience}\n\n# RESPONSE\n{response}")


def compact(obj: Any, limit: int = 3500) -> str:
    text = json.dumps(obj, default=str, separators=(",", ":"))
    return text if len(text) <= limit else text[:limit] + "…[truncated]"


def action_catalog_text() -> str:
    return "\n".join(f"- {k}: {v}" for k, v in ACTION_CATALOG.items())


SHARED_CONTEXT = ("You are one agent in an AIOps incident-response pipeline (Observability -> SRE -> RCA -> Human). "
                  "Telemetry follows OpenTelemetry semantic conventions (metrics, traces, logs). Each agent receives the "
                  "previous agent's handoff and the results of deterministic tool calls, and produces a structured result "
                  "that becomes the next handoff.")
