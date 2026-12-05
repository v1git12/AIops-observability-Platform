"""Evidence references must resolve to real stored signals; unresolvable refs are dropped from handoffs."""
from __future__ import annotations

from .db import Database
from .otel.query import ERROR_RATIO, REQ_COUNT
from .runbook import Runbook
from .schemas import EvidenceRef


def resolves(ref: EvidenceRef, db: Database, runbook: Runbook | None = None) -> bool:
    k, r = ref.kind, ref.ref
    try:
        if k == "metric":
            service, _, name = r.partition("/")
            name = REQ_COUNT if name == ERROR_RATIO else name
            return bool(db.query("SELECT 1 FROM otel_metrics WHERE service=? AND name=? LIMIT 1", (service, name)))
        if k == "trace":
            return bool(db.query("SELECT 1 FROM otel_spans WHERE trace_id=? LIMIT 1", (r,)))
        if k == "log":
            return bool(db.query("SELECT 1 FROM otel_logs WHERE id=? LIMIT 1", (int(r),)))
        if k == "deploy":
            return bool(db.query("SELECT 1 FROM otel_logs WHERE json_extract(attributes,'$.\"deployment.id\"')=? LIMIT 1", (r,)))
        if k == "runbook":
            return bool(runbook and runbook.get(r))
    except (ValueError, TypeError):
        return False
    return False


def filter_resolvable(refs: list[EvidenceRef], db: Database, runbook: Runbook | None = None
                      ) -> tuple[list[EvidenceRef], list[EvidenceRef]]:
    ok, dropped = [], []
    for ref in refs:
        (ok if resolves(ref, db, runbook) else dropped).append(ref)
    return ok, dropped
