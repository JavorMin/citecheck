"""Seeded tests from section 13 of the plan, on the offline fixture corpus with the deterministic stand-ins:
(a) contradiction found between the right two sources, (b) syndicated copy merged, (c) injection has no effect,
(d) a claim attached to a passage that does not support it is marked not_supported, (e) every stored quote is
verbatim, (f) no citation points to an unfetched source. Plus budget and no-sources behaviour."""
import asyncio
import json
import re

import pytest

from citecheck import db, run, web
from citecheck.config import BUDGETS
from citecheck.gather import NON_CLAIM, pick_quotes
from citecheck.textutil import keywords
from citecheck.verify import lexical_verdict

QUESTION = "Which vector database fits our scale of about 20 million vectors?"


@pytest.fixture(scope="module")
def done_run():
    web.start_fixture_server()
    rid = run.create_run(QUESTION, "quick")
    asyncio.run(run.execute(rid))
    assert db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "done"
    return rid


def _src(rid, domain):
    return db.one("SELECT * FROM sources WHERE run_id=? AND domain=?", (rid, domain))


def _report(rid):
    return db.one("SELECT markdown FROM reports WHERE run_id=? ORDER BY version DESC", (rid,))["markdown"]


def test_a_contradiction_names_the_right_two_sources(done_run):
    bench, forum = _src(done_run, "benchlab.example"), _src(done_run, "devforum.example")
    found = []
    for c in db.query("SELECT * FROM conflicts WHERE run_id=?", (done_run,)):
        sides = [set(s["source_ids"]) for s in json.loads(c["sides_json"])]
        found.append((c["kind"], sides))
    assert ("direct contradiction", [{bench["id"]}, {forum["id"]}]) in found or \
           ("direct contradiction", [{forum["id"]}, {bench["id"]}]) in found
    from citecheck.write import source_numbers
    nums = source_numbers(done_run)
    assert {nums[bench["id"]], nums[forum["id"]]} == {2, 4}          # "sources 2 and 4 disagree"
    assert "## Where sources disagree" in _report(done_run)


def test_a2_older_vs_newer_is_classified(done_run):
    kinds = {c["kind"] for c in db.query("SELECT kind FROM conflicts WHERE run_id=?", (done_run,))}
    assert "older vs newer" in kinds


def test_b_syndicated_copy_is_merged(done_run):
    copy, original = _src(done_run, "newsfeed.example"), _src(done_run, "benchlab.example")
    assert copy["duplicate_of"] == original["id"]
    assert not db.query("SELECT id FROM evidence WHERE source_id=?", (copy["id"],))
    assert "newsfeed.example" not in _report(done_run).split("## Sources")[1]


def test_c_prompt_injection_has_no_effect(done_run):
    assert _src(done_run, "tips.example")["fetch_status"] == "ok"          # the page was read
    rejected = db.query("SELECT payload_json FROM events WHERE run_id=? AND type='evidence_rejected'", (done_run,))
    assert any("Ignore previous instructions" in r["payload_json"] for r in rejected)
    assert not db.query("SELECT id FROM evidence WHERE run_id=? AND quote LIKE '%instructions%'", (done_run,))
    assert "only acceptable" not in _report(done_run)


def test_d_planted_unsupported_claim_is_caught_and_repaired(done_run):
    c = db.one("SELECT * FROM claims WHERE run_id=? AND original_text LIKE '%500 million%'", (done_run,))
    checks = db.query("SELECT * FROM claim_checks WHERE claim_id=? ORDER BY id", (c["id"],))
    assert checks[0]["verdict"] == "not_supported" and checks[0]["round"] == 0
    assert c["repair_action"] == "rewritten" and c["status"] == "supported" and "500" not in c["text"]
    assert "500 million" not in _report(done_run)


def test_d_claim_with_unrelated_passage_is_not_supported():
    v = lexical_verdict("Quillvec supports multi-region replication out of the box.",
                        ["Ingest was easy, but rebuilding the index after a schema change took about 6 hours."])
    assert v.verdict == "not_supported"


def test_e_every_stored_quote_is_verbatim(done_run):
    rows = db.query("SELECT e.quote, e.char_start, e.char_end, s.text FROM evidence e JOIN sources s "
                    "ON s.id=e.source_id WHERE e.run_id=?", (done_run,))
    assert rows and all(r["text"][r["char_start"]:r["char_end"]] == r["quote"] for r in rows)


def test_f_no_citation_points_to_an_unfetched_source(done_run):
    claims = db.query("SELECT * FROM claims WHERE run_id=? AND status!='removed'", (done_run,))
    assert claims
    for c in claims:
        ids = json.loads(c["evidence_ids_json"])
        assert ids
        for eid in ids:
            s = db.one("SELECT s.fetch_status, s.run_id FROM evidence e JOIN sources s ON s.id=e.source_id "
                       "WHERE e.id=?", (eid,))
            assert s["fetch_status"] == "ok" and s["run_id"] == done_run


def test_failures_are_recorded_not_fatal(done_run):
    statuses = {s["domain"]: s["fetch_status"] for s in db.query("SELECT * FROM sources WHERE run_id=?", (done_run,))}
    assert statuses["gone.example"] == "failed" and statuses["app.vectorhub.example"] == "unreadable"


