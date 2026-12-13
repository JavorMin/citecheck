"""FastAPI routes, the SSE progress stream, and the built React app."""
import asyncio
import json
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, run, web, write
from .config import ROOT, S


@asynccontextmanager
async def lifespan(app: FastAPI):
    run.startup()
    yield
    for task in list(run.TASKS.values()):
        task.cancel()
    web.stop_fixture_server()


app = FastAPI(title="citecheck", lifespan=lifespan)


class RunIn(BaseModel):
    question: str = Field(min_length=5, max_length=500)
    depth: Literal["quick", "standard", "deep"] = "quick"
    pipeline: Literal["full", "baseline"] = "full"


def _run_or_404(run_id: int) -> dict:
    r = db.one("SELECT * FROM runs WHERE id=?", (run_id,))
    if not r:
        raise HTTPException(404, "run not found")
    return r


def _run_view(r: dict) -> dict:
    return {"id": r["id"], "question": r["question"], "depth": r["depth"], "pipeline": r["pipeline"],
            "status": r["status"], "model": r["model"], "error": r["error"], "started_at": r["started_at"],
            "finished_at": r["finished_at"], "mode": json.loads(r["mode_json"]),
            "plan": json.loads(r["plan_json"]) if r["plan_json"] else None,
            "budget": json.loads(r["budget_json"]), "totals": run.totals(r["id"])}


@app.get("/health")
def health():
    return {"ok": True, "mode": S.mode(), "model": S.model}


@app.post("/api/runs", status_code=201)
async def create(body: RunIn):
    run_id = run.create_run(body.question.strip(), body.depth, body.pipeline)
    run.start(run_id)
    return {"id": run_id, "mode": S.mode()}


@app.get("/api/runs")
def history():
    return {"mode": S.mode(), "runs": [
        {"id": r["id"], "question": r["question"], "depth": r["depth"], "pipeline": r["pipeline"],
         "status": r["status"], "started_at": r["started_at"], "mode": json.loads(r["mode_json"]),
         "support_rate_after_repair": run.totals(r["id"])["support_rate_after_repair"]}
        for r in db.query("SELECT * FROM runs ORDER BY id DESC LIMIT 50")]}


@app.get("/api/runs/{run_id}")
def get_run(run_id: int):
    return _run_view(_run_or_404(run_id))


@app.get("/api/runs/{run_id}/events")
async def events(run_id: int, request: Request, after: int = 0):
    """SSE. Every event is persisted, so a reconnect (Last-Event-ID) or a finished run replays the full trace."""
    _run_or_404(run_id)
    last = int(request.headers.get("last-event-id") or after)

    async def stream():
        nonlocal last
        while True:
            rows = db.events_after(run_id, last)
            for e in rows:
                last = e["seq"]
                yield f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n"
            if any(e["type"] in ("done",) or (e["type"] == "error" and e["payload"].get("fatal")) for e in rows):
                return
            if not rows and db.one("SELECT status FROM runs WHERE id=?", (run_id,))["status"] in (
                    "done", "failed", "cancelled"):
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.25)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sources(run_id: int) -> list[dict]:
    nums = write.source_numbers(run_id)
    claims = db.query("SELECT evidence_ids_json, status FROM claims WHERE run_id=?", (run_id,))
    ev = db.query("SELECT id, source_id, quote FROM evidence WHERE run_id=?", (run_id,))
    out = []
    for s in db.query("SELECT * FROM sources WHERE run_id=? ORDER BY id", (run_id,)):
        mine = {e["id"] for e in ev if e["source_id"] == s["id"]}
        out.append({"id": s["id"], "number": nums.get(s["id"]), "url": s["url"], "domain": s["domain"],
                    "title": s["title"], "published_at": s["published_at"], "source_type": s["source_type"],
                    "interested_party": bool(s["interested_party"]), "fetch_status": s["fetch_status"],
                    "error": s["error"], "duplicate_of": s["duplicate_of"],
                    "evidence": [{"id": e["id"], "quote": e["quote"]} for e in ev if e["source_id"] == s["id"]],
                    "claims_resting_on_it": sum(1 for c in claims if c["status"] != "removed"
                                                and mine & set(json.loads(c["evidence_ids_json"])))})
    return out


@app.get("/api/runs/{run_id}/sources")
def sources(run_id: int):
    r = _run_or_404(run_id)
    return {"mode": json.loads(r["mode_json"]), "sources": _sources(run_id)}


