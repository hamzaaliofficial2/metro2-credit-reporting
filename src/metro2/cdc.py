"""Two ways to get changes out of the servicing database.

``LogCDC``: log-based. A logical replication slot with the built-in ``pgoutput`` plugin, read
over the streaming replication protocol (psycopg2) and decoded here (protocol v1: Begin, Relation,
Insert, Update, Delete, Truncate, Commit). Every committed row change arrives once, in commit order,
including hard deletes and updates made with triggers disabled. The business day of a change is
taken from the ``sim_clock`` row the servicer writes first in each transaction.

``PollingCDC``: query-based. ``SELECT * WHERE updated_at >= last high-water mark`` per table,
the way most furnishers' nightly extracts work. Cheap and simple; blind to deletes, to writes
that bypass the ``updated_at`` trigger, and to intermediate states between polls.

Both emit the same change-event shape, so the history and file builders downstream are shared:
``{table, op (I/U/D/S for snapshot), key, row (dict | None), business_day, lsn, seq}``.
"""

from __future__ import annotations

import select
import struct
import time
from dataclasses import dataclass, field
from datetime import date

import pandas as pd
import psycopg
import psycopg2
import psycopg2.extras

from .servicer import DSN

SLOT = "metro2_slot"
PUBLICATION = "metro2_pub"
KEYS = {"borrowers": "borrower_id", "loans": "loan_id", "payments": "payment_id", "disputes": "dispute_id"}
TABLES = tuple(KEYS)

_DATE_COLS = {"dob", "updated_at", "opened_date", "dofd", "chargeoff_date", "closed_date", "paid_date",
              "received_date", "due_date", "resolved_date", "business_day"}
_NUM_COLS = {"original_amount", "credit_limit", "scheduled_payment", "balance", "past_due", "chargeoff_amount", "amount"}
_INT_COLS = {"borrower_id", "loan_id", "payment_id", "dispute_id", "term_months", "days_past_due", "bankruptcy_chapter", "id"}


def _cast(col: str, v: str | None):
    if v is None:
        return None
    if col in _DATE_COLS:
        return date.fromisoformat(v)
    if col in _NUM_COLS:
        return float(v)
    if col in _INT_COLS:
        return int(v)
    if col == "forbearance":
        return v == "t"
    return v


class PgOutputDecoder:
    """Decoder for pgoutput protocol version 1 messages (text-format tuple data)."""

    def __init__(self) -> None:
        self.relations: dict[int, tuple[str, list[str]]] = {}

    @staticmethod
    def _string(buf: bytes, i: int) -> tuple[str, int]:
        j = buf.index(b"\0", i)
        return buf[i:j].decode(), j + 1

    def _tuple(self, buf: bytes, i: int, cols: list[str]) -> tuple[dict, int]:
        (n,) = struct.unpack_from("!H", buf, i)
        i += 2
        row: dict = {}
        for k in range(n):
            kind = buf[i:i + 1]
            i += 1
            if kind == b"n":
                row[cols[k]] = None
            elif kind == b"u":                      # unchanged TOAST: not used by this schema
                row[cols[k]] = ...
            else:                                   # b"t" text (b"b" binary is not requested)
                (ln,) = struct.unpack_from("!I", buf, i)
                i += 4
                row[cols[k]] = _cast(cols[k], buf[i:i + ln].decode())
                i += ln
        return row, i

    def decode(self, buf: bytes) -> tuple[str, dict]:
        tag = buf[:1]
        if tag == b"B":
            final_lsn, ts, xid = struct.unpack_from("!QqI", buf, 1)
            return "begin", {"final_lsn": final_lsn, "xid": xid}
        if tag == b"C":
            _, commit_lsn, end_lsn, ts = struct.unpack_from("!BQQq", buf, 1)
            return "commit", {"commit_lsn": commit_lsn, "end_lsn": end_lsn}
        if tag == b"R":
            (rel,) = struct.unpack_from("!I", buf, 1)
            ns, i = self._string(buf, 5)
            name, i = self._string(buf, i)
            i += 1                                  # replica identity setting
            (ncol,) = struct.unpack_from("!H", buf, i)
            i += 2
            cols = []
            for _ in range(ncol):
                i += 1                              # flags
                c, i = self._string(buf, i)
                cols.append(c)
                i += 8                              # type oid + typmod
            self.relations[rel] = (name, cols)
            return "relation", {"table": name}
        if tag in (b"I", b"U", b"D"):
            (rel,) = struct.unpack_from("!I", buf, 1)
            table, cols = self.relations[rel]
            i = 5
            old = None
            if tag == b"I":
                i += 1                              # 'N'
                new, i = self._tuple(buf, i, cols)
                return "change", {"table": table, "op": "I", "row": new}
            if buf[i:i + 1] in (b"K", b"O"):         # old key / old full row (REPLICA IDENTITY FULL)
                old, i = self._tuple(buf, i + 1, cols)
            if tag == b"D":
                return "change", {"table": table, "op": "D", "row": old}
            new, i = self._tuple(buf, i + 1, cols)  # 'N'
            if old is not None:                     # unchanged-TOAST markers take the old value
                new = {c: (old[c] if v is ... else v) for c, v in new.items()}
            return "change", {"table": table, "op": "U", "row": new, "old": old}
        if tag == b"T":
            return "truncate", {}
        return "other", {"tag": tag.decode(errors="replace")}


