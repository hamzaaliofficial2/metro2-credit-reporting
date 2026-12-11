from datetime import date

import pytest
from fastapi.testclient import TestClient

from metro2 import api
from metro2.fileformat import build_month, write

from .test_metro2 import _loan, _state


@pytest.fixture
def client(tmp_path, monkeypatch):
    feb = build_month(_state([_loan(status="delinquent", days_past_due=30, past_due=166.07, dofd=date(2024, 2, 5))]),
                      date(2024, 2, 29), None)
    mar = build_month(_state([_loan()]), date(2024, 3, 31), feb)
    for month, f in (("2024-02", feb), ("2024-03", mar)):
        write(f.drop(columns="loan_id"), tmp_path / "log_cdc" / f"{month}.txt", f["activity_date"].iloc[0])
    monkeypatch.setattr(api, "FILES", tmp_path)
    monkeypatch.setattr(api, "HISTORY", tmp_path / "missing.duckdb")
    return TestClient(api.app)


def test_files_and_account_reporting(client):
    assert client.get("/files").json() == {"log_cdc": ["2024-02", "2024-03"]}
    s = client.get("/files/log_cdc/2024-03").json()
    assert s["records"] == 1 and s["status_mix"] == {"11": 1}
    r = client.get("/accounts/1/reported").json()
    assert [m["account_status"] for m in r["months"]] == ["71", "11"]
    assert r["months"][1]["payment_history"].startswith("1B")
    assert r["months"][0]["date_first_delinquency"].startswith("2024-02-05")


def test_errors(client):
    assert client.get("/files/nope/2024-03").status_code == 404
    assert client.get("/files/log_cdc/2024-13").status_code == 422
    assert client.get("/accounts/77/reported").status_code == 404
    assert client.get("/accounts/1/history").status_code == 503
