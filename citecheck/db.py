"""SQLite schema + tiny helpers. One short-lived connection per call (WAL mode)."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from .config import S

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, question TEXT, depth TEXT, pipeline TEXT, status TEXT,
  plan_json TEXT, budget_json TEXT, spent_json TEXT, mode_json TEXT, started_at TEXT, finished_at TEXT,
  model TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, run_id INTEGER, seq INTEGER, type TEXT,
  payload_json TEXT, at TEXT, UNIQUE(run_id, seq));
CREATE TABLE IF NOT EXISTS subquestions(id INTEGER PRIMARY KEY, run_id INTEGER, idx INTEGER, text TEXT,
  queries_json TEXT, status TEXT, summary TEXT, gaps TEXT);
CREATE TABLE IF NOT EXISTS searches(id INTEGER PRIMARY KEY, run_id INTEGER, subq_id INTEGER, query TEXT,
  provider TEXT, results_json TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, run_id INTEGER, url TEXT, canonical_url TEXT,
  domain TEXT, title TEXT, published_at TEXT, fetched_at TEXT, content_hash TEXT, text TEXT, source_type TEXT,
  interested_party INTEGER, fetch_status TEXT, error TEXT, duplicate_of INTEGER);
CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY, run_id INTEGER, source_id INTEGER, subq_id INTEGER,
  quote TEXT, char_start INTEGER, char_end INTEGER, why_relevant TEXT, stance TEXT);
CREATE TABLE IF NOT EXISTS conflicts(id INTEGER PRIMARY KEY, run_id INTEGER, subq_id INTEGER, topic TEXT,
  kind TEXT, sides_json TEXT, explanation TEXT, resolved INTEGER DEFAULT 0, followup TEXT);
CREATE TABLE IF NOT EXISTS claims(id INTEGER PRIMARY KEY, run_id INTEGER, idx INTEGER, section TEXT, text TEXT,
  original_text TEXT, sentence TEXT, evidence_ids_json TEXT, status TEXT, repair_action TEXT);
CREATE TABLE IF NOT EXISTS claim_checks(id INTEGER PRIMARY KEY, claim_id INTEGER, evidence_ids_json TEXT,
  verdict TEXT, uncovered_part TEXT, reason TEXT, round INTEGER, action TEXT, verifier_model TEXT,
  prompt_version TEXT);
CREATE TABLE IF NOT EXISTS reports(run_id INTEGER, version INTEGER, markdown TEXT, blocks_json TEXT,
  created_at TEXT, PRIMARY KEY(run_id, version));
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    con = sqlite3.connect(S.db_path, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init() -> None:
    S.db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect()) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        con.commit()


def query(sql: str, params=()) -> list[dict]:
    with closing(_connect()) as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def one(sql: str, params=()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params=()) -> int:
    with closing(_connect()) as con:
        cur = con.execute(sql, params)
        con.commit()
        return cur.lastrowid


def insert(table: str, **cols) -> int:
    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    return execute(f"INSERT INTO {table}({names}) VALUES({marks})", tuple(cols.values()))


def update(table: str, row_id: int, **cols) -> None:
    sets = ", ".join(f"{k}=?" for k in cols)
    execute(f"UPDATE {table} SET {sets} WHERE id=?", (*cols.values(), row_id))


def add_event(run_id: int, type_: str, payload: dict) -> None:
    execute(
        "INSERT INTO events(run_id, seq, type, payload_json, at) "
        "SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM events WHERE run_id=?",
        (run_id, type_, json.dumps(payload), now(), run_id),
    )


def events_after(run_id: int, seq: int) -> list[dict]:
    rows = query("SELECT seq, type, payload_json, at FROM events WHERE run_id=? AND seq>? ORDER BY seq", (run_id, seq))
    return [{"seq": r["seq"], "type": r["type"], "at": r["at"], "payload": json.loads(r["payload_json"])} for r in rows]