@app.get("/api/runs/{run_id}/report")
def report(run_id: int):
    r = _run_or_404(run_id)
    rep = db.one("SELECT * FROM reports WHERE run_id=? ORDER BY version DESC LIMIT 1", (run_id,))
    if not rep:
        raise HTTPException(409, f"no report yet (run status: {r['status']})")
    nums = write.source_numbers(run_id)
    ev = {e["id"]: e for e in db.query(
        "SELECT e.id, e.quote, e.source_id, s.url, s.domain, s.title FROM evidence e "
        "JOIN sources s ON s.id=e.source_id WHERE e.run_id=?", (run_id,))}
    claims = []
    for c in db.query("SELECT * FROM claims WHERE run_id=? ORDER BY idx", (run_id,)):
        checks = db.query("SELECT * FROM claim_checks WHERE claim_id=? ORDER BY id", (c["id"],))
        ids = json.loads(c["evidence_ids_json"])
        claims.append({
            "idx": c["idx"], "section": c["section"], "text": c["text"], "original_text": c["original_text"],
            "status": c["status"], "repair_action": c["repair_action"],
            "initial_verdict": checks[0]["verdict"] if checks else ("removed" if c["status"] == "removed" else None),
            "citations": [{"evidence_id": i, "source_number": nums.get(ev[i]["source_id"]), "quote": ev[i]["quote"],
                           "url": ev[i]["url"], "domain": ev[i]["domain"], "source_id": ev[i]["source_id"]}
                          for i in ids if i in ev],
            "checks": [{"round": k["round"], "verdict": k["verdict"], "action": k["action"],
                        "uncovered_part": k["uncovered_part"], "reason": k["reason"], "model": k["verifier_model"],
                        "prompt_version": k["prompt_version"], "evidence_ids": json.loads(k["evidence_ids_json"])}
                       for k in checks]})
    conflicts = []
    for c in db.query("SELECT * FROM conflicts WHERE run_id=? ORDER BY id", (run_id,)):
        sides = json.loads(c["sides_json"])
        conflicts.append({"topic": c["topic"], "kind": c["kind"], "explanation": c["explanation"],
                          "followup": c["followup"], "resolved": bool(c["resolved"]),
                          "sides": [{**sd, "source_numbers": sorted({nums[s] for s in sd["source_ids"] if s in nums}),
                                     "quotes": [ev[i]["quote"] for i in sd["evidence_ids"] if i in ev]}
                                    for sd in sides]})
    segs = json.loads(rep["blocks_json"])
    return {"run_id": run_id, "status": r["status"], "version": rep["version"], "mode": json.loads(r["mode_json"]),
            "markdown": rep["markdown"], "ui_markdown": run.render(segs, run_id, ui=True),
            "claims": claims, "conflicts": conflicts, "totals": run.totals(run_id)}


@app.get("/api/runs/{run_id}/export.md", response_class=PlainTextResponse)
def export(run_id: int):
    rep = db.one("SELECT markdown FROM reports WHERE run_id=? ORDER BY version DESC LIMIT 1", (run_id,))
    if not rep:
        raise HTTPException(404, "no report")
    return PlainTextResponse(rep["markdown"], headers={"Content-Disposition": f'attachment; filename="run-{run_id}.md"'})


@app.get("/api/sources/{source_id}/snapshot")
def snapshot(source_id: int, evidence_id: int | None = None):
    s = db.one("SELECT * FROM sources WHERE id=?", (source_id,))
    if not s:
        raise HTTPException(404, "source not found")
    ev = db.query("SELECT id, char_start, char_end FROM evidence WHERE source_id=? ORDER BY char_start", (source_id,))
    return {"id": s["id"], "url": s["url"], "title": s["title"], "fetched_at": s["fetched_at"],
            "fetch_status": s["fetch_status"], "text": s["text"],
            "highlights": [{"evidence_id": e["id"], "start": e["char_start"], "end": e["char_end"],
                            "active": e["id"] == evidence_id} for e in ev]}


@app.post("/api/runs/{run_id}/cancel")
def cancel(run_id: int):
    _run_or_404(run_id)
    task = run.TASKS.get(run_id)
    if not task:
        return {"cancelled": False, "reason": "run is not active"}
    task.cancel()
    return {"cancelled": True}


_dist = ROOT / "web" / "dist"
if _dist.exists():
    app.mount("/", StaticFiles(directory=_dist, html=True), name="web")