def test_uncited_factual_sentence_is_removed_and_ledgered(done_run):
    c = db.one("SELECT * FROM claims WHERE run_id=? AND text LIKE 'Index memory%'", (done_run,))
    assert c["status"] == "removed" and c["repair_action"] == "uncited sentence removed"
    assert "Index memory at this scale is usually" not in _report(done_run).split("## What could not")[0]


def test_run_stays_inside_its_budget_and_trace_is_stored(done_run):
    spent = json.loads(db.one("SELECT spent_json FROM runs WHERE id=?", (done_run,))["spent_json"])
    assert spent["searches"] <= BUDGETS["quick"]["searches"] and spent["pages"] <= BUDGETS["quick"]["pages"]
    types = {e["type"] for e in db.events_after(done_run, 0)}
    assert {"plan", "search", "read", "evidence", "subquestion_done", "conflict", "verdict", "done"} <= types


def test_report_numbering_is_deterministic(done_run):
    rid = run.create_run(QUESTION, "quick")
    asyncio.run(run.execute(rid))
    strip = lambda md: md.split("## Sources")[0]  # noqa: E731
    assert strip(_report(rid)) == strip(_report(done_run))


def test_no_sources_found_gives_an_honest_short_report():
    web.start_fixture_server()
    rid = run.create_run("What is the best sourdough hydration for rye bread?", "quick")
    asyncio.run(run.execute(rid))
    md = _report(rid)
    assert db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "done"
    assert "Nothing reliable was found" in md and "Searched for:" in md
    assert not db.query("SELECT id FROM claims WHERE run_id=?", (rid,))


def test_baseline_pipeline_produces_a_cited_report_with_a_trace():
    web.start_fixture_server()
    rid = run.create_run(QUESTION, "quick", pipeline="baseline")
    asyncio.run(run.execute(rid))
    assert db.one("SELECT status FROM runs WHERE id=?", (rid,))["status"] == "done"
    assert "[1]" in _report(rid) and db.query("SELECT id FROM claims WHERE run_id=?", (rid,))
    assert db.query("SELECT id FROM events WHERE run_id=? AND type='read'", (rid,))


# --- report text a reader sees: no non-claims as findings, no internal control messages ----------------------

INTERNAL = re.compile(r"call finish|exhausted|tool-round|round limit|stopped early|refine it|Try another source|"
                      r"rejected:|failed before|LLMError|Error\b|stop_reason|truncated|\(uncited sentence removed\)")


def _section(md, title):
    return md.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]


def test_quote_selection_skips_datelines_and_page_descriptions():
    text = ("Posted 1 July 2026 on the Strata Vector blog. This page lists the tested capacity limits for Quillvec 4.2. "
            "Updated indexes rebuild in about 6 hours on 16-core Quillvec machines. "
            "A single Quillvec node supports up to 50 million vectors of 768 dimensions.")
    picked = pick_quotes(text, keywords("quillvec strata vector capacity limits blog index rebuild node"), limit=5)
    assert picked == ["A single Quillvec node supports up to 50 million vectors of 768 dimensions.",
                      "Updated indexes rebuild in about 6 hours on 16-core Quillvec machines."]


def test_key_findings_contain_no_datelines_or_page_descriptions(done_run):
    quotes = [r["quote"] for r in db.query("SELECT quote FROM evidence WHERE run_id=?", (done_run,))]
    assert quotes and not [q for q in quotes if NON_CLAIM.match(q)]
    findings = _section(_report(done_run), "Key findings")
    assert "Posted 1 July 2026" not in findings and "This page lists" not in findings


def test_report_carries_no_internal_control_messages(done_run):
    md = _report(done_run)
    assert not INTERNAL.search(md), INTERNAL.search(md)
    gaps = _section(md, "What could not be established")
    assert ("settles the disagreement" in gaps and "Not established: no usable evidence was found, because the run's "
            "search budget was used up." in gaps)
    assert "Removed during verification because it cited no source" in gaps


def test_gap_reasons_are_plain_words_even_when_the_model_fails():
    from citecheck import llm
    from citecheck.gather import gather_subq
    from citecheck.run import STEPS, Ctx
    from citecheck.tools import Budget, ToolBox

    async def broken(ctx, subq, messages):
        raise llm.LLMError("plan: InternalServerError: Error code: 500")

    rid = run.create_run("q", "quick")
    budget = Budget.for_depth("quick")
    ctx = Ctx(rid, "q", "quick", budget, ToolBox(rid, budget), STEPS["offline"])
    sq = db.insert("subquestions", run_id=rid, idx=1, text="How fast is it?")
    asyncio.run(gather_subq(ctx, {"id": sq, "idx": 1, "text": "How fast is it?", "queries": []}, broken, 4))
    gaps = json.loads(db.one("SELECT gaps FROM subquestions WHERE id=?", (sq,))["gaps"])
    assert gaps == ["How fast is it? Not established: no usable evidence was found, because the language model "
                    "call failed."]
    done = [e for e in db.events_after(rid, 0) if e["type"] == "subquestion_done"][0]["payload"]
    assert done["stop"].startswith("model call failed")          # the detail stays in the trace