@dataclass
class LogCDC:
    dsn: str = DSN
    slot: str = SLOT
    events: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=lambda: {"messages": 0, "transactions": 0, "changes": 0, "bytes": 0,
                                                 "decode_seconds": 0.0, "replayed_transactions_skipped": 0,
                                                 "reconnects": 0})

    def create_slot(self) -> str:
        with psycopg.connect(self.dsn, autocommit=True) as c:
            if not c.execute("SELECT 1 FROM pg_replication_slots WHERE slot_name = %s", (self.slot,)).fetchone():
                c.execute("SELECT pg_create_logical_replication_slot(%s, 'pgoutput')", (self.slot,))
            return str(c.execute("SELECT confirmed_flush_lsn FROM pg_replication_slots WHERE slot_name = %s",
                                 (self.slot,)).fetchone()[0])

    def __post_init__(self) -> None:
        self._conn = None
        self._cur = None
        self._dec = PgOutputDecoder()
        self._day: date | None = None
        self._txn: list[dict] = []
        self._seq = 0
        self.last_commit_lsn = 0          # highest commit applied: the slot is at-least-once after a crash

    def _open(self) -> None:
        self._conn = psycopg2.connect(self.dsn, connection_factory=psycopg2.extras.LogicalReplicationConnection)
        self._cur = self._conn.cursor()
        self._cur.start_replication(slot_name=self.slot, decode=False,
                                    options={"proto_version": "1", "publication_names": PUBLICATION})

    def current_lsn(self) -> int:
        with psycopg.connect(self.dsn, autocommit=True) as c:
            return int(c.execute("SELECT pg_current_wal_lsn() - '0/0'::pg_lsn").fetchone()[0])

    def drain(self, until_lsn: int | None = None, idle_timeout: float = 2.0, stop_after_txns: int | None = None) -> int:
        """Consume committed transactions up to ``until_lsn`` (default: the server's current LSN).

        ``stop_after_txns`` stops early (used with ``crash()`` to simulate a consumer dying mid-stream).
        """
        if self._cur is None:
            self._open()
        txns = 0
        target = self.current_lsn() if until_lsn is None else until_lsn
        n0 = len(self.events)
        last_end = 0
        idle = 0
        while True:
            msg = self._cur.read_message()
            if msg is None:
                # the server's WAL position (from keepalives) passes the target once every
                # transaction before it has been sent; WAL from other activity has no messages
                if not self._txn and (last_end >= target or self._cur.wal_end >= target):
                    break
                self._cur.send_feedback(reply=True)          # ask for a keepalive (updates wal_end)
                r, _, _ = select.select([self._cur], [], [], idle_timeout)
                idle = 0 if r else idle + 1
                if idle > 10:
                    raise TimeoutError(f"replication stalled below target LSN {target}")
                continue
            t0 = time.perf_counter()
            kind, d = self._dec.decode(msg.payload)
            self.stats["messages"] += 1
            self.stats["bytes"] += len(msg.payload)
            if kind == "change":
                if d["table"] == "sim_clock":
                    self._day = d["row"]["business_day"]
                elif d["table"] in KEYS:
                    self._txn.append(d)
            elif kind == "commit" and d["commit_lsn"] <= self.last_commit_lsn:
                self.stats["replayed_transactions_skipped"] += 1    # already applied before a crash
                self.stats["replayed_changes_skipped"] = self.stats.get("replayed_changes_skipped", 0) + len(self._txn)
                self._txn = []
                last_end = d["end_lsn"]
            elif kind == "commit":
                for ch in self._txn:
                    row = ch["row"]
                    self._seq += 1
                    self.events.append({"table": ch["table"], "op": ch["op"], "key": row[KEYS[ch["table"]]],
                                        "row": None if ch["op"] == "D" else row, "business_day": self._day,
                                        "lsn": d["commit_lsn"], "seq": self._seq})
                self.stats["changes"] += len(self._txn)
                self.stats["transactions"] += 1
                self._txn = []
                last_end = d["end_lsn"]
                self.last_commit_lsn = d["commit_lsn"]
                self._cur.send_feedback(flush_lsn=d["end_lsn"])
                txns += 1
                if stop_after_txns is not None and txns >= stop_after_txns:
                    break
            self.stats["decode_seconds"] += time.perf_counter() - t0
        if last_end and stop_after_txns is None:
            self._cur.send_feedback(flush_lsn=last_end, force=True)   # lets the server recycle that WAL
        return len(self.events) - n0

    def slot_lag_bytes(self) -> int:
        with psycopg.connect(self.dsn, autocommit=True) as c:
            r = c.execute("SELECT pg_current_wal_lsn() - confirmed_flush_lsn FROM pg_replication_slots WHERE slot_name = %s",
                          (self.slot,)).fetchone()
            return int(r[0]) if r else -1

    def crash(self) -> None:
        """Drop the connection without flushing feedback, the way a killed consumer would."""
        if self._conn is not None:
            self._conn.close()
        self._conn = self._cur = None
        self._txn = []
        self._dec = PgOutputDecoder()
        self.stats["reconnects"] += 1

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = self._cur = None


