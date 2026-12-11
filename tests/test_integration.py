"""End to end against the Postgres container, in its own database and replication slot."""

import psycopg
import pytest

from metro2 import bench
from metro2.cdc import LogCDC, snapshot
from metro2.servicer import Servicer, SimConfig

pytestmark = pytest.mark.integration
ADMIN = "postgresql://servicing:servicing@localhost:5448/servicing"
DSN = "postgresql://servicing:servicing@localhost:5448/metro2_test"


@pytest.fixture(scope="module")
def db():
    try:
        with psycopg.connect(ADMIN, autocommit=True, connect_timeout=3) as c:
            for (slot,) in c.execute("SELECT slot_name FROM pg_replication_slots WHERE database = 'metro2_test'").fetchall():
                c.execute("SELECT pg_drop_replication_slot(%s)", (slot,))
            c.execute("DROP DATABASE IF EXISTS metro2_test")
            c.execute("CREATE DATABASE metro2_test")
    except psycopg.OperationalError:
        pytest.skip("servicing-db not running (docker compose up -d)")
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute(open("sql/servicing.sql").read())
    yield DSN
    with psycopg.connect(ADMIN, autocommit=True) as c:
        for (slot,) in c.execute("SELECT slot_name FROM pg_replication_slots WHERE database = 'metro2_test'").fetchall():
            c.execute("SELECT pg_drop_replication_slot(%s)", (slot,))
        c.execute("DROP DATABASE IF EXISTS metro2_test")


def test_log_cdc_reproduces_every_file_and_polling_misses_bypassed_writes(db, tmp_path):
    r = bench.main(out=str(tmp_path / "bench.json"), files_dir=str(tmp_path / "files"), dsn=db,
                   cfg=SimConfig(months=4, loans_at_start=600, new_per_month=40, seed=3), slot="metro2_test_slot",
                   history_path=str(tmp_path / "history.duckdb"))
    log, poll = r["file_vs_snapshot"]["log_cdc"], r["file_vs_snapshot"]["polling"]
    assert log["records_compared"] > 2000
    assert log["records_differing"] == 0 and log["missing_records"] == 0 and log["extra_records"] == 0
    assert poll["records_differing"] > 0                       # the March ops scripts ran with triggers off
    assert set(poll["fields_differing"]) <= {"address", "current_balance"}
    assert r["fixed_width_round_trip_identical"]


def test_slot_replay_after_consumer_crash_is_deduplicated(db):
    from metro2.servicer import reset

    reset(db)
    crashed, clean = LogCDC(dsn=db, slot="metro2_test_crash"), LogCDC(dsn=db, slot="metro2_test_clean")
    crashed.create_slot()
    clean.create_slot()
    Servicer(SimConfig(months=1, loans_at_start=200, new_per_month=10, seed=4), dsn=db).run()
    crashed.drain(stop_after_txns=10)
    crashed.crash()                                              # dies without confirming what it applied
    crashed.drain()
    clean.drain()
    assert crashed.stats["replayed_transactions_skipped"] >= 1
    strip = [[(e["lsn"], e["table"], e["key"], e["op"], e["business_day"]) for e in c.events] for c in (crashed, clean)]
    assert strip[0] == strip[1]                                  # same changes, once each, same order
    assert len(snapshot(db)["loans"]) == 210
    crashed.close()
    clean.close()
