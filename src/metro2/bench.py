"""Benchmark behind the README: 24 months of servicing, three ways to produce each month's file.

* ``snapshot`` - the source tables read directly at each month end (ground truth for the file);
* ``log_cdc``  - pgoutput change stream -> SCD2 history -> state as of the month end;
* ``polling``  - ``updated_at`` extracts at each month end -> history -> state as of the month end.

For each month: field-level diff of log_cdc and polling files against the snapshot file; the
accuracy rules run on the snapshot file and are scored against the servicer's defect ledger;
the hard-rule gate's hold-backs; CDC cost (WAL bytes decoded, slot lag) vs polling cost (rows read).
Writes ``reports/bench.json`` and the monthly files under ``data/files/<source>/``.
"""

from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path

import pandas as pd

from . import rules
from .cdc import SLOT, LogCDC, PollingCDC, snapshot
from .fileformat import build_month, diff, parse, write
from .history import History
from .servicer import DSN, Servicer, SimConfig, reset

CRASH_MONTH = 12
RULE_DEFECT = {"chargeoff_no_dofd": "chargeoff_no_dofd", "paid_with_balance": "payoff_residual_balance",
               "closed_no_date": "closed_no_date", "current_with_past_due": "cured_left_past_due",
               "dofd_reaged": "dofd_reaged", "forbearance_aged": "forbearance_aged"}


def score_rules(findings: pd.DataFrame, defects: pd.DataFrame, disputes: pd.DataFrame, last_month_end: date) -> dict:
    out = {}
    for rule, defect in RULE_DEFECT.items():
        flagged = set(findings.loc[findings["rule"] == rule, "loan_id"])
        truth = set(defects.loc[defects["defect"] == defect, "loan_id"])
        tp = len(flagged & truth)
        out[rule] = {"injected": len(truth), "flagged": len(flagged), "true_positive": tp,
                     "precision": round(tp / len(flagged), 3) if flagged else None,
                     "recall": round(tp / len(truth), 3) if truth else None}
    flagged = set(findings.loc[findings["rule"] == "dispute_overdue", "loan_id"])
    # a late investigation is observable once its 30-day due date has passed a month end
    due = pd.to_datetime(disputes["received"]) + pd.Timedelta(days=30)
    truth = set(disputes.loc[disputes["late"] & (due < pd.Timestamp(last_month_end)), "loan_id"])
    tp = len(flagged & truth)
    out["dispute_overdue"] = {"injected": len(truth), "flagged": len(flagged), "true_positive": tp,
                              "precision": round(tp / len(flagged), 3) if flagged else None,
                              "recall": round(tp / len(truth), 3) if truth else None}
    return out


