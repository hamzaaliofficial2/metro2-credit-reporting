"""Read API for credit-reporting operations (port 8620).

* ``GET /files``                                - monthly files produced, per source
* ``GET /files/{source}/{month}``               - header, trailer and status mix of one file
* ``GET /accounts/{loan_id}/reported``          - what was furnished for an account, month by month
* ``GET /accounts/{loan_id}/history?as_of=``    - the servicing record as it stood on a date (SCD2),
                                                  the first thing a dispute investigator asks for
* ``GET /quality``                              - rule findings and hold-backs from the last bench
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import duckdb
from fastapi import FastAPI, HTTPException, Query

from .fileformat import parse

FILES = Path(os.environ.get("METRO2_FILES", "data/files"))
HISTORY = Path(os.environ.get("METRO2_HISTORY", "data/history.duckdb"))
REPORT = Path(os.environ.get("METRO2_REPORT", "reports/bench.json"))
SOURCES = ("snapshot", "log_cdc", "polling")

app = FastAPI(title="metro2-credit-reporting", version="0.1.0")


def _file(source: str, month: str) -> Path:
    if source not in SOURCES:
        raise HTTPException(404, f"source must be one of {SOURCES}")
    try:
        date.fromisoformat(f"{month}-01")
    except ValueError as e:
        raise HTTPException(422, "month must be YYYY-MM") from e
    p = FILES / source / f"{month}.txt"
    if not p.exists():
        raise HTTPException(404, "no file for that month")
    return p


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "files": FILES.exists(), "history": HISTORY.exists()}


@app.get("/files")
def files() -> dict:
    return {s: sorted(p.stem for p in (FILES / s).glob("*.txt")) for s in SOURCES if (FILES / s).exists()}


@app.get("/files/{source}/{month}")
def file_summary(source: str, month: str) -> dict:
    df, meta = parse(_file(source, month))
    return {**meta, "status_mix": df["account_status"].value_counts().to_dict(),
            "disputed_xb": int((df["compliance_condition"] == "XB").sum()),
            "in_forbearance": int((df["special_comment"] == "CP").sum())}


@app.get("/accounts/{loan_id}/reported")
def reported(loan_id: int, source: str = Query("log_cdc")) -> dict:
    if source not in SOURCES:
        raise HTTPException(404, f"source must be one of {SOURCES}")
    out = []
    for p in sorted((FILES / source).glob("*.txt")):
        df, _ = parse(p)
        rec = df[df["loan_id"] == loan_id]
        if len(rec):
            cols = ["account_status", "payment_history", "current_balance", "amount_past_due", "date_first_delinquency",
                    "compliance_condition", "special_comment"]
            r = json.loads(rec[cols].to_json(orient="records", date_format="iso"))[0]
            out.append({"month": p.stem, **r})
    if not out:
        raise HTTPException(404, "account never reported")
    return {"loan_id": loan_id, "source": source, "months": out}


@app.get("/accounts/{loan_id}/history")
def history(loan_id: int, as_of: date | None = None) -> dict:
    if not HISTORY.exists():
        raise HTTPException(503, "history not built: run `metro2 bench`")
    with duckdb.connect(str(HISTORY), read_only=True) as con:
        q = ("SELECT * FROM log_cdc_loans_scd2 WHERE key = ? " +
             ("AND valid_from <= ? AND valid_to > ? " if as_of else "") + "ORDER BY seq")
        args = [loan_id] + ([as_of, as_of] if as_of else [])
        rows = con.execute(q, args).df()
    if rows.empty:
        raise HTTPException(404, "no history for that account" + (" on that date" if as_of else ""))
    cols = ["valid_from", "valid_to", "status", "balance", "past_due", "days_past_due", "dofd", "forbearance", "is_deleted", "lsn"]
    recs = json.loads(rows[cols].to_json(orient="records", date_format="iso"))
    return {"loan_id": loan_id, "as_of": as_of, "versions": recs}


@app.get("/quality")
def quality() -> dict:
    if not REPORT.exists():
        raise HTTPException(503, "no bench report")
    r = json.loads(REPORT.read_text())
    return {"rules": r["rules"], "gate": {k: v for k, v in r["gate"].items() if k != "by_month"},
            "file_vs_snapshot": r["file_vs_snapshot"]}
