"""The HTTP API the UI uses, through an in-process client: start a run, follow SSE progress to `done`,
then fetch report (numbered citations, verdict ledger, conflicts), sources, snapshot, export, cancel."""
import json

import pytest
from fastapi.testclient import TestClient

from citecheck.main import app

QUESTION = "Which vector database fits our scale of about 20 million vectors?"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def follow_events(client, run_id):
    events = []
    with client.stream("GET", f"/api/runs/{run_id}/events") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        for line in r.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


@pytest.fixture(scope="module")
def finished(client):
    r = client.post("/api/runs", json={"question": QUESTION, "depth": "quick"})
    assert r.status_code == 201 and r.json()["mode"]["offline"] is True
    run_id = r.json()["id"]
    return run_id, follow_events(client, run_id)


def test_health_reports_offline_mode(client):
    h = client.get("/health").json()
    assert h["ok"] and h["mode"] == {"llm": "offline", "search": "fixture", "offline": True}
    assert h["model"] == "claude-opus-5-5"


def test_sse_progress_reaches_done_in_order(finished):
    _, events = finished
    types = [e["type"] for e in events]
    assert types[-1] == "done" and [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    for t in ("plan", "search", "read", "evidence", "conflict", "claims", "verdict"):
        assert t in types, t
    assert types.index("plan") < types.index("search") < types.index("verdict") < types.index("done")


def test_sse_replays_from_last_event_id(client, finished):
    run_id, events = finished
    with client.stream("GET", f"/api/runs/{run_id}/events", headers={"Last-Event-ID": str(events[-3]["seq"])}) as r:
        replay = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    assert [e["seq"] for e in replay] == [e["seq"] for e in events[-2:]]


def test_report_has_citations_ledger_and_conflict(client, finished):
    run_id, _ = finished
    rep = client.get(f"/api/runs/{run_id}/report").json()
    assert rep["mode"]["offline"] is True and rep["status"] == "done"
    assert "[1]" in rep["markdown"] and "## Sources" in rep["markdown"]
    assert "](#cite-" in rep["ui_markdown"]
    initial = [c["initial_verdict"] for c in rep["claims"]]
    assert "not_supported" in initial and initial.count("supported") >= 2
    planted = next(c for c in rep["claims"] if "500 million" in c["original_text"])
    assert planted["repair_action"] == "rewritten" and planted["checks"][0]["verdict"] == "not_supported"
    assert all(c["citations"] for c in rep["claims"] if c["status"] != "removed")
    direct = [c for c in rep["conflicts"] if c["kind"] == "direct contradiction"]
    assert direct and sorted(n for s in direct[0]["sides"] for n in s["source_numbers"]) == [2, 4]
    assert all(s["quotes"] for s in direct[0]["sides"])
    assert rep["totals"]["support_rate_before_repair"] < rep["totals"]["support_rate_after_repair"] == 1.0


def test_run_view_and_history(client, finished):
    run_id, _ = finished
    view = client.get(f"/api/runs/{run_id}").json()
    assert view["status"] == "done" and view["plan"]["subquestions"] and view["mode"]["llm"] == "offline"
    assert view["totals"]["searches"] <= view["budget"]["searches"]
    hist = client.get("/api/runs").json()
    assert any(r["id"] == run_id and r["support_rate_after_repair"] == 1.0 for r in hist["runs"])


def test_sources_and_snapshot_highlight(client, finished):
    run_id, _ = finished
    srcs = client.get(f"/api/runs/{run_id}/sources").json()["sources"]
    by_domain = {s["domain"]: s for s in srcs}
    assert by_domain["gone.example"]["fetch_status"] == "failed"
    assert by_domain["newsfeed.example"]["duplicate_of"] == by_domain["benchlab.example"]["id"]
    assert by_domain["docs.quillvec.example"]["interested_party"] is True
    bench = by_domain["benchlab.example"]
    assert bench["number"] == 2 and bench["source_type"] == "independent" and bench["claims_resting_on_it"] >= 1
    ev = bench["evidence"][0]
    snap = client.get(f"/api/sources/{bench['id']}/snapshot", params={"evidence_id": ev["id"]}).json()
    active = next(h for h in snap["highlights"] if h["active"])
    assert snap["text"][active["start"]:active["end"]] == ev["quote"]


def test_export_markdown(client, finished):
    run_id, _ = finished
    r = client.get(f"/api/runs/{run_id}/export.md")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and "## Sources" in r.text


def test_errors_and_cancel(client, finished):
    run_id, _ = finished
    assert client.get("/api/runs/999999").status_code == 404
    assert client.post("/api/runs", json={"question": "hi"}).status_code == 422
    assert client.post("/api/runs", json={"question": QUESTION, "depth": "huge"}).status_code == 422
    assert client.post(f"/api/runs/{run_id}/cancel").json()["cancelled"] is False


def test_cancel_a_running_run(client):
    run_id = client.post("/api/runs", json={"question": QUESTION, "depth": "quick"}).json()["id"]
    client.post(f"/api/runs/{run_id}/cancel")
    events = follow_events(client, run_id)
    status = client.get(f"/api/runs/{run_id}").json()["status"]
    # Cancellation races with a fast offline run: either it was cancelled, or it had already finished.
    assert (status == "cancelled" and events[-1]["type"] == "error") or (status == "done" and events[-1]["type"] == "done")


@pytest.mark.anyio
async def test_cancel_before_start_still_closes_the_run():
    from citecheck import db, run
    run_id = run.create_run(QUESTION, "quick")
    run.start(run_id)
    run.TASKS[run_id].cancel()                 # cancelled before its first step
    import asyncio
    await asyncio.sleep(0.05)
    assert db.one("SELECT status FROM runs WHERE id=?", (run_id,))["status"] == "cancelled"
    assert db.events_after(run_id, 0)[-1]["type"] == "error"


def test_built_ui_is_served_by_fastapi(client):
    import re
    from citecheck.config import ROOT
    if not (ROOT / "web" / "dist" / "index.html").exists():
        pytest.skip("web/dist not built: run `npm run build` in web/ first")
    page = client.get("/")
    assert page.status_code == 200 and '<div id="root">' in page.text
    for asset in re.findall(r'(?:src|href)="(/assets/[^"]+)"', page.text):
        assert client.get(asset).status_code == 200, asset
    assert client.get("/health").json()["ok"]            # API routes still win over the static mount


def test_each_conflict_appears_once_in_the_live_feed(client, finished):
    run_id, events = finished
    conflicts = [e["payload"] for e in events if e["type"] == "conflict"]
    firsts = [c["key"] for c in conflicts if not c["update"]]
    assert len(firsts) == len(set(firsts))                       # first sighting emitted once per source pair
    for c in conflicts:
        if c["update"]:
            assert c["key"] in firsts and c["followup"]           # a re-check updates an existing entry
    assert any(c["update"] for c in conflicts)                   # the follow-up re-check really happened
    assert len(set(firsts)) == len(client.get(f"/api/runs/{run_id}/report").json()["conflicts"])


def test_ui_feed_replaces_a_rechecked_conflict():
    import shutil
    import subprocess
    from citecheck.config import ROOT
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    r = subprocess.run([node, "--test", "src/feed.test.ts"], cwd=ROOT / "web", capture_output=True, text=True,
                       encoding="utf-8", timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