def main(out: str = "reports/bench.json", files_dir: str = "data/files", cfg: SimConfig | None = None,
         dsn: str = DSN, slot: str = SLOT, history_path: str = "data/history.duckdb") -> dict:
    t0 = time.perf_counter()
    cfg = cfg or SimConfig()
    reset(dsn)
    log = LogCDC(dsn=dsn, slot=slot)
    log.create_slot()
    poll = PollingCDC(dsn=dsn)
    truth_files: dict[date, pd.DataFrame] = {}
    truth_disputes: dict[date, pd.DataFrame] = {}
    lag: list[dict] = []
    findings: list[pd.DataFrame] = []
    held: list[dict] = []
    round_trip_ok = True
    timings = {"snapshot_s": 0.0, "drain_s": 0.0, "poll_s": 0.0}

    def on_month_end(day: date) -> None:
        nonlocal round_trip_ok
        t = time.perf_counter()
        snap = snapshot(dsn)
        timings["snapshot_s"] += time.perf_counter() - t
        prior = truth_files.get(max(truth_files)) if truth_files else None
        f = build_month(snap, day, prior)
        truth_files[day] = f
        truth_disputes[day] = snap["disputes"]
        path = Path(files_dir, "snapshot", f"{day:%Y-%m}.txt")
        write(f.drop(columns="loan_id"), path, day)
        back, _ = parse(path)
        round_trip_ok &= back.drop(columns="loan_id").equals(f.drop(columns="loan_id").reset_index(drop=True))
        fnd = rules.check(f, prior, snap["disputes"], day)
        findings.append(fnd)
        ok, hold = rules.gate(f, fnd)
        held.append({"month": f"{day:%Y-%m}", "records": len(f), "held": len(hold),
                     "by_rule": fnd[fnd.severity == "hard"].groupby("rule")["loan_id"].nunique().to_dict()})
        before = log.slot_lag_bytes()
        t = time.perf_counter()
        if len(truth_files) == CRASH_MONTH:          # the consumer dies halfway through this month's changes
            log.drain(stop_after_txns=15)
            log.crash()
        log.drain()
        timings["drain_s"] += time.perf_counter() - t
        t = time.perf_counter()
        poll.poll(day)
        timings["poll_s"] += time.perf_counter() - t
        lag.append({"month": f"{day:%Y-%m}", "slot_lag_before_drain_bytes": before, "after": log.slot_lag_bytes()})

    sim = Servicer(cfg, dsn=dsn)
    t = time.perf_counter()
    sim_report = sim.run(on_month_end=on_month_end)
    sim_seconds = time.perf_counter() - t
    log.close()

    # rebuild every month from each change stream's history and compare with the snapshot file
    t = time.perf_counter()
    hist = {"log_cdc": History(log.events), "polling": History(poll.events)}
    history_rows = {k: hist[k].persist(history_path, prefix=f"{k}_") for k in hist}
    comparison = {k: [] for k in hist}
    for src, h in hist.items():
        prior = None
        for day in sorted(truth_files):
            f = build_month(h.as_of(day), day, prior)
            prior = f
            write(f.drop(columns="loan_id"), Path(files_dir, src, f"{day:%Y-%m}.txt"), day)
            comparison[src].append({"month": f"{day:%Y-%m}", **diff(truth_files[day], f)})
    rebuild_seconds = time.perf_counter() - t

    def total(src: str) -> dict:
        rows = comparison[src]
        fields: dict[str, int] = {}
        for r in rows:
            for k, v in r["fields_differing"].items():
                fields[k] = fields.get(k, 0) + v
        return {"records_compared": sum(r["records_a"] for r in rows),
                "records_differing": sum(r["records_differing"] for r in rows),
                "months_with_differences": sum(1 for r in rows if r["records_differing"] or r["missing_in_b"] or r["extra_in_b"]),
                "missing_records": sum(r["missing_in_b"] for r in rows), "extra_records": sum(r["extra_in_b"] for r in rows),
                "fields_differing": fields}

    all_findings = pd.concat(findings, ignore_index=True)
    defects = pd.DataFrame(sim.defect_log)
    disputes = pd.DataFrame(sim.dispute_log)
    report = {
        "simulation": {**sim_report, "months": cfg.months, "seconds": round(sim_seconds, 1)},
        "change_capture": {
            "log_cdc": {**{k: (round(v, 2) if isinstance(v, float) else v) for k, v in log.stats.items()},
                        "events_by_op": pd.Series([e["op"] for e in log.events]).value_counts().to_dict(),
                        "drain_seconds": round(timings["drain_s"], 1),
                        "max_slot_lag_bytes": max(x["slot_lag_before_drain_bytes"] for x in lag)},
            "polling": {**{k: (round(v, 2) if isinstance(v, float) else v) for k, v in poll.stats.items()}},
            "snapshot_seconds": round(timings["snapshot_s"], 1),
            "history_rows": history_rows,
        },
        "file_vs_snapshot": {src: total(src) for src in comparison},
        "file_vs_snapshot_by_month": comparison,
        "rules": score_rules(all_findings, defects, disputes, max(truth_files)),
        "findings_by_rule": all_findings.groupby("rule")["loan_id"].count().to_dict(),
        "gate": {"records_submitted": sum(h["records"] - h["held"] for h in held), "records_held": sum(h["held"] for h in held),
                 "by_month": held},
        "fixed_width_round_trip_identical": bool(round_trip_ok),
        "rebuild_seconds": round(rebuild_seconds, 1),
    }
    report["bench_seconds"] = round(time.perf_counter() - t0, 1)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(report, indent=2, default=str))
    return report
