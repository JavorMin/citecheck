# Decisions

"The plan" in this file is the build specification that was written before the code. The plan left six decisions open. Each one took the plan's default.
Every other choice made while building is listed below too, with the reason for it.

## Open decisions (plan section 19)

| | Decision | Taken | Note |
|---|---|---|---|
| D1 | Search provider | **Tavily** | It is called with raw httpx (`POST https://api.tavily.com/search`, `Authorization: Bearer`), checked against Tavily's current docs. There is no Brave adapter: `SEARCH_PROVIDER=brave` fails at startup with a clear error rather than falling back quietly. |
| D2 | Who hosts the agent loop | **Own code on the Messages API** | A pipeline controlled by code, with one agentic step (gather). Managed Agents is not used. |
| D3 | Model tiers | **`claude-opus-5-5` everywhere** | One config value, `CLAUDE_MODEL`. No cheaper tier was tried for the sub-agents, because no key was available to measure one. |
| D4 | Report language | **Follows the question** | The writer prompt says so, and keeps the section headings fixed because the code parses them. The UI, the placeholder content and the offline stand-ins are English. |
| D5 | Public demo | **Not built** | Deployment was out of scope, so there are no per-IP caps, daily budget or gallery. |
| D6 | Topic for the example gallery | **General** | The only example is the fixture topic (made-up vector databases). |

## Architecture

- **Pipeline with one agentic step, not a free agent.** The plan, the budgets, the evidence gate, the citation
  bookkeeping, the comparison, the repair loop and the verdict table are ordinary code. Only the gatherer picks
  its next tool call (search, read, save_evidence, finish), one loop per sub-question, run in parallel. Runs
  are therefore bounded, the trace is readable, and every step can be tested without a model.
- **Own search and fetch, not Claude's built-in web tools.** The verbatim-quote gate needs the exact page text
  that was saved. The SSRF guard and the size and time caps need to sit in our code.
- **Verbatim-quote gate.** `save_evidence` stores a quote only if it occurs in the saved snapshot, comparing
  with whitespace collapsed, and stores the exact substring with its offsets. It also rejects quotes that look
  like instructions ("ignore previous instructions") and quotes from pages that were not fetched successfully
  in this run.
- **Citations API with one block per quote.** Each source is a custom-content document, and each of its
  content blocks is one evidence quote. A `content_block_location` citation then maps straight back to
  evidence ids, so no text matching is needed.
- **Verifier kept apart from the writer.** It sees only the claim, the sentence around it, the cited quotes and
  ±300 characters of surrounding page text. Deterministic checks run first: the citation exists, the quote is
  verbatim, and the source was fetched in this run.
- **Repair policy.** At most 2 rounds. Each round:
  - (a) re-cite: look in the evidence store for a passage that supports the claim as written;
  - (b) otherwise rewrite the claim down to what its quote says, then re-verify.

  Claims still not supported or contradicted are removed from the body. They stay in the ledger, and the report
  lists them under "Removed during verification". Partially supported claims stay, labelled.
- **Budgets** follow plan section 10 (quick 8/10/4 rounds/180 s, standard 16/24/6/360 s, deep 30/45/8/720 s).
  There is also a per-run cost ceiling (`MAX_RUN_COST_USD`) and a token ceiling.
- **Storage.** SQLite in WAL mode, with a short-lived connection per call. Events are an append-only table with
  a sequence number per run, which is what lets SSE resume from `Last-Event-ID`.

## Working without credentials

No Anthropic key, `ant` CLI or search key was available, and none could be created. So every external service
sits behind an adapter with two implementations, picked automatically from config:

| Service | Real implementation | Offline stand-in | How the real one is tested |
|---|---|---|---|
| Claude (plan, gather turn, compare, write, fixup, verify, rewrite) | `anthropic` SDK, `client.beta.messages.*` | Deterministic code that emits the same data structures | Stubbed httpx2 transport: request body and headers, structured outputs, the tool loop, `pause_turn`, refusal retry, streamed `citations_delta` |
| Search | Tavily over httpx | Keyword-ranked `fixtures/web/index.json` | `httpx.MockTransport`: request shape, parsing, 429 retry, 5xx give-up, 401 not retried |
| Fetch and extraction | **Real in both modes** | n/a | Fixture pages are served on `127.0.0.1:8114`. One manual fetch of `https://example.com/` through the guard also succeeded. |

