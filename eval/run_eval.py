"""Evaluation (plan section 13).

  uv run python eval/run_eval.py          verifier calibration + full-vs-baseline pipeline on the fixture corpus
  uv run python eval/run_eval.py --live   verifier calibration + the live question set (needs a Claude key and
                                          SEARCH_API_KEY; spends money)

The verifier is whichever one is active: Claude when a key is configured, otherwise the offline lexical
stand-in. Runs go to data/eval.sqlite3 so they don't mix with the app's history.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABELS = ["supported", "partially_supported", "not_supported", "contradicted"]
CLEAR_TARGET = 0.90


def load(name: str) -> list[dict]:
    return [json.loads(line) for line in (HERE / name).read_text(encoding="utf-8").splitlines() if line.strip()]


async def calibrate(S, run, verify, db) -> dict:
    pairs = load("verifier_pairs.jsonl")
    ctx = None
    if S.llm_mode == "claude":
        from citecheck.tools import Budget, ToolBox
        rid = run.create_run("eval: verifier calibration", "quick")
        budget = Budget.for_depth("quick")
        ctx = run.Ctx(rid, "eval", "quick", budget, ToolBox(rid, budget), run.STEPS["claude"])
        sem = asyncio.Semaphore(4)

        async def judge(p):
            async with sem:
                rows = [{"domain": "eval.example", "quote": p["passage"], "context": p["passage"]}]
                return (await verify.claude_verify(ctx, p["claim"], p["claim"], rows)).verdict
        got = await asyncio.gather(*(judge(p) for p in pairs))
        name = f"Claude ({S.model})"
    else:
        got = [verify.lexical_verdict(p["claim"], [p["passage"]]).verdict for p in pairs]
        name = "offline lexical stand-in"

    confusion = Counter((p["label"], g) for p, g in zip(pairs, got))
    exact = sum(p["label"] == g for p, g in zip(pairs, got)) / len(pairs)
    # "Clear cases": fully supported vs not supported at all (not_supported or contradicted); partial excluded.
    clear = [(p["label"] == "supported", g == "supported") for p, g in zip(pairs, got) if p["label"] != "partially_supported"]
    clear_agree = sum(a == b for a, b in clear) / len(clear)

    print(f"\n== Verifier calibration: {name}, {len(pairs)} labelled pairs ==")
    print(f"{'human \\ verifier':<22}" + "".join(f"{lab[:13]:>15}" for lab in LABELS))
    for lab in LABELS:
        print(f"{lab:<22}" + "".join(f"{confusion[(lab, g)]:>15}" for g in LABELS))
    print(f"exact 4-way agreement: {exact:.1%}")
    print(f"clear-case agreement (supported vs not supported/contradicted, {len(clear)} pairs): {clear_agree:.1%} "
          f"(target {CLEAR_TARGET:.0%}: {'met' if clear_agree >= CLEAR_TARGET else 'NOT met'})")
    if ctx:
        print(f"cost ${ctx.budget.spent['cost_usd']:.4f}")
    return {"verifier": name, "exact": exact, "clear": clear_agree}


def report_metrics(db, run_id: int, rubric: dict) -> dict:
    from citecheck.run import totals
    md = db.one("SELECT markdown FROM reports WHERE run_id=? ORDER BY version DESC", (run_id,))["markdown"]
    body = md.split("\n## Sources")[0]
    lines = [ln for ln in body.split("\n") if ln.strip() and not ln.startswith("#") and not ln.lstrip().startswith("|")
             and "Removed during verification" not in ln]
    text = re.sub(r"\s+((?:\[\d+\])+)", r"\1", " ".join(lines))          # attach [n] to its sentence
    sents = [s for s in re.split(r"(?<=[.!?\]])\s+", text) if len(s.split()) >= 3]
    cited = sum(bool(re.search(r"\[\d+\]", s)) for s in sents) / len(sents) if sents else 0.0
    found = []
    for c in db.query("SELECT sides_json FROM conflicts WHERE run_id=?", (run_id,)):
        doms = []
        for side in json.loads(c["sides_json"]):
            doms.append({r["domain"] for r in db.query(
                f"SELECT domain FROM sources WHERE id IN ({','.join('?' * len(side['source_ids']))})",
                tuple(side["source_ids"]))})
        found.append(doms)
    expected = rubric.get("expected_conflicts", [])
    hits = sum(any((a in d[0] and b in d[1]) or (b in d[0] and a in d[1]) for d in found) for a, b in expected)
    must = rubric.get("must_mention", [])
    t = totals(run_id)
    return {**t, "cited_share": round(cited, 3), "conflicts_expected_found": f"{hits}/{len(expected)}",
            "rubric": f"{sum(m.lower() in md.lower() for m in must)}/{len(must)}"}


async def pipelines(run, db, S) -> None:
    q = next(x for x in load("questions.jsonl") if x.get("fixture"))
    rows = {}
    for pipeline in ("baseline", "full"):
        rid = run.create_run(q["question"], "quick", pipeline=pipeline)
        t0 = time.monotonic()
        await run.execute(rid)
        status = db.one("SELECT status, error FROM runs WHERE id=?", (rid,))
        if status["status"] != "done":
            print(f"{pipeline}: run {rid} {status['status']}: {status['error']}")
            continue
        rows[pipeline] = {**report_metrics(db, rid, q), "wall_s": round(time.monotonic() - t0, 1), "run": rid}
    print(f"\n== Baseline vs full pipeline: fixture question, quick depth, LLM={S.llm_mode}, search={S.search_mode} ==")
    keys = ["support_rate_before_repair", "support_rate_after_repair", "cited_share", "domains", "sources",
            "claims", "claims_removed", "conflicts", "conflicts_expected_found", "rubric", "searches", "pages_read",
            "llm_calls", "cost_usd", "wall_s", "run"]
    print(f"{'metric':<28}" + "".join(f"{p:>14}" for p in rows))
    for k in keys:
        print(f"{k:<28}" + "".join(f"{str(rows[p].get(k)):>14}" for p in rows))


async def live(run, db, S) -> None:
    qs = [q for q in load("questions.jsonl") if not q.get("fixture")]
    print(f"\n== Live question set: {len(qs)} questions, quick depth ({time.strftime('%Y-%m-%d')}) ==")
    for q in qs:
        rid = run.create_run(q["question"], "quick")
        await run.execute(rid)
        st = db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"]
        m = report_metrics(db, rid, q) if st == "done" else {}
        print(f"{q['id']:<9} {st:<9} support {m.get('support_rate_after_repair')}  cited {m.get('cited_share')}  "
              f"domains {m.get('domains')}  conflicts {m.get('conflicts')}  rubric {m.get('rubric')}  "
              f"${m.get('cost_usd', 0):.3f}  run {rid}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="run the live question set (needs keys, spends money)")
    args = ap.parse_args()
    os.environ.setdefault("DB_PATH", str(HERE.parent / "data" / "eval.sqlite3"))
    if not args.live:
        os.environ["FIXTURE_MODE"] = "1"          # the pipeline comparison always uses the fixture corpus
    sys.path.insert(0, str(HERE.parent))
    from citecheck import db, run, verify, web
    from citecheck.config import S

    if args.live and (S.llm_mode != "claude" or S.search_mode == "fixture"):
        print("Live question set not run: needs ANTHROPIC_API_KEY (or ANTHROPIC_AUTH_TOKEN) and SEARCH_API_KEY.")
        return 2
    run.startup()
    try:
        async def go():
            await calibrate(S, run, verify, db)
            await (live(run, db, S) if args.live else pipelines(run, db, S))
        asyncio.run(go())
    finally:
        web.stop_fixture_server()
    return 0


if __name__ == "__main__":
    sys.exit(main())
