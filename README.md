<div align="center">

# citecheck

**A research assistant that examines its own citations and shows where the sources disagree.**

[![ci](https://github.com/JavorMin/citecheck/actions/workflows/ci.yml/badge.svg)](https://github.com/JavorMin/citecheck/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-1D4E89)
![React 19](https://img.shields.io/badge/React-19-1D4E89)
![License MIT](https://img.shields.io/badge/license-MIT-5B6472)

![The citecheck run window: live steps, the report with citations, and the ledger with one corrected claim](docs/screenshot.jpg)

</div>

> [!IMPORTANT]
> **This build operates in offline mode.** Local programs replace Claude, and a set of saved demo pages replaces the web.
> The evidence gate, the claim ledger, the repair cycle and the conflict list are real.
> The adapters for Claude and Tavily are complete, but their tests use simulated services. They did not call the live services.

## Contents

1. [Purpose](#1-purpose)
2. [How the pipeline operates](#2-how-the-pipeline-operates)
3. [Test results](#3-test-results)
4. [Start the system](#4-start-the-system)
5. [Use the system](#5-use-the-system)
6. [Connect the live services](#6-connect-the-live-services)
7. [Do the tests](#7-do-the-tests)
8. [API](#8-api)
9. [Safety](#9-safety)
10. [Limits](#10-limits)
11. [Files and documents](#11-files-and-documents)

## 1. Purpose

A model can write a report with citations that look correct. But the source does not always say the same thing.

citecheck examines each claim and shows the result:

- Each quote must be in the saved page, word for word.
- A separate step compares each claim with its quotes.
- The system corrects or removes a claim that has no support.
- The report shows the sources that disagree and the possible cause.

## 2. How the pipeline operates

![Pipeline diagram: an agent collects exact quotes. A gate rejects quotes that are not in the saved page. A separate step examines each claim, and code corrects or removes the failed claims.](docs/architecture.svg)

| Step | File | Function |
|---|---|---|
| 1. Plan | `citecheck/plan.py` | Divides the question into 3 to 6 parts, each with its search words. |
| 2. Gather | `citecheck/gather.py` | One agent for each part searches, reads pages and saves quotes. The agents operate at the same time. |
| 3. Evidence gate | `citecheck/tools.py` | Rejects a quote that is not in the saved page. |
| 4. Remove copies | `citecheck/run.py` | Joins pages with almost the same text. Gives each source a type. |
| 5. Compare | `citecheck/compare.py` | Finds conflicts. A direct contradiction starts one more search round. |
| 6. Write | `citecheck/write.py` | Writes the report from the saved quotes only. |
| 7. Verify | `citecheck/verify.py` | Compares each claim with its quotes. Gives one of four results. |
| 8. Repair | `citecheck/repair.py` | Finds a better quote, writes the claim again, or removes it. Then it verifies again, two times maximum. |

The four results are: supported, partially supported, not supported, and contradicted.

Only step 2 lets the model select the next action. Code controls the sequence of all other steps. Code also limits the searches, the pages, the time and the cost:

| Depth | Searches | Pages | Time |
|---|---|---|---|
| Quick | 8 | 10 | 3 minutes |
| Standard | 16 | 24 | 6 minutes |
| Deep | 30 | 45 | 12 minutes |

## 3. Test results

Date of the test: 2026-12-13. The test used a clean copy of this repository and the offline mode.

| Check | Result |
|---|---|
| Automatic tests | 100 of 100 pass |
| Claims in the demo report | 17 |
| Claims with support before the repair | 94% |
| Claims with support after the repair | 100% |
| Planted error ("500 million", the page says "50 million") | Found and corrected |
| Sentence with no citation | Found and removed |
| Planted conflicts | 2 of 2 found |
| Page that gives instructions to the model | The evidence gate rejected the sentence |
| Verifier compared with 40 labels, clear cases | **87%. The target is 90%. This target is not met.** |
| Browser check | Report, ledger, conflicts and saved page operate correctly |

### The full pipeline compared with a simple pipeline

The simple pipeline does 5 searches, reads 5 pages and selects quotes. It has no plan, no comparison and no repair.

| Measurement | Simple | Full |
|---|---|---|
| Different websites | 4 | 6 |
| Conflicts found | 0 of 2 | 2 of 2 |
| Necessary facts in the report | 2 of 3 | 3 of 3 |
| Sentences with a citation | 67% | 73% |

> [!CAUTION]
> The offline verifier compares words and numbers. It does not understand a negative sentence. Do not use its results for real decisions.

## 4. Start the system

You must have [uv](https://docs.astral.sh/uv/) and Node 22.18 or a later version. Keys are not necessary.

1. Copy the repository.

   ```bash
   git clone https://github.com/JavorMin/citecheck.git
   cd citecheck
   ```

2. Install the Python packages.

   ```bash
   uv sync
   ```

3. Build the user interface.

   ```bash
   npm --prefix web ci
   npm --prefix web run build
   ```

4. Start the server.

   ```bash
   uv run uvicorn citecheck.main:app --port 8104
   ```

5. Open <http://127.0.0.1:8104> in a browser.

## 5. Use the system

1. Click **Research**. The left panel shows each step immediately.
2. Read the report in the center panel.
3. Put the pointer on a citation. A small window shows the quote and its result.
4. Click the citation. The saved page opens with the quote in a highlight.
5. Open **Ledger**. The first claim changed from "Not supported" to "Supported".
6. Open **Conflicts** to see the sources that disagree.
7. Click **Export** to get the report as a Markdown file.

## 6. Connect the live services

> [!CAUTION]
> Live runs cost money. `MAX_RUN_COST_USD` stops the search at the cost limit. The initial value is 1.50.

1. Copy `.env.example` to `.env`.
2. Write your Claude key in `ANTHROPIC_API_KEY`.
3. Write your Tavily key in `SEARCH_API_KEY`.
4. Start the server again.

You can connect one service without the other. If one service is local, the run keeps the offline mark.

## 7. Do the tests

| Task | Command |
|---|---|
| Do all automatic tests | `uv run pytest` |
| Do the user interface test | `npm --prefix web test` |
| Measure the verifier and the two pipelines | `uv run python eval/run_eval.py` |
| Measure the 17 live questions (two keys are necessary) | `uv run python eval/run_eval.py --live` |

## 8. API

| Method | Path | Function |
|---|---|---|
| POST | `/api/runs` | Starts a run. The body is `{"question": "...", "depth": "quick"}`. |
| GET | `/api/runs/{id}/events` | Sends the steps as a stream of events (SSE). |
| GET | `/api/runs/{id}/report` | Gives the report, the claims, the conflicts and the totals. |
| GET | `/api/runs/{id}/sources` | Gives the sources. |
| GET | `/api/sources/{id}/snapshot?evidence_id=` | Gives the saved page. |
| GET | `/api/runs/{id}/export.md` | Gives the report as Markdown. |
| POST | `/api/runs/{id}/cancel` | Stops a run. |
| GET | `/api/runs`, `/health` | Gives the list of runs and the mode. |

## 9. Safety

- The system does not open private network addresses. This is the SSRF protection.
- The text of a web page is data. The system does not obey instructions in a page.
- The system rejects a repeated search. A page that was read before comes from the local copy.
- The agent stops after two rounds with no new evidence.

## 10. Limits

- **The live services have no real test.** No real search and no model call went through this system.
- The offline report is a list of quotes. It does not show the quality of the text that Claude writes.
- The demo pages and the 40 labels are synthetic.
- The source type comes from the web address. It can be incorrect.
- The check for sentences with no citation examines only sentences that contain a number.
- The SSRF protection finds the address and then connects. A DNS change between these two steps is a risk.
- There is no limit for each visitor. Do not put the system on a public address.

## 11. Files and documents

```text
citecheck/   plan, gather, tools, compare, write, verify, repair, server
fixtures/    demo pages
eval/        40 labelled pairs, 17 questions, evaluation program
web/         React user interface
tests/       automatic tests
docs/        diagram, screenshot, presentation
```

- [Presentation (PDF)](docs/presentation.pdf): a short description of the project with pictures.
- [DECISIONS.md](DECISIONS.md): each technical decision, the options and the data.

**Language:** This file follows the writing rules of ASD-STE100 Simplified Technical English. It has no formal STE certification.

**License:** [MIT](LICENSE).
