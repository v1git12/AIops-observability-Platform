"""LLM access: OpenRouter client with JSON validation, plus a deterministic mock mode.

Ground-truth rule: agents pass the real prompt as `user` and any scenario-aware data only via
`mock_context`. `mock_context` is consumed solely by registered mock handlers and is never sent to OpenRouter.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import httpx
from pydantic import BaseModel

from .config import Settings
from .db import Database
from .schemas import now_iso

T = TypeVar("T", bound=BaseModel)
MockHandler = Callable[[dict[str, Any]], "dict[str, Any] | BaseModel"]
_MOCK_HANDLERS: dict[str, MockHandler] = {}

MAX_HTTP_ATTEMPTS = 3
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class LLMError(RuntimeError):
    """Raised when the LLM cannot produce a valid result (after retries)."""


def register_mock(agent: str) -> Callable[[MockHandler], MockHandler]:
    """Register the deterministic mock handler for an agent (or 'chatbot')."""
    def deco(fn: MockHandler) -> MockHandler:
        _MOCK_HANDLERS[agent] = fn
        return fn
    return deco


@dataclass
class Usage:
    model: str
    mock: bool
    input_tokens: int
    output_tokens: int
    latency_ms: float
    retries: int


def extract_json(text: str) -> Any:
    """Parse a JSON object from model output, tolerating ```json fences and surrounding prose."""
    text = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start:end + 1])
        raise


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class LLMClient:
    def __init__(self, settings: Settings, db: Database, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self._db = db
        self._transport = transport
        self._http: httpx.AsyncClient | None = None

    @property
    def model(self) -> str:
        return "mock-llm" if self.settings.mock_mode else self.settings.model

    async def aclose(self) -> None:
        if self._http:
            await self._http.aclose()

    # ---- public API ---------------------------------------------------------------------------
    async def complete_json(self, agent: str, system: str, user: str, schema: type[T], *,
                            incident_id: str | None = None,
                            mock_context: dict[str, Any] | None = None) -> tuple[T, Usage]:
        start = time.perf_counter()
        stats = {"retries": 0, "validation_failed": 0}
        try:
            if self.settings.mock_mode:
                obj, in_tok, out_tok = await self._mock(agent, schema, system, user, mock_context or {}, stats)
            else:
                obj, in_tok, out_tok = await self._live(system, user, schema, stats)
        except LLMError as e:
            self._record(agent, incident_id, (time.perf_counter() - start) * 1000, 0, 0, stats, str(e)[:300])
            raise
        latency = (time.perf_counter() - start) * 1000
        self._record(agent, incident_id, latency, in_tok, out_tok, stats, None)
        return obj, Usage(self.model, self.settings.mock_mode, in_tok, out_tok, latency, stats["retries"])

    # ---- mock mode ----------------------------------------------------------------------------
    async def _mock(self, agent: str, schema: type[T], system: str, user: str,
                    ctx: dict[str, Any], stats: dict[str, int]) -> tuple[T, int, int]:
        handler = _MOCK_HANDLERS.get(agent)
        if handler is None:
            raise LLMError(f"no mock handler registered for agent '{agent}'")
        await asyncio.sleep(self.settings.mock_delay_seconds)
        raw = handler(ctx)
        try:
            obj = schema.model_validate(raw.model_dump() if isinstance(raw, BaseModel) else raw)
        except ValueError as e:
            stats["validation_failed"] += 1
            raise LLMError(f"mock handler for '{agent}' produced invalid output: {e}") from e
        return obj, _estimate_tokens(system + user), _estimate_tokens(obj.model_dump_json())

    # ---- live mode (OpenRouter) ---------------------------------------------------------------
    async def _live(self, system: str, user: str, schema: type[T], stats: dict[str, int]) -> tuple[T, int, int]:
        instruction = ("\n\nRespond with a single JSON object that matches this JSON Schema. "
                       "No prose, no markdown.\n" + json.dumps(schema.model_json_schema()))
        messages: list[dict[str, str]] = [{"role": "system", "content": system + instruction},
                                          {"role": "user", "content": user}]
        in_tok = out_tok = 0
        for attempt in range(2):  # initial try + one schema-repair retry
            content, i, o = await self._chat(messages, stats)
            in_tok, out_tok = in_tok + i, out_tok + o
            try:
                return schema.model_validate(extract_json(content)), in_tok, out_tok
            except ValueError as e:  # JSONDecodeError and pydantic ValidationError both subclass ValueError
                stats["validation_failed"] += 1
                if attempt == 1:
                    raise LLMError(f"invalid output after repair retry: {str(e)[:200]}") from e
                stats["retries"] += 1
                messages += [{"role": "assistant", "content": content},
                             {"role": "user", "content": f"Your previous reply was invalid: {str(e)[:300]}. "
                                                         "Reply again with only the corrected JSON object."}]
        raise LLMError("unreachable")  # pragma: no cover

    async def _chat(self, messages: list[dict[str, str]], stats: dict[str, int]) -> tuple[str, int, int]:
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=self.settings.openrouter_base_url,
                                           timeout=self.settings.llm_timeout_seconds, transport=self._transport)
        headers = {"Authorization": f"Bearer {self.settings.openrouter_api_key}",
                   "HTTP-Referer": "http://localhost:8000", "X-Title": "AIOps Agents"}
        body = {"model": self.settings.model, "messages": messages, "temperature": 0.2,
                "response_format": {"type": "json_object"}}
        last_error = "unknown error"
        for n in range(MAX_HTTP_ATTEMPTS):
            retry_after = 0.0
            try:
                r = await self._http.post("/chat/completions", json=body, headers=headers)
            except httpx.TransportError as e:
                last_error = f"transport error: {type(e).__name__}"
            else:
                data = _safe_json(r)
                err = data.get("error") if isinstance(data, dict) else None
                code = r.status_code if r.status_code >= 400 else (err or {}).get("code") if isinstance(err, dict) else None
                if code is None and isinstance(data, dict) and data.get("choices"):
                    usage = data.get("usage") or {}
                    return (data["choices"][0]["message"]["content"] or "",
                            int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)))
                if code not in RETRYABLE_STATUS:
                    detail = (err or {}).get("message") if isinstance(err, dict) else r.text[:200]
                    raise LLMError(f"OpenRouter error {code}: {detail}")
                last_error = f"OpenRouter HTTP {code}"
                retry_after = _retry_after(r)
            if n < MAX_HTTP_ATTEMPTS - 1:
                stats["retries"] += 1
                await asyncio.sleep(max(retry_after, self.settings.llm_retry_backoff * 2 ** n))
        raise LLMError(f"{last_error} (gave up after {MAX_HTTP_ATTEMPTS} attempts)")

    # ---- KPI source ---------------------------------------------------------------------------
    def _record(self, agent: str, incident_id: str | None, latency_ms: float, in_tok: int, out_tok: int,
                stats: dict[str, int], error: str | None) -> None:
        self._db.execute(
            "INSERT INTO llm_calls (ts, incident_id, agent, model, mock, latency_ms, input_tokens, output_tokens,"
            " retries, validation_failed, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), incident_id, agent, self.model, int(self.settings.mock_mode), round(latency_ms, 1),
             in_tok, out_tok, stats["retries"], stats["validation_failed"], error))


def _safe_json(r: httpx.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return None


def _retry_after(r: httpx.Response) -> float:
    try:
        return min(float(r.headers.get("retry-after", 0)), 10.0)
    except ValueError:
        return 0.0
