# metro2-credit-reporting

The furnisher side of US credit reporting. A lender's loan-servicing database is the system of record. Every month the lender must send the bureaus a file describing every account: balance, status, 24-month payment history, date of first delinquency, disputes and bankruptcies. Under the FCRA, what it sends has to be *accurate*. A wrong balance or a re-aged delinquency on someone's credit report is a regulatory finding and a lawsuit.

This project builds that pipeline and measures the two places it usually goes wrong:

1. **Getting changes out of the servicing database.** We compare log-based CDC (Postgres logical replication, `pgoutput`) with the `updated_at` polling most furnishers run.
2. **Catching inaccurate records before they leave.** Accuracy rules are scored against a ledger of defects injected into servicing.

```
servicing Postgres ──pgoutput slot──> decoder ──> SCD2 history (DuckDB) ──> month-end state ──> Metro 2-style file
   (OLTP, simulated)  └─updated_at polling─────> history ──────────────────> month-end state ──> file        │
                      └─direct month-end query (ground truth for the file) ─────────────────────> file        │
                                                                                         accuracy rules ─> gate
```

## The servicing simulation (`servicer.py`)

The simulation is a 24-month loan servicer writing to Postgres one business day at a time, with a business clock table updated first in every transaction. It starts with 8,000 seasoned loans (installment, auto, cards) and opens 300 new loans a month, for 15,200 in total. Borrowers pay, pay late, cure, roll and charge off. On top of that, it reproduces the operational events that make credit reporting hard:

| event (24 months) | count |
|---|---|
| payments posted | 206,091 |
| duplicate payments, hard-deleted days later | 828 |
| charge-offs / payoffs | 1,356 / 2,678 |
| forbearance plans (missed payments must not age the account) | 898 |
| consumer disputes (30-day investigation clock) | 712 |
| bankruptcy petitions, address changes | 123 / 737 |
| **ops scripts run with triggers disabled** (quarterly): recoveries on charged-off balances, address standardisation | 1,195 / 998 rows |

**Servicing defects** are injected at known rates and logged as truth:

| defect | count |
|---|---|
| charge-off with no DOFD | 37 |
| DOFD moved later while still delinquent (re-aging) | 857 |
| paid-off account left with a residual balance | 70 |
| closed with no date | 77 |
| cured but past-due amount left on | 148 |
| forbearance account aged as delinquent | 134 |
| dispute investigated after 30 days | 224 |

## The file (`fileformat.py`, `spec/layout.md`)

Each month produces one base record per reportable account, plus a header and a trailer with a record count and balance total. The fields and code values follow public descriptions of the Metro 2® base segment:

- account status 11 / 71–84 / 97 / 13;
- a 24-month payment history profile;
- compliance condition XB (dispute under investigation) and XH;
- consumer information indicator for chapter 7 or 13;
- DOFD.

The byte layout is this project's own and is documented in `spec/layout.md`. The official CRRG is licensed and not reproduced. All identities are synthetic, and SSNs start with 9, which is never issued as a real SSN.

## Results (`reports/bench.json`)

### 1. Change capture: log CDC is exact, polling drifts further from the truth every quarter

Every month, three files are built. The first is cut directly from the live tables at month end; this is the ground truth. The other two are rebuilt from the history captured by each CDC method.

| source | records compared | records wrong | months with errors | wrong fields |
|---|---|---|---|---|
| log CDC (`pgoutput`) | 264,867 | **0** | 0 / 24 | none |
| `updated_at` polling | 264,867 | **13,638 (5.1%)** | 22 / 24 | address 8,986, current balance 5,014 |

Polling's errors are not noise; they accumulate. Records wrong per month: 0, 0, 80, 76, 79, 184 … 962 … 1,489 in the final month, which is 10.8% of that file. Every quarterly ops script adds a batch of changes that polling never sees, and nothing fixes them, because charged-off accounts and borrower addresses are rarely touched again. The duplicate-payment deletes, the classic polling blind spot, turned out not to matter for month-end files: they are reversed within days, before the file is cut.

Log CDC cost, over 24 months:

| | value |
|---|---|
| changes decoded | 479,780 in 732 transactions; 94 MB of pgoutput decoded in 6.8 s (~70k changes/s, pure Python) |
| slot lag at month end, before draining | at most 9.1 MB of WAL |
| consumer killed mid-month and restarted | 15 transactions (14,354 changes) resent by the slot and skipped by commit LSN; files still exact |
| polling, for comparison | 459,520 rows re-read in 2.7 s |

