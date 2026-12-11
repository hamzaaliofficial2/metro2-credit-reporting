# 0001: Log-based CDC (pgoutput) instead of `updated_at` polling

## Status
Accepted

## Context
Most furnishers extract changes with `WHERE updated_at >= :last_run`. That is simple and needs no database privileges beyond SELECT. It has three blind spots:

1. **Hard deletes.** A deleted row (here, a duplicate payment reversed a few days later) never matches the predicate.
2. **Writes that bypass the trigger.** Ops scripts often run with triggers disabled, for speed or to avoid side effects. In the bench these were quarterly recovery postings on charged-off balances and an address-standardisation batch. `updated_at` does not move, so polling never sees the change.
3. **Intermediate states between polls.** These are invisible.

Blind spot 3 does not matter for a month-end file. Blind spots 1 and 2 do. And because charged-off accounts and borrower records are rarely touched again, a missed change there is never picked up later. The error persists in every subsequent file.

## Decision
Read a logical replication slot with the built-in `pgoutput` plugin (no extension to install) over the streaming replication protocol, with our own protocol-v1 decoder (`cdc.py`). Tables are published with `REPLICA IDENTITY FULL`, so updates and deletes carry the whole old row.

The consumer confirms flushed positions after each drain. After a crash it resumes from the slot's confirmed position. Transactions the server resends are skipped by commit LSN.

## Consequences
- Over 24 simulated months, files built from log CDC matched files cut directly from the tables at month end on every field of every record. Files built from polling differed on about 5% of records in 22 of 24 months: stale addresses and stale charged-off balances, never corrected.
- **The slot retains WAL until it is confirmed.** If the consumer stops, the primary's disk fills. Production needs a lag alert on `pg_current_wal_lsn() - confirmed_flush_lsn` and `max_slot_wal_keep_size` as a backstop. The bench records slot lag at every month end.
- **Logical decoding needs `wal_level=logical`** and a role with REPLICATION. Managed Postgres offerings support both, but it is a change request to the DBA team, not a SELECT grant.
- **Slots are at-least-once.** In the crash test, 15 transactions (14k changes) were resent and skipped by commit LSN. Because rows carry full images, replaying them into the "latest version" view would have been harmless. It would still have duplicated SCD2 versions, which is why the skip exists.
- **DDL is not replicated.** A schema change on the source must be rolled out to the decoder's column casts. The decoder reads column names from Relation messages, so added columns appear automatically as text.
