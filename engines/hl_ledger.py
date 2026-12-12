#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hl_ledger.py — Unified SQLite WAL Transactional Ledger for Hyperliquid Paper Engines.

Guarantees atomic consistency between account state and trade event stream:
- Single SQLite transaction writes both ledger_states and idempotent ledger_events (UNIQUE event_id).
- After commit, atomically materializes state_<code>.json and trades_<code>.jsonl for okx-sjc dashboard.
- If filesystem projection fails, SQLite remains the intact source of truth and auto-heals on next commit/load.
- Transparently bootstraps existing legacy JSON/JSONL files into SQLite on first load.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import time

DEFAULT_DB_NAME = "hl_ledger.db"


@contextlib.contextmanager
def risk_allocation_lock(base_dir):
    """
    Cross-process exclusive lock serializing cross-account exposure check -> ledger commit
    across hl-paper-copy and hl-resonance-copy so two engines cannot concurrently breach
    the shared cross-account same-(coin, side) 2.5% SL-risk / 35% notional limits.
    """
    os.makedirs(base_dir, exist_ok=True)
    lock_path = os.path.join(base_dir, ".hl_risk_alloc.lock")
    f = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def _connect(base_dir):
    db_path = os.path.join(base_dir, DEFAULT_DB_NAME)
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_states (
            code TEXT PRIMARY KEY,
            state_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_events (
            event_id TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            seq INTEGER NOT NULL,
            payload_json TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_events_code_seq ON ledger_events(code, seq)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS pending_retirements (code TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
    conn.commit()
    return conn


def pending_retirements(base_dir):
    with contextlib.closing(_connect(base_dir)) as conn:
        return [(k, json.loads(v)) for k, v in conn.execute("SELECT code,receipt FROM pending_retirements")]


def finish_retirement(base_dir, code):
    with contextlib.closing(_connect(base_dir)) as conn, conn:
        conn.execute("DELETE FROM pending_retirements WHERE code=?", (code,))


def make_event_id(code, ev):
    if ev.get("event_id"):
        return str(ev["event_id"])
    raw = "|".join([
        str(code),
        str(ev.get("event", "")),
        str(ev.get("sub_id", "")),
        str(ev.get("closed_at") or ev.get("opened_at") or ""),
        str(ev.get("reason") or ""),
        str(ev.get("entry_px") or ""),
        str(ev.get("close_px") or ""),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def atomic_write_text(path, text):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def load_state(base_dir, code, legacy_state_path=None, legacy_trades_path=None):
    """Load state from SQLite; if absent, transparently import legacy JSON + JSONL into SQLite."""
    conn = _connect(base_dir)
    try:
        row = conn.execute(
            "SELECT state_json FROM ledger_states WHERE code = ?", (code,)
        ).fetchone()
        if row:
            return json.loads(row[0])

        # First-time bootstrap from existing legacy disk files if present
        if legacy_state_path and os.path.exists(legacy_state_path):
            try:
                with open(legacy_state_path, "r", encoding="utf-8") as f:
                    legacy_st = json.load(f)
            except Exception:
                legacy_st = None
            if isinstance(legacy_st, dict) and legacy_st.get("leader_code") == code:
                legacy_events = []
                if legacy_trades_path and os.path.exists(legacy_trades_path):
                    try:
                        with open(legacy_trades_path, "r", encoding="utf-8") as tf:
                            for ln in tf:
                                ln = ln.strip()
                                if ln:
                                    try:
                                        legacy_events.append(json.loads(ln))
                                    except Exception:
                                        pass
                    except Exception:
                        pass
                now = time.time()
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO ledger_states(code, state_json, updated_at) VALUES (?, ?, ?)",
                        (code, json.dumps(legacy_st, ensure_ascii=False), now),
                    )
                    for idx, ev in enumerate(legacy_events, 1):
                        eid = make_event_id(code, ev)
                        ev_copy = dict(ev)
                        ev_copy["event_id"] = eid
                        conn.execute(
                            "INSERT OR IGNORE INTO ledger_events(event_id, code, seq, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                            (eid, code, idx, json.dumps(ev_copy, ensure_ascii=False), now),
                        )
                return legacy_st
        return None
    finally:
        conn.close()


def load_all_states(base_dir):
    """Return {code: state_dict} for all accounts stored in SQLite (used for orphan position protection)."""
    conn = _connect(base_dir)
    try:
        rows = conn.execute("SELECT code, state_json FROM ledger_states").fetchall()
        out = {}
        for code, sj in rows:
            try:
                out[code] = json.loads(sj)
            except Exception:
                pass
        return out
    finally:
        conn.close()


def load_events(base_dir, code):
    conn = _connect(base_dir)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM ledger_events WHERE code = ? ORDER BY seq ASC",
            (code,),
        ).fetchall()
        return [json.loads(r[0]) for r in rows]
    finally:
        conn.close()


def project_to_files(base_dir, code, state_path, trades_path):
    """Materialize SQLite truth to dashboard-compatible JSON + JSONL atomically."""
    conn = _connect(base_dir)
    try:
        srow = conn.execute(
            "SELECT state_json FROM ledger_states WHERE code = ?", (code,)
        ).fetchone()
        erows = conn.execute(
            "SELECT payload_json FROM ledger_events WHERE code = ? ORDER BY seq ASC",
            (code,),
        ).fetchall()
    finally:
        conn.close()

    if srow and state_path:
        st_obj = json.loads(srow[0])
        atomic_write_text(state_path, json.dumps(st_obj, ensure_ascii=False, indent=2))
    if trades_path and erows:
        atomic_write_text(trades_path, "\n".join(r[0] for r in erows) + "\n")


def commit_ledger(base_dir, code, state, new_events=None, state_path=None, trades_path=None, retirement=None):
    """
    Atomically commit state + any new events in a single SQLite transaction,
    then materialize JSON/JSONL projections for dashboard readability.
    Returns True if SQLite commit succeeded. Projection errors are logged/raised separately
    without compromising SQLite atomicity.
    """
    new_events = list(new_events or [])
    now = time.time()
    conn = _connect(base_dir)
    try:
        with conn:
            if retirement is not None:
                conn.execute("INSERT INTO pending_retirements(code,receipt) VALUES(?,?)",
                             (code, json.dumps(retirement, allow_nan=False)))
            cur_max = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM ledger_events WHERE code = ?", (code,)
            ).fetchone()[0]
            seq = int(cur_max)
            for ev in new_events:
                eid = make_event_id(code, ev)
                ev_copy = dict(ev)
                ev_copy["event_id"] = eid
                seq += 1
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_events(event_id, code, seq, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (eid, code, seq, json.dumps(ev_copy, ensure_ascii=False), now),
                )
            conn.execute(
                "INSERT OR REPLACE INTO ledger_states(code, state_json, updated_at) VALUES (?, ?, ?)",
                (code, json.dumps(state, ensure_ascii=False), now),
            )
    finally:
        conn.close()

    # Materialize projections (best-effort; SQLite transaction is already durable & atomic)
    if state_path or trades_path:
        try:
            project_to_files(base_dir, code, state_path, trades_path)
        except Exception as e:
            print(f"[hl_ledger] projection warning for {code} (SQLite commit intact): {e}", flush=True)
    return True
