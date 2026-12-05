"""Editable runbook of known fixes. Runtime copy lives in data/runbook.live.json (seeded from data/runbook.json)."""
from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from .schemas import RunbookEntry

MIN_HITS = 2  # a runbook entry matches only if at least this many symptoms appear in the signals
MIN_SCORE = 0.4


class Runbook:
    def __init__(self, path: str | Path, seed_path: str | Path) -> None:
        self.path, self.seed_path = Path(path), Path(seed_path)
        self._lock = threading.Lock()
        if not self.path.exists():
            self.reset()

    def _read(self) -> list[RunbookEntry]:
        return [RunbookEntry.model_validate(x) for x in json.loads(self.path.read_text())]

    def _write(self, entries: list[RunbookEntry]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([e.model_dump() for e in entries], indent=2))
        os.replace(tmp, self.path)  # atomic

    def all(self) -> list[RunbookEntry]:
        with self._lock:
            return self._read()

    def get(self, key: str) -> RunbookEntry | None:
        return next((e for e in self.all() if e.key == key), None)

    def upsert(self, entry: RunbookEntry) -> RunbookEntry:
        with self._lock:
            entries = [e for e in self._read() if e.key != entry.key]
            self._write([*entries, entry])
        return entry

    def delete(self, key: str) -> bool:
        with self._lock:
            entries = self._read()
            kept = [e for e in entries if e.key != key]
            self._write(kept)
            return len(kept) != len(entries)

    def reset(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.seed_path, self.path)

    def search(self, signals: list[str]) -> list[dict[str, Any]]:
        """Deterministic symptom matching: case-insensitive phrase containment against the signal texts."""
        blob = "\n".join(signals).lower()
        out = []
        for e in self.all():
            hits = [s for s in e.symptoms if s.lower() in blob]
            score = len(hits) / len(e.symptoms) if e.symptoms else 0.0
            out.append({"key": e.key, "title": e.title, "fix_action": e.fix_action, "steps": e.steps,
                        "hits": hits, "score": round(score, 2),
                        "matched": len(hits) >= MIN_HITS and score >= MIN_SCORE})
        return sorted(out, key=lambda m: (-m["matched"], -m["score"], m["key"]))
