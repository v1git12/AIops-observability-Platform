import json

import httpx
import pytest
from pydantic import BaseModel

from app.config import Settings
from app.llm import LLMClient, LLMError, extract_json, register_mock

KEY = "sk-test-SECRET-KEY"


class Out(BaseModel):
    answer: str
    score: float


def live_settings(**kw):
    return Settings(openrouter_api_key=KEY, db_path=":memory:", llm_retry_backoff=0, mock_delay_seconds=0, **kw)


def ok(content: str, pt=11, ct=7):
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                     "usage": {"prompt_tokens": pt, "completion_tokens": ct}})


def client(db, handler, settings=None):
    return LLMClient(settings or live_settings(), db, transport=httpx.MockTransport(handler))


def rows(db):
    return db.query("SELECT * FROM llm_calls ORDER BY id")


def test_extract_json_handles_fences_and_prose():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Sure! {"a": 1} hope that helps') == {"a": 1}
    with pytest.raises(ValueError):
        extract_json("no json here")


@pytest.mark.anyio
async def test_live_success_records_usage_and_sends_key_only_in_header(db):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return ok('```json\n{"answer": "yes", "score": 0.9}\n```')

    llm = client(db, handler)
    obj, usage = await llm.complete_json("sre", "sys", "user", Out, incident_id="inc_1")
    assert obj == Out(answer="yes", score=0.9)
    assert (usage.input_tokens, usage.output_tokens, usage.retries, usage.mock) == (11, 7, 0, False)
    req = seen[0]
    assert req.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(req.content)
    assert body["model"] == "anthropic/claude-sonnet-5.5" and body["response_format"] == {"type": "json_object"}
    assert KEY not in req.content.decode()
    row = rows(db)[0]
    assert (row["agent"], row["incident_id"], row["input_tokens"], row["mock"], row["error"]) == ("sre", "inc_1", 11, 0, None)
    assert KEY not in json.dumps(rows(db))


@pytest.mark.anyio
async def test_repair_retry_succeeds_on_second_reply(db):
    replies = iter(['{"answer": "x"}', '{"answer": "x", "score": 0.5}'])
    bodies = []

    def handler(req):
        bodies.append(json.loads(req.content))
        return ok(next(replies))

    obj, usage = await client(db, handler).complete_json("rca", "s", "u", Out)
    assert obj.score == 0.5 and usage.retries == 1
    assert len(bodies) == 2
    assert bodies[1]["messages"][-1]["role"] == "user" and "invalid" in bodies[1]["messages"][-1]["content"]
    assert bodies[1]["messages"][-2]["role"] == "assistant"
    row = rows(db)[0]
    assert (row["validation_failed"], row["retries"], row["error"]) == (1, 1, None)
    assert row["input_tokens"] == 22  # tokens summed across both calls


@pytest.mark.anyio
async def test_invalid_after_repair_raises_and_records_error(db):
    calls = []

    def handler(req):
        calls.append(1)
        return ok("not json")

    with pytest.raises(LLMError, match="repair retry"):
        await client(db, handler).complete_json("rca", "s", "u", Out)
    assert len(calls) == 2
    row = rows(db)[0]
    assert row["validation_failed"] == 2 and "repair retry" in row["error"]


@pytest.mark.anyio
async def test_429_then_success_backs_off_and_retries(db):
    statuses = iter([429, 503, 200])

    def handler(req):
        s = next(statuses)
        return ok('{"answer": "a", "score": 1}') if s == 200 else httpx.Response(s, json={"error": {"message": "slow down"}})

    obj, usage = await client(db, handler).complete_json("sre", "s", "u", Out)
    assert obj.answer == "a" and usage.retries == 2


@pytest.mark.anyio
async def test_persistent_429_gives_up_after_three_attempts(db):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    with pytest.raises(LLMError, match="429"):
        await client(db, handler).complete_json("sre", "s", "u", Out)
    assert len(calls) == 3
    assert "429" in rows(db)[0]["error"]


@pytest.mark.anyio
async def test_auth_error_is_not_retried_and_does_not_leak_key(db):
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, json={"error": {"message": "invalid api key", "code": 401}})

    with pytest.raises(LLMError) as ei:
        await client(db, handler).complete_json("sre", "s", "u", Out)
    assert len(calls) == 1 and KEY not in str(ei.value) and "401" in str(ei.value)


@pytest.mark.anyio
async def test_transport_error_is_retried(db):
    attempts = []

    def handler(req):
        attempts.append(1)
        if len(attempts) == 1:
            raise httpx.ConnectError("boom")
        return ok('{"answer": "a", "score": 1}')

    obj, usage = await client(db, handler).complete_json("sre", "s", "u", Out)
    assert usage.retries == 1 and obj.answer == "a"


@pytest.mark.anyio
async def test_error_inside_200_body_is_handled(db):
    replies = iter([httpx.Response(200, json={"error": {"code": 502, "message": "upstream"}}),
                    ok('{"answer": "a", "score": 1}')])
    obj, usage = await client(db, lambda req: next(replies)).complete_json("sre", "s", "u", Out)
    assert usage.retries == 1


# ---- mock mode ------------------------------------------------------------------------------
@register_mock("unit-agent")
def _mock_unit(ctx):
    return {"answer": f"saw {ctx['scenario_id']}", "score": 0.75}


def mock_client(db):
    return LLMClient(Settings(openrouter_api_key="", db_path=":memory:", mock_delay_seconds=0), db)


@pytest.mark.anyio
async def test_mock_is_deterministic_and_records_call(db):
    llm = mock_client(db)
    a, ua = await llm.complete_json("unit-agent", "s", "u", Out, mock_context={"scenario_id": "db_pool"})
    b, _ = await llm.complete_json("unit-agent", "s", "u", Out, mock_context={"scenario_id": "db_pool"})
    assert a == b == Out(answer="saw db_pool", score=0.75)
    assert ua.mock and ua.model == "mock-llm"
    assert [r["mock"] for r in rows(db)] == [1, 1]


@pytest.mark.anyio
async def test_mock_without_handler_raises(db):
    with pytest.raises(LLMError, match="no mock handler"):
        await mock_client(db).complete_json("nobody", "s", "u", Out)


@pytest.mark.anyio
async def test_mock_handler_with_invalid_output_raises(db):
    register_mock("bad-agent")(lambda ctx: {"answer": "x"})
    with pytest.raises(LLMError, match="invalid output"):
        await mock_client(db).complete_json("bad-agent", "s", "u", Out)
    assert rows(db)[0]["validation_failed"] == 1


@pytest.mark.anyio
async def test_mock_context_never_reaches_openrouter(db):
    """Ground-truth rule: mock_context is for mock handlers only and must not be sent in live mode."""
    bodies = []

    def handler(req):
        bodies.append(req.content.decode())
        return ok('{"answer": "a", "score": 1}')

    await client(db, handler).complete_json("sre", "s", "u", Out, mock_context={"scenario_id": "GROUND-TRUTH-SENTINEL"})
    assert "GROUND-TRUTH-SENTINEL" not in bodies[0]