Log CDC is not much more expensive than polling. The difference is operational: replication privileges, and WAL retained when the consumer stops ([ADR 0001](docs/adr/0001-log-based-cdc-over-updated-at-polling.md)).

### 2. History: any past file can be regenerated exactly

Changes land in an SCD2 history (`history.py`, persisted to DuckDB): every version of every row, with business-day validity and commit LSN. Every file above is rebuilt from that history and matches the month-end cut field for field. Through `/accounts/{id}/history?as_of=`, a dispute investigator sees the account as it stood on the date in question ([ADR 0002](docs/adr/0002-reconstruct-files-from-history.md)).

### 3. Accuracy rules, scored against the defect ledger

| rule | obligation | injected | caught | precision | recall |
|---|---|---|---|---|---|
| `chargeoff_no_dofd` | DOFD starts the 7-year clock (FCRA 605(c)) | 37 | 37 | 1.00 | 1.00 |
| `dofd_reaged` | no re-aging | 857 | 854 | 1.00 | 0.996 |
| `paid_with_balance` | paid accounts report zero balance | 70 | 70 | 1.00 | 1.00 |
| `closed_no_date` | paid accounts carry date closed | 77 | 77 | 1.00 | 1.00 |
| `current_with_past_due` | status 11 has no past-due amount | 148 | 148 | 1.00 | 1.00 |
| `forbearance_aged` | accommodation must not age the account | 134 | 134 | 1.00 | 1.00 |
| `dispute_overdue` | investigate within 30 days (FCRA 611) | 224 | 224 | 1.00 | 1.00 |

These rules are deterministic checks of deterministic obligations, so near-perfect scores are expected rather than impressive. Writing them in the first place took knowing which obligations to check. Two numbers matter more:

- **Most of these defects can only be seen across months.** Re-aging and forbearance aging are invisible in a single file. The rules compare each record with the same account's previous record.
- **Holding records back has a cost.** Hard findings remove the record from the submission (1,673 records over 24 months). Unfixed defects are held again every month: the 37 charged-off accounts without a DOFD were withheld in every file after their charge-off. A hold queue needs an owner and an SLA ([ADR 0003](docs/adr/0003-hold-records-dont-fix-them.md)).

### 4. A bug the bench found in the simulator

An early run showed 3–5 defects never reaching a file. The cause was a delinquent borrower whose catch-up payment was also the final payment: the loan was marked paid off and then immediately overwritten back to "current" by the cure step, leaving a ghost open account. Real servicing platforms have exactly this class of bug, where two posting paths write the same row in one day, and month-over-month reconciliation is how it surfaces.

## Run it

```bash
docker compose up -d --wait               # Postgres 17, wal_level=logical, port 5448
uv venv -p 3.12 .venv && uv pip install -e ".[dev]"
metro2 bench                              # 24 months, ~5 min -> reports/bench.json, data/files/*, data/history.duckdb
metro2 validate data/files/snapshot/2024-06.txt
metro2 serve                              # :8620
pytest -m "not integration"               # 14 tests: pgoutput decoding, status/profile, fixed width, rules, history, API
pytest -m integration                     # 2 tests in a scratch database: CDC vs polling end to end, crash + resume
```

| endpoint | |
|---|---|
| `GET /files`, `GET /files/{source}/{YYYY-MM}` | files produced; header, trailer and status mix |
| `GET /accounts/{id}/reported` | what was furnished, month by month |
| `GET /accounts/{id}/history?as_of=` | the servicing record as of a date (SCD2) |
| `GET /quality` | rule scores, hold-backs, CDC comparison |

## Layout

```
sql/servicing.sql          OLTP schema, updated_at trigger on the business clock, publication
src/metro2/servicer.py     servicing simulation + defect ledger
src/metro2/cdc.py          pgoutput decoder + slot consumer; updated_at poller; month-end snapshot
src/metro2/history.py      SCD2 history, as-of reconstruction, DuckDB persistence
src/metro2/fileformat.py   record building, fixed-width writer/parser, field-level diff
src/metro2/rules.py        accuracy rules + hold-back gate
src/metro2/bench.py        the experiment above
spec/layout.md             the file layout (generated from fileformat.BASE)
docs/adr/                  decisions
```

## Limitations

- **The file is the base segment only.** There are no J1/J2 associated-consumer segments, no K-segments for sold or transferred accounts, and no L1 account-number changes.
- **Disputes are simulated as servicing events.** A real e-OSCAR ACDV round trip is not modelled.
- **Synthetic data.** The servicing behaviour and defect rates are invented. The CDC and history mechanics are not: they run on a real Postgres replication slot.
