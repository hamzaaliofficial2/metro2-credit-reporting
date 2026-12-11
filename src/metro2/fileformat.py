"""A Metro 2-style monthly furnishing file: build records from source state, write and parse fixed width.

The field set and code values follow the public descriptions of the Metro 2 base segment
(account status 11/71/78/80/82/83/84/97/13, a 24-month payment history profile, compliance
condition XB/XH, consumer information indicator for bankruptcy). The byte positions are this
project's own layout (``spec/layout.md``); the official CRRG layout is licensed by the CDIA and is
not reproduced here.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

FURNISHER_ID = "DEMOFURN01"

# name, length, kind: A = left-justified text, N = right-justified zero-filled integer, D = YYYYMMDD or zeros
BASE = [
    ("record_type", 1, "A"), ("activity_date", 8, "D"), ("account_number", 20, "A"), ("portfolio_type", 1, "A"),
    ("account_type", 2, "A"), ("date_opened", 8, "D"), ("credit_limit", 9, "N"), ("original_amount", 9, "N"),
    ("terms_duration", 3, "A"), ("scheduled_payment", 9, "N"), ("actual_payment", 9, "N"), ("account_status", 2, "A"),
    ("payment_history", 24, "A"), ("special_comment", 2, "A"), ("compliance_condition", 2, "A"),
    ("current_balance", 9, "N"), ("amount_past_due", 9, "N"), ("original_chargeoff", 9, "N"),
    ("date_first_delinquency", 8, "D"), ("date_closed", 8, "D"), ("date_last_payment", 8, "D"), ("ecoa", 1, "A"),
    ("consumer_info_indicator", 1, "A"), ("surname", 25, "A"), ("first_name", 20, "A"), ("ssn", 9, "A"),
    ("dob", 8, "D"), ("address", 32, "A"), ("city", 20, "A"), ("state", 2, "A"), ("zip", 5, "A"),
]
RECORD_LEN = sum(n for _, n, _ in BASE)
NUMERIC = [n for n, _, k in BASE if k == "N"]
DATES = [n for n, _, k in BASE if k == "D"]

PRODUCT = {"installment": ("I", "01"), "auto": ("I", "00"), "card": ("R", "18")}
DPD_STATUS = [(180, "84"), (150, "83"), (120, "82"), (90, "80"), (60, "78"), (30, "71")]
PROFILE_CHAR = {"11": "0", "13": "0", "71": "1", "78": "2", "80": "3", "82": "4", "83": "5", "84": "6", "97": "L"}
STATUS_RANK = {"11": 0, "13": 0, "71": 1, "78": 2, "80": 3, "82": 4, "83": 5, "84": 6, "97": 7}
FORBEARANCE_COMMENT = "CP"         # this layout's special comment for an account in a forbearance plan
BANKRUPTCY_CII = {7: "A", 13: "D"}  # chapter 7 / chapter 13 petition


def _status(row) -> str:
    if row.status == "paid_off" or row.status == "closed":
        return "13"
    if row.status == "charged_off":
        return "97"
    if row.status == "delinquent":
        for dpd, code in DPD_STATUS:
            if row.days_past_due >= dpd:
                return code
    return "11"


def build_month(state: dict[str, pd.DataFrame], month_end: date, prior: pd.DataFrame | None) -> pd.DataFrame:
    """One base record per reportable account, from the source as of ``month_end``.

    ``prior`` is this source's previous file (for the payment history profile and to stop
    reporting accounts already reported paid). Returns a frame with ``loan_id`` plus BASE fields.
    """
    loans = state["loans"]
    loans = loans[loans["opened_date"] <= month_end].copy()
    if prior is not None and len(prior):
        done = set(prior.loc[prior["account_status"] == "13", "loan_id"])
        loans = loans[~loans["loan_id"].isin(done)]
    month_start = month_end.replace(day=1)

    pay = state["payments"]
    pay = pay[pay["paid_date"] <= month_end] if len(pay) else pay
    in_month = pay[pay["paid_date"] >= month_start].groupby("loan_id")["amount"].sum() if len(pay) else pd.Series(dtype=float)
    last_pay = pay.groupby("loan_id")["paid_date"].max() if len(pay) else pd.Series(dtype=object)

    d = state["disputes"]
    if len(d):
        d = d[d["received_date"] <= month_end]
        open_ = set(d.loc[(d["status"] == "open") | (d["resolved_date"] > month_end), "loan_id"])
        closed_now = set(d.loc[(d["resolved_date"] >= month_start) & (d["resolved_date"] <= month_end), "loan_id"]) - open_
    else:
        open_, closed_now = set(), set()

    b = state["borrowers"].set_index("borrower_id")
    loans = loans.join(b, on="borrower_id", rsuffix="_b")

    prev = prior.set_index("loan_id") if prior is not None and len(prior) else None
    recs = []
    for r in loans.itertuples(index=False):
        status = _status(r)
        if prev is not None and r.loan_id in prev.index:
            p = prev.loc[r.loan_id]
            profile = (PROFILE_CHAR[p["account_status"]] + p["payment_history"])[:24]
        else:
            profile = "B" * 24
        port, acct = PRODUCT[r.product]
        recs.append({
            "loan_id": r.loan_id, "record_type": "B", "activity_date": month_end, "account_number": f"LN{r.loan_id:010d}",
            "portfolio_type": port, "account_type": acct, "date_opened": r.opened_date,
            "credit_limit": r.credit_limit if r.credit_limit == r.credit_limit else 0, "original_amount": r.original_amount,
            "terms_duration": "REV" if r.product == "card" else f"{int(r.term_months):03d}",
            "scheduled_payment": 0 if status in ("13", "97") else r.scheduled_payment,
            "actual_payment": float(in_month.get(r.loan_id, 0.0)), "account_status": status, "payment_history": profile,
            "special_comment": FORBEARANCE_COMMENT if r.forbearance else "",
            "compliance_condition": "XB" if r.loan_id in open_ else ("XH" if r.loan_id in closed_now else ""),
            "current_balance": r.balance, "amount_past_due": r.past_due,
            "original_chargeoff": r.chargeoff_amount if r.chargeoff_amount == r.chargeoff_amount else 0,
            "date_first_delinquency": r.dofd, "date_closed": r.closed_date, "date_last_payment": last_pay.get(r.loan_id),
            "ecoa": "1", "consumer_info_indicator": BANKRUPTCY_CII.get(r.bankruptcy_chapter, "")
            if r.bankruptcy_chapter == r.bankruptcy_chapter else "",
            "surname": r.last_name, "first_name": r.first_name, "ssn": r.ssn, "dob": r.dob,
            "address": r.address, "city": r.city, "state": r.state, "zip": r.zip,
        })
    out = pd.DataFrame(recs, columns=["loan_id"] + [n for n, _, _ in BASE])
    for c in NUMERIC:
        out[c] = np.floor(out[c].astype(float).fillna(0) + 0.5).astype(int)     # whole dollars, half-up
    for c in DATES:
        out[c] = out[c].map(lambda v: v if isinstance(v, date) else None)
    return out.sort_values("loan_id").reset_index(drop=True)


# ---------------------------------------------------------------------------- fixed width
def _field(v, n: int, kind: str) -> str:
    if kind == "N":
        s = str(int(v))
        if len(s) > n or int(v) < 0:
            raise ValueError(f"value {v} does not fit N({n})")
        return s.rjust(n, "0")
    if kind == "D":
        return v.strftime("%Y%m%d") if isinstance(v, date) else "0" * n
    s = "" if v is None or v != v else str(v)
    return s[:n].ljust(n)


def write(records: pd.DataFrame, path: str | Path, activity: date) -> dict:
    lines = [("HEADER" + FURNISHER_ID + activity.strftime("%Y%m%d")).ljust(RECORD_LEN)]
    for rec in records.itertuples(index=False):
        d = rec._asdict()
        line = "".join(_field(d[n], ln, k) for n, ln, k in BASE)
        assert len(line) == RECORD_LEN
        lines.append(line)
    total = int(records["current_balance"].sum()) if len(records) else 0
    lines.append(("TRAILER" + f"{len(records):09d}" + f"{total:015d}").ljust(RECORD_LEN))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines) + "\n", encoding="ascii")
    return {"records": len(records), "total_balance": total, "bytes": Path(path).stat().st_size}


def parse(path: str | Path) -> tuple[pd.DataFrame, dict]:
    lines = Path(path).read_text(encoding="ascii").splitlines()
    head, body, trail = lines[0], lines[1:-1], lines[-1]
    if not head.startswith("HEADER") or not trail.startswith("TRAILER"):
        raise ValueError("missing header or trailer")
    rows = []
    for line in body:
        if len(line) != RECORD_LEN:
            raise ValueError(f"record length {len(line)} != {RECORD_LEN}")
        pos, rec = 0, {}
        for n, ln, k in BASE:
            raw = line[pos:pos + ln]
            pos += ln
            if k == "N":
                rec[n] = int(raw)
            elif k == "D":
                rec[n] = None if raw == "0" * ln else date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
            else:
                rec[n] = raw.rstrip()
        rows.append(rec)
    df = pd.DataFrame(rows, columns=[n for n, _, _ in BASE])
    count, total = int(trail[7:16]), int(trail[16:31])
    if count != len(df) or total != int(df["current_balance"].sum() if len(df) else 0):
        raise ValueError("trailer totals do not reconcile")
    df.insert(0, "loan_id", df["account_number"].str[2:].astype(int))
    return df, {"furnisher": head[6:16], "activity_date": head[16:24], "records": count, "total_balance": total}


def diff(a: pd.DataFrame, b: pd.DataFrame) -> dict:
    """Field-level differences between two files for the same month (a = reference)."""
    fields = [n for n, _, _ in BASE if n not in ("record_type",)]
    j = a.set_index("loan_id")[fields].join(b.set_index("loan_id")[fields], how="outer", lsuffix="_a", rsuffix="_b",
                                             )
    only_a = int(j[[f"{f}_b" for f in fields]].isna().all(axis=1).sum())
    only_b = int(j[[f"{f}_a" for f in fields]].isna().all(axis=1).sum())
    both = j.dropna(subset=["account_status_a", "account_status_b"])
    by_field = {}
    bad = pd.Series(False, index=both.index)
    for f in fields:
        x, y = both[f"{f}_a"], both[f"{f}_b"]
        ne = ~((x == y) | (x.isna() & y.isna()))
        if ne.any():
            by_field[f] = int(ne.sum())
            bad |= ne
    return {"records_a": len(a), "records_b": len(b), "missing_in_b": only_a, "extra_in_b": only_b,
            "records_differing": int(bad.sum()), "fields_differing": by_field}
