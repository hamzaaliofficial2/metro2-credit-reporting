"""Pre-submission accuracy rules on a monthly file (and the previous month's file).

Each rule names the reporting obligation it protects. ``hard`` findings hold the record back
(it is suppressed for the month and routed to servicing ops); ``soft`` findings are reported
with the file and queued for review.

| rule                  | obligation                                                      |
|-----------------------|-----------------------------------------------------------------|
| chargeoff_no_dofd     | DOFD is required on delinquent / charged-off accounts: it starts the 7-year obsolescence clock (FCRA 605(c)) |
| dofd_reaged           | DOFD must not move later while the account stays delinquent (re-aging) |
| paid_with_balance     | a paid / closed account reports a zero balance                  |
| closed_no_date        | a paid / closed account carries its date closed                 |
| current_with_past_due | status 11 (current) cannot carry an amount past due             |
| forbearance_aged      | an account in an accommodation keeps its pre-accommodation status: it must not age |
| dispute_overdue       | a consumer dispute is investigated within 30 days (FCRA 611)    |
| dispute_not_flagged   | an open dispute is reported with compliance condition XB (FCRA 623(a)(3)) |
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from .fileformat import STATUS_RANK

HARD = {"chargeoff_no_dofd", "dofd_reaged", "paid_with_balance", "dispute_not_flagged"}
DELINQUENT = {"71", "78", "80", "82", "83", "84", "97"}


def check(cur: pd.DataFrame, prev: pd.DataFrame | None, disputes: pd.DataFrame, month_end: date) -> pd.DataFrame:
    f: list[pd.DataFrame] = []

    def add(mask, rule):
        hit = cur.loc[mask, ["loan_id"]].assign(rule=rule)
        f.append(hit)

    st = cur["account_status"]
    add(st.isin(DELINQUENT) & cur["date_first_delinquency"].isna(), "chargeoff_no_dofd")
    add((st == "13") & (cur["current_balance"] > 0), "paid_with_balance")
    add((st == "13") & cur["date_closed"].isna(), "closed_no_date")
    add((st == "11") & (cur["amount_past_due"] > 0), "current_with_past_due")

    if prev is not None and len(prev):
        p = prev.set_index("loan_id")[["account_status", "date_first_delinquency"]]
        j = cur.join(p, on="loan_id", rsuffix="_prev")
        both_delinquent = j["account_status"].isin(DELINQUENT) & j["account_status_prev"].isin(DELINQUENT)
        moved = j["date_first_delinquency"].notna() & j["date_first_delinquency_prev"].notna() & (
            j["date_first_delinquency"] > j["date_first_delinquency_prev"])
        add((both_delinquent & moved).to_numpy(), "dofd_reaged")
        worse = j["account_status"].map(STATUS_RANK) > j["account_status_prev"].map(STATUS_RANK)
        add(((j["special_comment"] == "CP") & worse).to_numpy(), "forbearance_aged")

    if len(disputes):
        d = disputes[disputes["received_date"] <= month_end]
        month_start = month_end.replace(day=1)
        late = d[((d["status"] == "open") & (d["due_date"] < month_end)) |
                 (d["resolved_date"].notna() & (d["resolved_date"] >= month_start) & (d["resolved_date"] > d["due_date"]))]
        f.append(late[["loan_id"]].drop_duplicates().assign(rule="dispute_overdue"))
        open_ids = set(d.loc[d["status"] == "open", "loan_id"])
        add(cur["loan_id"].isin(open_ids) & (cur["compliance_condition"] != "XB"), "dispute_not_flagged")

    out = pd.concat(f, ignore_index=True) if f else pd.DataFrame(columns=["loan_id", "rule"])
    out["severity"] = out["rule"].map(lambda r: "hard" if r in HARD else "soft")
    out["month"] = month_end
    return out


def gate(cur: pd.DataFrame, findings: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Split a file into records to submit and records held back for a hard finding."""
    held = set(findings.loc[findings["severity"] == "hard", "loan_id"])
    return cur[~cur["loan_id"].isin(held)], cur[cur["loan_id"].isin(held)]
