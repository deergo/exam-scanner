"""
db.py — SQLite persistence for Exam Scanner.

Tables:
  candidates      — saved candidate list rows
  candidates_meta — one row: source filename + import timestamp
  processed       — history of every processed script (one row per student)
  settings        — key/value pairs for saved UI preferences
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

# DB lives next to app.py so it is not lost between server restarts
_DB_PATH = Path(__file__).parent.parent / 'examscanner.db'


def get_db_path() -> Path:
    return _DB_PATH


@contextmanager
def _conn():
    con = sqlite3.connect(str(_DB_PATH))
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db() -> None:
    """Create tables if they don't exist yet. Safe to call on every startup."""
    with _conn() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS candidates_meta (
                id              INTEGER PRIMARY KEY,
                source_filename TEXT,
                imported_at     TEXT,
                row_count       INTEGER
            );

            CREATE TABLE IF NOT EXISTS candidates (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                candidate_number TEXT,
                school_code      TEXT,
                surname          TEXT,
                forename         TEXT,
                full_name        TEXT,
                uci              TEXT,
                form             TEXT,
                year_group       TEXT,
                gender           TEXT,
                dob              TEXT,
                email            TEXT
            );

            CREATE TABLE IF NOT EXISTS processed (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                processed_at     TEXT NOT NULL,
                job_id           TEXT,
                pdf_filename     TEXT,
                student_index    INTEGER,
                detected_name    TEXT,
                matched_name     TEXT,
                candidate_number TEXT,
                school_code      TEXT,
                surname          TEXT,
                forename         TEXT,
                output_filename  TEXT,
                status           TEXT,
                match_confidence REAL,
                start_page       INTEGER,
                end_page         INTEGER
            );

            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
        """)


# ── Candidates ────────────────────────────────────────────────────────────────

def save_candidates(candidates: list, source_filename: str) -> None:
    """Replace all saved candidates with a new list."""
    with _conn() as con:
        con.execute('DELETE FROM candidates')
        con.execute('DELETE FROM candidates_meta')
        for c in candidates:
            con.execute(
                """INSERT INTO candidates
                   (candidate_number, school_code, surname, forename,
                    full_name, uci, form, year_group, gender, dob, email)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    c.get('candidate_number', ''),
                    c.get('school_code', ''),
                    c.get('surname', ''),
                    c.get('forename', ''),
                    c.get('full_name', ''),
                    c.get('uci', ''),
                    c.get('form', ''),
                    c.get('year_group', ''),
                    c.get('gender', ''),
                    c.get('dob', ''),
                    c.get('email', ''),
                ),
            )
        con.execute(
            'INSERT INTO candidates_meta (source_filename, imported_at, row_count) VALUES (?,?,?)',
            (source_filename, datetime.utcnow().isoformat(), len(candidates)),
        )


def load_saved_candidates() -> tuple[list, dict | None]:
    """Return (candidates_list, meta_dict) from the DB, or ([], None) if empty."""
    from core.candidate_loader import normalise_name
    with _conn() as con:
        meta_row = con.execute(
            'SELECT * FROM candidates_meta ORDER BY id DESC LIMIT 1'
        ).fetchone()
        if not meta_row:
            return [], None
        rows = con.execute('SELECT * FROM candidates ORDER BY id').fetchall()
        candidates = [dict(r) for r in rows]
        for c in candidates:
            c.pop('id', None)
            # Rebuild derived fields that the fuzzy matcher expects
            forename = c.get('forename', '') or ''
            surname  = c.get('surname',  '') or ''
            full_name     = c.get('full_name', '') or f'{forename} {surname}'.strip()
            reversed_name = f'{surname} {forename}'.strip()
            c['full_name']          = full_name
            c['reversed_name']      = reversed_name
            c['full_name_norm']     = normalise_name(full_name)
            c['reversed_name_norm'] = normalise_name(reversed_name)
        meta = dict(meta_row)
        return candidates, meta


def candidates_count() -> int:
    with _conn() as con:
        row = con.execute('SELECT COUNT(*) as n FROM candidates').fetchone()
        return row['n'] if row else 0


# ── Processed history ─────────────────────────────────────────────────────────

def save_processed_results(job_id: str, pdf_filename: str, matches: list) -> None:
    """Append match records to the processed history table."""
    now = datetime.utcnow().isoformat()
    with _conn() as con:
        for m in matches:
            con.execute(
                """INSERT INTO processed
                   (processed_at, job_id, pdf_filename, student_index,
                    detected_name, matched_name, candidate_number,
                    school_code, surname, forename,
                    output_filename, status, match_confidence,
                    start_page, end_page)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    now,
                    job_id,
                    pdf_filename,
                    m.get('student_index', ''),
                    m.get('detected_name', ''),
                    m.get('full_name', ''),
                    m.get('candidate_number', ''),
                    m.get('school_code', ''),
                    m.get('matched_surname', ''),
                    m.get('matched_forename', ''),
                    m.get('output_filename', ''),
                    m.get('status', ''),
                    m.get('match_confidence', 0.0),
                    m.get('start_page', ''),
                    m.get('end_page', ''),
                ),
            )


def get_processed_history(limit: int = 200) -> list:
    """Return most recent processed records, newest first."""
    with _conn() as con:
        rows = con.execute(
            'SELECT * FROM processed ORDER BY id DESC LIMIT ?', (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def clear_processed_history() -> None:
    with _conn() as con:
        con.execute('DELETE FROM processed')


# ── Settings ──────────────────────────────────────────────────────────────────

def get_setting(key: str, default: Any = None) -> Any:
    with _conn() as con:
        row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row['value'])
        except (json.JSONDecodeError, TypeError):
            return row['value']


def set_setting(key: str, value: Any) -> None:
    with _conn() as con:
        con.execute(
            'INSERT INTO settings(key,value) VALUES(?,?) '
            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
            (key, json.dumps(value)),
        )


def get_all_settings() -> dict:
    with _conn() as con:
        rows = con.execute('SELECT key, value FROM settings').fetchall()
        result = {}
        for r in rows:
            try:
                result[r['key']] = json.loads(r['value'])
            except (json.JSONDecodeError, TypeError):
                result[r['key']] = r['value']
        return result
