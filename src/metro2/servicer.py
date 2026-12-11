"""A loan servicer running for 24 months against its Postgres system of record.

Business behaviour per billing cycle: borrowers pay, pay part, or miss (a latent-risk Markov
chain); missed cycles age the account 30 days each; 180 days past due is charged off; installment
loans pay off at term or early; cards revolve. On top of that, the events a credit-reporting
pipeline has to get right:
* hardship forbearance (missed payments must not age the account);
* consumer bankruptcy filings (chapter 7 / 13);
* consumer disputes with a 30-day investigation clock;
* address changes, duplicate payments deleted after the fact;
* quarterly ops scripts run with triggers disabled (``updated_at`` not bumped): recoveries on
  charged-off balances and address standardisation.

Servicing *defects* are injected at known rates and recorded in a truth table, so the accuracy
rules can be scored: charge-off without DOFD, residual balance after payoff, forbearance aged as
delinquent, DOFD re-aged, closed account without a closed date, cured account left with past due.

Every simulated day is one transaction per batch of writes, after the business clock row is set.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import psycopg

DSN = os.environ.get("METRO2_PG", "postgresql://servicing:servicing@localhost:5448/servicing")

DEFECT_RATES = {"chargeoff_no_dofd": 0.03, "payoff_residual_balance": 0.03, "forbearance_aged": 0.15,
                "dofd_reaged": 0.05, "closed_no_date": 0.03, "cured_left_past_due": 0.02}


@dataclass
class SimConfig:
    start: date = date(2023, 1, 1)
    months: int = 24
    loans_at_start: int = 8000
    new_per_month: int = 300
    seed: int = 11


@dataclass
class Loan:
    loan_id: int
    borrower_id: int
    product: str
    opened: date
    amount: float
    limit: float | None
    term: int | None
    sched: float
    balance: float
    due_day: int
    risk: float
    missed: int = 0
    status: str = "current"
    dofd: date | None = None
    forbearance_until: date | None = None
    payments_made: int = 0
    defects: set = field(default_factory=set)


def _months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, min(d.day, 28))


def month_end(d: date) -> bool:
    return (d + timedelta(days=1)).day == 1


class Servicer:
    def __init__(self, cfg: SimConfig | None = None, dsn: str = DSN):
        self.cfg = cfg or SimConfig()
        self.rng = np.random.default_rng(self.cfg.seed)
        self.dsn = dsn
        self.loans: dict[int, Loan] = {}
        self.next_loan = 1
        self.next_borrower = 1
        self.next_payment = 1
        self.next_dispute = 1
        self.open_disputes: dict[int, tuple[int, date, date]] = {}
        self.defect_log: list[dict] = []
        self.dispute_log: list[dict] = []
        self.event_counts: dict[str, int] = {}

    # ------------------------------------------------------------------ helpers
    def _count(self, k: str, n: int = 1) -> None:
        self.event_counts[k] = self.event_counts.get(k, 0) + n

    def _defect(self, loan: Loan, kind: str, day: date) -> bool:
        if self.rng.random() < DEFECT_RATES[kind]:
            loan.defects.add(kind)
            self.defect_log.append({"loan_id": loan.loan_id, "defect": kind, "injected_on": day})
            return True
        return False

    def _new_loan(self, cur, day: date, opened: date) -> None:
        r = self.rng
        bid = self.next_borrower
        self.next_borrower += 1
        first = str(r.choice(["JAMES", "MARIA", "WEI", "AISHA", "JOSE", "EMILY", "OMAR", "LINDA", "DEV", "SARA"]))
        last = str(r.choice(["SMITH", "GARCIA", "NGUYEN", "KHAN", "JOHNSON", "LEE", "PATEL", "BROWN", "DIAZ", "ALI"]))
        cur.execute("INSERT INTO borrowers VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,NULL,%s)",
                    (bid, first, last, f"{900000000 + bid:09d}", date(int(r.integers(1950, 2003)), int(r.integers(1, 13)), int(r.integers(1, 28))),
                     f"{int(r.integers(1, 9999))} MAIN ST", "ATLANTA", "GA", f"{30000 + int(r.integers(0, 999)):05d}", day))
        product = str(r.choice(["installment", "auto", "card"], p=[0.45, 0.25, 0.30]))
        risk = float(r.beta(1.2, 18))                    # monthly miss probability when current
        if product == "card":
            limit = float(r.choice([1000, 2500, 5000, 10000]))
            amount, term, balance = limit, None, round(limit * float(r.uniform(0.1, 0.7)), 2)
            sched = round(max(25.0, balance * 0.03), 2)
        else:
            amount = float(round(r.uniform(3000, 15000) if product == "installment" else r.uniform(12000, 40000), -2))
            term = int(r.choice([36, 48, 60] if product == "installment" else [48, 60, 72]))
            rate = 0.12 / 12 if product == "installment" else 0.07 / 12
            sched = round(amount * rate / (1 - (1 + rate) ** -term), 2)
            limit, balance = None, amount
        loan = Loan(self.next_loan, bid, product, opened, amount, limit, term, sched, balance, opened.day % 28 + 1, risk)
        self.next_loan += 1
        # seasoned loans at start: amortise balance for the months already paid
        if product != "card":
            paid = max(0, (day.year - opened.year) * 12 + day.month - opened.month)
            loan.payments_made = min(paid, (term or 1) - 1)
            loan.balance = round(max(amount * (1 - loan.payments_made / term), sched), 2)
        self.loans[loan.loan_id] = loan
        cur.execute("INSERT INTO loans (loan_id, borrower_id, product, opened_date, original_amount, credit_limit, term_months, "
                    "scheduled_payment, balance, status, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'current',%s)",
                    (loan.loan_id, bid, product, opened, amount, limit, term, sched, loan.balance, day))

    # ------------------------------------------------------------------ cycle logic
    def _cycle(self, cur, loan: Loan, day: date) -> None:
        r = self.rng
        if loan.status in ("charged_off", "paid_off", "closed"):
            return
        in_forb = loan.forbearance_until is not None and day <= loan.forbearance_until
        if loan.forbearance_until is not None and day > loan.forbearance_until:
            loan.forbearance_until = None
            cur.execute("UPDATE loans SET forbearance = false WHERE loan_id = %s", (loan.loan_id,))
        p_miss = loan.risk if loan.missed == 0 else min(0.85, 0.45 + loan.risk)
        if in_forb:
            p_miss = 0.9
        pays = r.random() >= p_miss
        if pays:
            catch_up = loan.missed > 0 and r.random() < 0.5
            n_cycles = (loan.missed + 1) if catch_up else 1
            amount = round(min(loan.balance, loan.sched * n_cycles), 2)
            self._pay(cur, loan, day, amount)
            if loan.status == "paid_off":                # the final payment: nothing left to cure
                return
            if catch_up:
                cured_left = self._defect(loan, "cured_left_past_due", day)
                loan.missed = 0
                loan.dofd = None
                pd_left = round(loan.sched, 2) if cured_left else 0
                cur.execute("UPDATE loans SET past_due = %s, days_past_due = 0, status = 'current', dofd = NULL WHERE loan_id = %s",
                            (pd_left, loan.loan_id))
            elif loan.missed:
                cur.execute("UPDATE loans SET balance = %s WHERE loan_id = %s", (loan.balance, loan.loan_id))
        else:
            if in_forb and "forbearance_aged" not in loan.defects:
                self._count("forbearance_skip")
                return                                   # accommodation: the account does not age
            loan.missed += 1
            if loan.missed == 1:
                loan.dofd = day
            elif loan.dofd is not None and "dofd_reaged" not in loan.defects and self._defect(loan, "dofd_reaged", day):
                loan.dofd = day                          # illegal re-aging: DOFD moved forward while still delinquent
            dpd = 30 * loan.missed
            if dpd >= 180:
                no_dofd = self._defect(loan, "chargeoff_no_dofd", day)
                loan.status = "charged_off"
                cur.execute("UPDATE loans SET status = 'charged_off', days_past_due = %s, past_due = %s, chargeoff_amount = balance, "
                            "chargeoff_date = %s, dofd = %s WHERE loan_id = %s",
                            (dpd, round(loan.sched * loan.missed, 2), day, None if no_dofd else loan.dofd, loan.loan_id))
                self._count("charge_off")
            else:
                cur.execute("UPDATE loans SET status = 'delinquent', days_past_due = %s, past_due = %s, dofd = %s WHERE loan_id = %s",
                            (dpd, round(loan.sched * loan.missed, 2), loan.dofd, loan.loan_id))

    def _pay(self, cur, loan: Loan, day: date, amount: float) -> None:
        pid = self.next_payment
        self.next_payment += 1
        cur.execute("INSERT INTO payments VALUES (%s,%s,%s,%s,%s)", (pid, loan.loan_id, day, amount, day))
        self._count("payment")
        if loan.product == "card":
            spend = round(float(self.rng.uniform(0, 0.25)) * (loan.limit or 0), 2)
            loan.balance = round(min(loan.limit or 0, max(0.0, loan.balance - amount + spend)), 2)
            loan.sched = round(max(25.0, loan.balance * 0.03), 2)
        else:
            loan.balance = round(max(0.0, loan.balance - amount * 0.85), 2)   # ~15% of each payment is interest
            loan.payments_made += 1
        if self.rng.random() < 0.004:                    # duplicate posting, deleted a few days later
            dup = self.next_payment
            self.next_payment += 1
            cur.execute("INSERT INTO payments VALUES (%s,%s,%s,%s,%s)", (dup, loan.loan_id, day, amount, day))
            self._pending_delete.append((day + timedelta(days=int(self.rng.integers(1, 6))), dup))
        done = loan.product != "card" and (loan.payments_made >= (loan.term or 0) or loan.balance <= 0
                                           or self.rng.random() < 0.006)
        if done:
            residual = round(float(self.rng.uniform(0.01, 25)), 2) if self._defect(loan, "payoff_residual_balance", day) else 0
            no_date = self._defect(loan, "closed_no_date", day)
            loan.status, loan.balance = "paid_off", residual
            cur.execute("UPDATE loans SET status = 'paid_off', balance = %s, past_due = 0, days_past_due = 0, closed_date = %s "
                        "WHERE loan_id = %s", (residual, None if no_date else day, loan.loan_id))
            self._count("payoff")
        elif loan.missed == 0:
            cur.execute("UPDATE loans SET balance = %s, scheduled_payment = %s WHERE loan_id = %s",
                        (loan.balance, loan.sched, loan.loan_id))

    # ------------------------------------------------------------------ the run
    def run(self, on_day: Callable[[date], None] | None = None, on_month_end: Callable[[date], None] | None = None) -> dict:
        cfg, r = self.cfg, self.rng
        self._pending_delete: list[tuple[date, int]] = []
        with psycopg.connect(self.dsn, autocommit=False) as conn:
            day = cfg.start
            with conn.cursor() as cur:
                cur.execute("INSERT INTO sim_clock VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET business_day = EXCLUDED.business_day",
                            (day - timedelta(days=1),))
                for _ in range(cfg.loans_at_start):
                    opened = day - timedelta(days=int(r.integers(30, 365 * 4)))
                    self._new_loan(cur, day - timedelta(days=1), opened)
            conn.commit()
            end = _months(cfg.start, cfg.months)
            while day < end:
                with conn.cursor() as cur:
                    cur.execute("UPDATE sim_clock SET business_day = %s", (day,))
                    if day.day == 1:
                        for _ in range(cfg.new_per_month):
                            self._new_loan(cur, day, day)
                        self._monthly_events(cur, day)
                    for loan in [ln for ln in self.loans.values() if ln.due_day == day.day]:
                        self._cycle(cur, loan, day)
                    for _due, pid in [p for p in self._pending_delete if p[0] == day]:
                        cur.execute("DELETE FROM payments WHERE payment_id = %s", (pid,))
                        self._count("payment_deleted")
                    self._pending_delete = [p for p in self._pending_delete if p[0] != day]
                    self._disputes(cur, day)
                    if day.day == 15 and day.month in (3, 6, 9, 12):
                        self._bulk_fix(cur, day)
                conn.commit()
                if on_day:
                    on_day(day)
                if on_month_end and month_end(day):
                    on_month_end(day)
                day += timedelta(days=1)
        return {"loans": len(self.loans), "events": self.event_counts,
                "defects": {k: sum(1 for d in self.defect_log if d["defect"] == k) for k in DEFECT_RATES}}

    def _monthly_events(self, cur, day: date) -> None:
        r = self.rng
        active = [ln for ln in self.loans.values() if ln.status in ("current", "delinquent")]
        for ln in active:
            if ln.forbearance_until is None and r.random() < 0.004:
                ln.forbearance_until = _months(day, 3)
                cur.execute("UPDATE loans SET forbearance = true WHERE loan_id = %s", (ln.loan_id,))
                self._defect(ln, "forbearance_aged", day)
                self._count("forbearance")
            if r.random() < 0.0005:
                cur.execute("UPDATE borrowers SET bankruptcy_chapter = %s WHERE borrower_id = %s",
                            (int(r.choice([7, 13])), ln.borrower_id))
                self._count("bankruptcy")
            if r.random() < 0.003:
                cur.execute("UPDATE borrowers SET address = %s, zip = %s WHERE borrower_id = %s",
                            (f"{int(r.integers(1, 9999))} OAK AVE", f"{30000 + int(r.integers(0, 999)):05d}", ln.borrower_id))
                self._count("address_change")
            if ln.loan_id not in {d[0] for d in self.open_disputes.values()} and r.random() < 0.003:
                did = self.next_dispute
                self.next_dispute += 1
                field_ = str(r.choice(["balance", "account_status", "payment_history", "ownership"]))
                cur.execute("INSERT INTO disputes VALUES (%s,%s,%s,%s,%s,'open',NULL,%s)",
                            (did, ln.loan_id, day, day + timedelta(days=30), field_, day))
                resolve_on = day + timedelta(days=int(r.choice([10, 20, 25, 28, 35, 45])))
                self.open_disputes[did] = (ln.loan_id, day, resolve_on)
                self.dispute_log.append({"dispute_id": did, "loan_id": ln.loan_id, "received": day, "resolve_on": resolve_on,
                                         "late": (resolve_on - day).days > 30})
                self._count("dispute")

    def _disputes(self, cur, day: date) -> None:
        for did, (_, _, resolve_on) in list(self.open_disputes.items()):
            if resolve_on == day:
                outcome = str(self.rng.choice(["verified", "corrected", "deleted"], p=[0.7, 0.25, 0.05]))
                cur.execute("UPDATE disputes SET status = %s, resolved_date = %s WHERE dispute_id = %s", (outcome, day, did))
                del self.open_disputes[did]

    def _bulk_fix(self, cur, day: date) -> None:
        """Quarterly ops scripts that run with triggers disabled, so ``updated_at`` is not bumped.

        * recovery posting: agency recoveries reduce the balance of charged-off accounts;
        * address standardisation (CASS-style) on a slice of borrower addresses.
        Neither kind of row is touched by the billing cycle, so nothing else updates them later.
        """
        r = self.rng
        co = [ln for ln in self.loans.values() if ln.status == "charged_off" and ln.balance > 0 and r.random() < 0.25]
        cur.execute("ALTER TABLE loans DISABLE TRIGGER loans_touch")
        for ln in co:
            ln.balance = round(max(0.0, ln.balance - float(r.uniform(0.05, 0.4)) * ln.balance), 2)
            cur.execute("UPDATE loans SET balance = %s WHERE loan_id = %s", (ln.balance, ln.loan_id))
        cur.execute("ALTER TABLE loans ENABLE TRIGGER loans_touch")
        bids = sorted({ln.borrower_id for ln in self.loans.values() if r.random() < 0.01})
        cur.execute("ALTER TABLE borrowers DISABLE TRIGGER borrowers_touch")
        for bid in bids:
            cur.execute("UPDATE borrowers SET address = regexp_replace(regexp_replace(address, ' ST$', ' STREET'), ' AVE$', ' AVENUE') "
                        "WHERE borrower_id = %s", (bid,))
        cur.execute("ALTER TABLE borrowers ENABLE TRIGGER borrowers_touch")
        self._count("bulk_recoveries", len(co))
        self._count("bulk_address_standardised", len(bids))


def reset(dsn: str = DSN) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        for slot in c.execute("SELECT slot_name FROM pg_replication_slots WHERE database = current_database()").fetchall():
            c.execute("SELECT pg_drop_replication_slot(%s)", slot)
        c.execute("TRUNCATE disputes, payments, loans, borrowers, sim_clock")