Some parts are real in both modes:

- the evidence gate;
- citation bookkeeping;
- the repair-loop control flow;
- conflict storage and its id validation;
- source dedupe;
- the verdict table.

The only change is which function produces a verdict or a sentence.

**Honesty markers.** Every API response carries `mode: {llm, search, offline}`. The UI shows an "OFFLINE MODE"
badge, and a note above any report that a stand-in wrote. The stand-in report says it was "assembled ... by
deterministic code, not written by a model".

**The fixture host is allowed through an exact `host:port` allow-list** (`127.0.0.1:8114`). That list is passed
to the fetcher only in fixture mode and in tests. The guard itself is not weakened. Loopback stays blocked
without the list, and `localhost:8114` stays blocked even with it.

## Deviations from the plan

1. **anthropic SDK 2.20 rather than 1.x.** The installed package is the ground truth. It uses `httpx2`, sends
   `Authorization: Bearer` with `anthropic-version: 2026-10-21`, and has no `temperature`. Thinking is left at
   its Opus 5.5 default, which is always on, and effort is set explicitly per step:
   - medium for plan, gather, compare, the uncited-sentence fixup and rewrite;
   - high for write and verify.

   Forced `tool_choice` returns a 400 on Opus 5.5, so the gatherer uses `auto` with `strict: true` tools.
2. **Server-side refusal fallback is on**: `betas=["server-side-fallback-2026-07-01"]` and
   `fallbacks="default"`, on every Claude call. As a result the code uses `client.beta.messages`.
3. **Fixtures moved from `tests/fixtures/web/` to `fixtures/web/`.** The app's offline mode serves them, not
   just the tests. They are placeholder pages written for this project and can be swapped without code
   changes. `standin.json` holds the scripted offline plan and the deliberately planted wrong claim.
4. **Extra database columns beyond the plan's schema**, for example `runs.pipeline`, `sources.duplicate_of`,
   `claims.original_text` and `claim_checks.action`. The ledger, the dedupe and the baseline comparison needed
   them.
5. **A fourth scripted sub-question in the offline plan**, so the offline run reads the page with the injection
   sentence and the gate visibly rejects it.
6. **Export is Markdown only.** PDF was a SHOULD and was skipped.
7. **The UI renders Markdown with a small renderer of its own** (headings, bullets, tables, bold, citation
   chips) instead of adding a dependency. Its ceiling is noted in the code.
8. **The offline verifier is lexical.** Figures in the claim must appear in the quote, then term coverage
   decides: 0.75 or more is supported, 0.5 or more is partial. It never answers "contradicted", and it falls
   short of the 90% clear-case target (86.7%). The P6 target is about the real verifier, which could not be run.

## What failed or was simplified along the way

- Using Jaccard similarity for near-duplicates missed the syndicated copy, which has extra wrapper text.
  Containment of 0.8 or more catches it.
- Sub-question attribution of evidence was first-come, which made conflicts depend on timing. Evidence is now
  deduplicated per (source, span, sub-question), and identical spans share one citation block. Offline runs are
  byte-for-byte deterministic, and a test checks it.
- A conflict's topic text could contain figures, so the uncited-sentence pass deleted the conflict's lead-in.
  Topics are now built from non-numeric terms.
- The deterministic quote picker took a dateline ("Posted 1 July 2026 ...") and a page description ("This page
  lists ...") as findings. It now skips both by pattern. The Claude gatherer chooses its own quotes.
- The "What could not be established" section repeated internal tool errors to the model, such as "search
  budget exhausted; call finish". Now gathering keeps its internal stop reason in the trace only (the
  `subquestion_done` event). The report gets one plain sentence per sub-question built from the facts: no
  evidence, or a single source, and why (search budget used up, time or cost limit, the model failed or
  declined). The gatherer prompt asks the model to write its own gaps for the reader.
- A conflict that was re-checked after the follow-up round appeared twice in the live feed. Each conflict event
  now carries a `key` (its source pair) and an `update` flag. The UI keeps only the latest entry per key, which
  is tested with Node's built-in test runner.
- Known ceilings are marked with `ponytail:` comments in the code:
  - heuristic source tagging;
  - the pattern list of non-claims in the quote picker;
  - "factual = contains a number" in the uncited pass;
  - the DNS-rebinding window in the SSRF guard;
  - the small Markdown renderer.
