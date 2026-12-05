import pytest

from app.evidence import filter_resolvable, resolves
from app.runbook import Runbook
from app.schemas import EvidenceRef, RunbookEntry
from tests.conftest import World


@pytest.fixture
def rb(tmp_path):
    from app.config import ROOT
    return Runbook(tmp_path / "live.json", ROOT / "data" / "runbook.json")


def test_runbook_seeded_from_seed_file_not_modifying_it(rb):
    assert {e.key for e in rb.all()} == {"db_pool", "memory_pressure", "disk_full"}


def test_search_needs_two_symptom_hits_and_ranks(rb):
    sig = ["db.client.connection.pending_requests", "Timeout waiting for connection from pool (pool_size=20)", "PoolTimeoutError"]
    m = rb.search(sig)
    assert m[0]["key"] == "db_pool" and m[0]["matched"] and len(m[0]["hits"]) >= 3
    assert not any(x["matched"] for x in m[1:])
    one_hit = rb.search(["something about heap only"])
    assert all(not x["matched"] for x in one_hit)  # a single hit is not enough
    assert any(x["key"] == "memory_pressure" and x["hits"] == ["heap"] for x in one_hit)


def test_upsert_delete_reset_roundtrip(rb):
    e = RunbookEntry(key="new", title="New", symptoms=["a", "b"], fix_action="restart_service", steps=["s"], added_by="human")
    rb.upsert(e)
    assert rb.get("new").added_by == "human"
    rb.upsert(e.model_copy(update={"title": "Changed"}))
    assert [x.title for x in rb.all() if x.key == "new"] == ["Changed"]
    assert rb.delete("new") and not rb.delete("new")
    rb.upsert(e)
    rb.reset()
    assert rb.get("new") is None and len(rb.all()) == 3


def test_evidence_refs_must_resolve_to_stored_signals(db, settings, rb):
    w = World(db, settings)
    w.tick(5)
    w.sim.inject("bad_deploy", w.now)
    w.tick(6)
    trace = w.q.fetch_traces(None, 30, "error", 1, w.now)[0]["trace_id"]
    log_id = w.q.fetch_logs(None, 30, min_severity="ERROR", now_ns=w.now)[0]["id"]
    good = [EvidenceRef(kind="metric", ref="checkout-api/http.server.error_ratio"),
            EvidenceRef(kind="trace", ref=trace), EvidenceRef(kind="log", ref=str(log_id)),
            EvidenceRef(kind="deploy", ref="dep-4821"), EvidenceRef(kind="runbook", ref="db_pool")]
    bad = [EvidenceRef(kind="metric", ref="nope/cpu"), EvidenceRef(kind="trace", ref="f" * 32),
           EvidenceRef(kind="log", ref="999999"), EvidenceRef(kind="log", ref="abc"),
           EvidenceRef(kind="deploy", ref="dep-0000"), EvidenceRef(kind="runbook", ref="ghost")]
    assert all(resolves(r, db, rb) for r in good)
    assert not any(resolves(r, db, rb) for r in bad)
    ok, dropped = filter_resolvable(good + bad, db, rb)
    assert (len(ok), len(dropped)) == (5, 6)
    w.sim.shutdown()


def test_rolled_back_deploy_is_no_longer_reported(db, settings):
    w = World(db, settings)
    w.tick(10)
    w.sim.inject("bad_deploy", w.now)
    w.tick(4)
    assert w.q.version_changes(300, w.now) and w.q.deploy_events(300, w.now)
    w.sim.apply_fix("rollback_deploy", now_ns=w.now)
    w.tick(6)
    assert w.q.version_changes(300, w.now) == []
    assert w.q.deploy_events(300, w.now) == [] and len(w.q.deploy_events(300, w.now, active_only=False)) == 1
    w.sim.shutdown()
