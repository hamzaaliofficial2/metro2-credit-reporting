import struct
from datetime import date

import pandas as pd
import pytest

from metro2 import rules
from metro2.cdc import PgOutputDecoder
from metro2.fileformat import RECORD_LEN, build_month, diff, parse, write
from metro2.history import History

ME = date(2024, 3, 31)


def _loan(**kw):
    base = {"loan_id": 1, "borrower_id": 1, "product": "installment", "opened_date": date(2022, 1, 5), "original_amount": 5000.0,
            "credit_limit": None, "term_months": 36, "scheduled_payment": 166.07, "balance": 3200.4, "past_due": 0.0,
            "days_past_due": 0, "status": "current", "dofd": None, "chargeoff_amount": None, "chargeoff_date": None,
            "closed_date": None, "forbearance": False, "updated_at": ME}
    return {**base, **kw}


def _state(loans, payments=(), disputes=(), bankruptcy=None):
    borrowers = pd.DataFrame([{"borrower_id": 1, "first_name": "MARIA", "last_name": "GARCIA", "ssn": "900000001",
                               "dob": date(1980, 2, 3), "address": "12 MAIN ST", "city": "ATLANTA", "state": "GA", "zip": "30001",
                               "bankruptcy_chapter": bankruptcy, "updated_at": ME}])
    pay_cols = ["payment_id", "loan_id", "paid_date", "amount", "updated_at"]
    dis_cols = ["dispute_id", "loan_id", "received_date", "due_date", "disputed_field", "status", "resolved_date", "updated_at"]
    return {"loans": pd.DataFrame(loans), "borrowers": borrowers, "payments": pd.DataFrame(list(payments), columns=pay_cols),
            "disputes": pd.DataFrame(list(disputes), columns=dis_cols)}


# --------------------------------------------------------------------------- pgoutput decoding
def _tuple(values):
    out = struct.pack("!H", len(values))
    for v in values:
        if v is None:
            out += b"n"
        else:
            b = str(v).encode()
            out += b"t" + struct.pack("!I", len(b)) + b
    return out


def test_pgoutput_decoder_relation_insert_update_delete():
    dec = PgOutputDecoder()
    cols = ["payment_id", "loan_id", "paid_date", "amount", "updated_at"]
    rel = b"R" + struct.pack("!I", 42) + b"public\0payments\0" + b"f" + struct.pack("!H", len(cols))
    for c in cols:
        rel += b"\x00" + c.encode() + b"\0" + struct.pack("!Ii", 20, -1)
    assert dec.decode(rel) == ("relation", {"table": "payments"})
    row = [7, 3, "2024-03-05", "120.50", "2024-03-05"]
    kind, ins = dec.decode(b"I" + struct.pack("!I", 42) + b"N" + _tuple(row))
    assert kind == "change" and ins["op"] == "I"
    assert ins["row"] == {"payment_id": 7, "loan_id": 3, "paid_date": date(2024, 3, 5), "amount": 120.5, "updated_at": date(2024, 3, 5)}
    new = [7, 3, "2024-03-05", "99.00", "2024-03-06"]
    kind, upd = dec.decode(b"U" + struct.pack("!I", 42) + b"O" + _tuple(row) + b"N" + _tuple(new))
    assert upd["op"] == "U" and upd["row"]["amount"] == 99.0 and upd["old"]["amount"] == 120.5
    kind, dele = dec.decode(b"D" + struct.pack("!I", 42) + b"O" + _tuple(new))
    assert dele["op"] == "D" and dele["row"]["payment_id"] == 7
    kind, c = dec.decode(b"C" + struct.pack("!BQQq", 0, 100, 140, 0))
    assert kind == "commit" and c["end_lsn"] == 140


# --------------------------------------------------------------------------- file building + format
@pytest.mark.parametrize("kw,status", [
    ({}, "11"),
    ({"status": "delinquent", "days_past_due": 60, "past_due": 332.14, "dofd": date(2024, 1, 5)}, "78"),
    ({"status": "delinquent", "days_past_due": 180, "dofd": date(2023, 9, 5)}, "84"),
    ({"status": "charged_off", "days_past_due": 180, "dofd": date(2023, 9, 5), "chargeoff_amount": 3200.4}, "97"),
    ({"status": "paid_off", "balance": 0.0, "closed_date": date(2024, 3, 9)}, "13"),
])
def test_status_codes(kw, status):
    f = build_month(_state([_loan(**kw)]), ME, None)
    assert f.loc[0, "account_status"] == status
    assert f.loc[0, "payment_history"] == "B" * 24


def test_profile_shifts_and_paid_accounts_stop_reporting():
    feb = build_month(_state([_loan(status="delinquent", days_past_due=30, dofd=date(2024, 2, 5))]), date(2024, 2, 29), None)
    mar = build_month(_state([_loan(status="paid_off", balance=0.0, closed_date=ME)]), ME, feb)
    assert mar.loc[0, "payment_history"].startswith("1B")         # February was 30 days late
    apr = build_month(_state([_loan(status="paid_off", balance=0.0, closed_date=ME)]), date(2024, 4, 30), mar)
    assert apr.empty


