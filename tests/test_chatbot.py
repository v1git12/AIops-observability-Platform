import pytest
from fastapi.testclient import TestClient

from app.chatbot import Chatbot
from app.config import Settings
from app.main import create_app
from tests.test_pipeline import DONE, Rig


@pytest.mark.anyio
async def test_context_pack_and_mock_replies_are_grounded_in_state(tmp_path):
    async with Rig(tmp_path) as rig:
        bot = Chatbot(rig.orch.ctx.llm, rig.orch, rig.runbook, rig.sim)
        r = await bot.reply("what's the current status?")
        assert "No incidents yet" in r.answer and r.cited_incidents == []

        rig.sim.inject("bad_deploy")
        inc = await rig.incident({"AWAITING_HUMAN"} | DONE)
        pack = bot.context_pack()
        assert [i["incident_id"] for i in pack["open_incidents"]] == [inc["incident_id"]]
        assert {e["key"] for e in pack["runbook"]} == {"db_pool", "memory_pressure", "disk_full"}
        brief = pack["latest_handoffs_by_incident"][inc["incident_id"]]
        assert brief[-1]["from"] == "rca" and brief[-1]["hypotheses"][0]["rank"] == 1
        assert "scenario_id" not in str(pack["open_incidents"]) and "ground_truth" not in str(pack)

        r = await bot.reply("what's happening now?")
        assert inc["incident_id"] in r.answer and r.cited_incidents == [inc["incident_id"]]
        r = await bot.reply("why did this happen? root cause?")
        assert "deploy" in r.answer.lower() and r.cited_incidents == [inc["incident_id"]]
        r = await bot.reply(f"tell me about {inc['incident_id']}")
        assert "rca" in r.answer.lower() or "RCA" in r.answer
        r = await bot.reply("explain inc_deadbeef")
        assert "don't see" in r.answer and r.cited_incidents == []
        r = await bot.reply("show the runbook")
        assert "db_pool" in r.answer
        r = await bot.reply("tell me a joke")
        assert "I can explain" in r.answer


@pytest.mark.anyio
async def test_cited_incidents_are_filtered_to_real_ones(tmp_path, monkeypatch):
    from app import llm as llm_module
    monkeypatch.setitem(llm_module._MOCK_HANDLERS, "chatbot",
                        lambda ctx: {"answer": "x", "cited_incidents": ["inc_00000000", ctx["pack"]["recent_incidents"][0]["incident_id"]]})
    async with Rig(tmp_path) as rig:
        rig.sim.inject("db_pool_exhaustion")
        inc = await rig.incident(DONE)
        r = await Chatbot(rig.orch.ctx.llm, rig.orch, rig.runbook, rig.sim).reply("anything")
        assert r.cited_incidents == [inc["incident_id"]]


def test_chat_endpoint(tmp_path):
    s = Settings(openrouter_api_key="", db_path=":memory:", sim_autostart=False, mock_delay_seconds=0,
                 runbook_path=str(tmp_path / "rb.json"))
    with TestClient(create_app(s)) as c:
        r = c.post("/api/chat", json={"message": "show the runbook", "history": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200 and "db_pool" in r.json()["answer"]
        assert c.post("/api/chat", json={"message": ""}).status_code == 422
