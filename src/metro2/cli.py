"""metro2 CLI: simulate | bench | validate | serve."""

from __future__ import annotations

import argparse
import json


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="metro2")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("simulate", help="run the servicer against Postgres (no files)")
    s.add_argument("--months", type=int, default=24)
    sub.add_parser("bench", help="24 months: snapshot vs log CDC vs polling files, rules, gate -> reports/bench.json")
    v = sub.add_parser("validate", help="parse a furnishing file and check its trailer")
    v.add_argument("path")
    sv = sub.add_parser("serve")
    sv.add_argument("--port", type=int, default=8620)
    a = p.parse_args(argv)

    if a.cmd == "simulate":
        from .servicer import Servicer, SimConfig, reset

        reset()
        print(json.dumps(Servicer(SimConfig(months=a.months)).run(), indent=2, default=str))
    elif a.cmd == "bench":
        from .bench import main as bench

        r = bench()
        print(json.dumps({k: r[k] for k in ("file_vs_snapshot", "rules", "fixed_width_round_trip_identical")}, indent=2))
    elif a.cmd == "validate":
        from .fileformat import parse

        df, meta = parse(a.path)
        print(json.dumps({**meta, "status_mix": df["account_status"].value_counts().to_dict()}, indent=2))
    elif a.cmd == "serve":
        import uvicorn

        uvicorn.run("metro2.api:app", host="0.0.0.0", port=a.port)


if __name__ == "__main__":
    main()