def test_payments_disputes_bankruptcy_and_forbearance_fields():
    pays = [(1, 1, date(2024, 3, 5), 100.0, ME), (2, 1, date(2024, 3, 6), 66.5, ME), (3, 1, date(2024, 2, 5), 166.07, ME)]
    dis = [(1, 1, date(2024, 3, 20), date(2024, 4, 19), "balance", "open", None, ME)]
    f = build_month(_state([_loan(forbearance=True)], pays, dis, bankruptcy=13), ME, None)
    r = f.iloc[0]
    assert r["actual_payment"] == 167 and r["date_last_payment"] == date(2024, 3, 6)
    assert r["compliance_condition"] == "XB" and r["special_comment"] == "CP" and r["consumer_info_indicator"] == "D"


def test_fixed_width_round_trip_and_trailer(tmp_path):
    loans = [_loan(), _loan(loan_id=2, product="card", credit_limit=5000.0, term_months=None, balance=1234.5)]
    f = build_month(_state(loans), ME, None)
    meta = write(f.drop(columns="loan_id"), tmp_path / "f.txt", ME)
    lines = (tmp_path / "f.txt").read_text().splitlines()
    assert all(len(x) == RECORD_LEN for x in lines) and meta["records"] == 2
    back, head = parse(tmp_path / "f.txt")
    assert head["total_balance"] == 3200 + 1235                     # whole dollars, half-up
    assert back.drop(columns="loan_id").equals(f.drop(columns="loan_id"))
    broken = lines[:-1] + [lines[-1].replace("TRAILER000000002", "TRAILER000000003")]
    (tmp_path / "bad.txt").write_text("\n".join(broken) + "\n")
    with pytest.raises(ValueError, match="reconcile"):
        parse(tmp_path / "bad.txt")


def test_diff_counts_field_differences():
    a = build_month(_state([_loan(), _loan(loan_id=2)]), ME, None)
    b = build_month(_state([_loan(balance=3100.0), _loan(loan_id=2)]), ME, None)
    d = diff(a, b)
    assert d["records_differing"] == 1 and d["fields_differing"] == {"current_balance": 1}


# --------------------------------------------------------------------------- rules
def test_rules_flag_each_defect():
    prev = build_month(_state([
        _loan(loan_id=1, status="delinquent", days_past_due=60, dofd=date(2024, 1, 5)),
        _loan(loan_id=2, status="current", forbearance=True)]), date(2024, 2, 29), None)
    cur = build_month(_state([
        _loan(loan_id=1, status="delinquent", days_past_due=90, dofd=date(2024, 3, 5)),        # DOFD moved later
        _loan(loan_id=2, status="delinquent", days_past_due=30, dofd=date(2024, 3, 5), forbearance=True),   # aged in forbearance
        _loan(loan_id=3, status="charged_off", days_past_due=180, dofd=None, chargeoff_amount=900.0),
        _loan(loan_id=4, status="paid_off", balance=12.0, closed_date=None),
        _loan(loan_id=5, status="current", past_due=166.07),
        _loan(loan_id=6)]), ME, prev)
    dis = pd.DataFrame([{"dispute_id": 1, "loan_id": 6, "received_date": date(2024, 2, 1), "due_date": date(2024, 3, 2),
                         "disputed_field": "balance", "status": "open", "resolved_date": None, "updated_at": ME}])
    found = rules.check(cur, prev, dis, ME)
    got = set(zip(found["loan_id"], found["rule"], strict=True))
    assert got == {(1, "dofd_reaged"), (2, "forbearance_aged"), (3, "chargeoff_no_dofd"), (4, "paid_with_balance"),
                   (4, "closed_no_date"), (5, "current_with_past_due"), (6, "dispute_overdue"),
                   (6, "dispute_not_flagged")}                     # the file was built without the dispute: no XB
    ok, held = rules.gate(cur, found)
    assert set(held["loan_id"]) == {1, 3, 4, 6}                      # hard findings only


# --------------------------------------------------------------------------- history
def test_history_as_of_versions_and_deletes():
    ev = [
        {"table": "payments", "op": "I", "key": 1, "row": {"payment_id": 1, "amount": 10.0}, "business_day": date(2024, 1, 2), "lsn": 1, "seq": 1},
        {"table": "payments", "op": "I", "key": 2, "row": {"payment_id": 2, "amount": 10.0}, "business_day": date(2024, 1, 2), "lsn": 1, "seq": 2},
        {"table": "payments", "op": "U", "key": 1, "row": {"payment_id": 1, "amount": 12.0}, "business_day": date(2024, 1, 9), "lsn": 2, "seq": 3},
        {"table": "payments", "op": "D", "key": 2, "row": None, "business_day": date(2024, 1, 9), "lsn": 2, "seq": 4},
    ]
    h = History(ev)
    early = h.as_of(date(2024, 1, 5))["payments"]
    late = h.as_of(date(2024, 1, 31))["payments"]
    assert sorted(early["amount"]) == [10.0, 10.0]
    assert late["payment_id"].tolist() == [1] and late["amount"].tolist() == [12.0]
    v = h.versions("payments", 1)
    assert v["valid_from"].tolist() == [date(2024, 1, 2), date(2024, 1, 9)]
    assert v["valid_to"].iloc[0] == date(2024, 1, 9)