@dataclass
class PollingCDC:
    """Nightly-extract style: rows whose ``updated_at`` is on or after the last high-water mark."""

    dsn: str = DSN
    events: list[dict] = field(default_factory=list)
    hwm: date | None = None
    stats: dict = field(default_factory=lambda: {"polls": 0, "rows": 0, "seconds": 0.0})

    def poll(self, business_day: date) -> int:
        t0 = time.perf_counter()
        n0 = len(self.events)
        with psycopg.connect(self.dsn) as c:
            for table, key in KEYS.items():
                if self.hwm is None:
                    cur = c.execute(f"SELECT * FROM {table}")
                else:   # inclusive: a row touched later on the hwm day must not be missed
                    cur = c.execute(f"SELECT * FROM {table} WHERE updated_at >= %s", (self.hwm,))
                cols = [d.name for d in cur.description]
                for rec in cur.fetchall():
                    row = {c_: (float(v) if c_ in _NUM_COLS and v is not None else v) for c_, v in zip(cols, rec, strict=True)}
                    self.events.append({"table": table, "op": "S", "key": row[key], "row": row,
                                        "business_day": business_day, "lsn": None, "seq": len(self.events) + 1})
        self.hwm = business_day
        self.stats["polls"] += 1
        self.stats["rows"] += len(self.events) - n0
        self.stats["seconds"] += time.perf_counter() - t0
        return len(self.events) - n0


def snapshot(dsn: str = DSN) -> dict[str, pd.DataFrame]:
    """The source tables as they are right now (the ground truth at a month end)."""
    out = {}
    with psycopg.connect(dsn) as c:
        for table in TABLES:
            cur = c.execute(f"SELECT * FROM {table}")
            df = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
            for col in df.columns:
                if col in _NUM_COLS:
                    df[col] = df[col].astype(float)
            out[table] = df
    return out
