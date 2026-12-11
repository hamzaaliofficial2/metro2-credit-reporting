"""SCD2 history built from change events, and point-in-time reconstruction of the source tables.

Every version of every row is kept with ``valid_from``/``valid_to`` (business days) and the
change's position (LSN for log CDC). Two questions this answers that the source cannot:
* "what did the servicing system say about this account on date X?" (dispute investigation);
* "rebuild the source as of a month end" (regenerate any past Metro 2 file exactly).

Persisted to DuckDB (``data/history.duckdb``) as ``<table>_scd2``; reconstruction in pandas.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from .cdc import KEYS

FAR = date(9999, 12, 31)


class History:
    def __init__(self, events: list[dict]):
        self.frames: dict[str, pd.DataFrame] = {}
        by_table: dict[str, list[dict]] = {t: [] for t in KEYS}
        for e in events:
            by_table[e["table"]].append(e)
        for table, evs in by_table.items():
            if not evs:
                self.frames[table] = pd.DataFrame()
                continue
            meta = pd.DataFrame({"key": [e["key"] for e in evs], "op": [e["op"] for e in evs],
                                 "business_day": [e["business_day"] for e in evs], "seq": [e["seq"] for e in evs],
                                 "lsn": [e["lsn"] for e in evs]})
            rows = pd.DataFrame.from_records([e["row"] or {} for e in evs])
            self.frames[table] = pd.concat([meta, rows], axis=1).sort_values("seq", kind="stable").reset_index(drop=True)

    def as_of(self, day: date) -> dict[str, pd.DataFrame]:
        """Latest version of every row known on ``day``; deleted rows are gone."""
        out = {}
        for table, f in self.frames.items():
            if f.empty:
                out[table] = f
                continue
            g = f[f["business_day"] <= day].drop_duplicates("key", keep="last")
            g = g[g["op"] != "D"]
            out[table] = g.drop(columns=["key", "op", "business_day", "seq", "lsn"]).reset_index(drop=True)
        return out

    def scd2(self, table: str) -> pd.DataFrame:
        f = self.frames[table]
        if f.empty:
            return f
        f = f.copy()
        f["valid_from"] = f["business_day"]
        f["valid_to"] = f.groupby("key")["business_day"].shift(-1).fillna(FAR)
        f["is_deleted"] = f["op"] == "D"
        return f.drop(columns=["business_day"])

    def versions(self, table: str, key: int) -> pd.DataFrame:
        f = self.scd2(table)
        return f[f["key"] == key] if not f.empty else f

    def persist(self, path: str | Path, prefix: str = "") -> dict[str, int]:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        counts = {}
        with duckdb.connect(str(path)) as con:
            for table in KEYS:
                df = self.scd2(table)
                if df.empty:
                    continue
                name = f"{prefix}{table}_scd2"
                con.register("df", df)
                con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM df")
                con.unregister("df")
                counts[name] = len(df)
        return counts
