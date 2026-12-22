#!/usr/bin/env python3
"""Dry run of the dead-item filter: read the catalog, scrape trackers, write a report.

The catalog is opened read-only. Nothing is removed, listed or published.
"""
from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from jtorrent_backend.config import load_config  # noqa: E402
from jtorrent_backend.liveness import (  # noqa: E402
    CATALOG_COLUMNS, DEFAULT_TRACKERS, Candidate, LivenessStore, make_trackers,
    order_candidates, pick_controls, recheck, source_ids, usable_trackers,
)
from jtorrent_backend.timeutil import utc_now_iso  # noqa: E402
from publish_gate import DEFAULT_LIVE_STATUS_URL, evaluate, fetch_live_status  # noqa: E402

BUILD_SPACE_FACTOR = 8  # Mirrors the rule in search_v4_stream.py.


def open_read_only(path: Path) -> sqlite3.Connection:
    # immutable avoids creating -wal/-shm files, but is only valid when no journal is pending.
    pending = Path(f"{path}-wal").exists() and Path(f"{path}-wal").stat().st_size > 0
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro" + ("" if pending else "&immutable=1"), uri=True)


def scan(connection: sqlite3.Connection, active: set[str], filtered: set[str]) -> dict:
    result = {"records": 0, "bytes": 0, "active": 0, "scopes": Counter(), "candidates": [], "sizes": {}, "seeders": Counter()}
    query = f"SELECT {CATALOG_COLUMNS}, length(CAST(payload_json AS BLOB)) FROM records"
    for key, last_seen, seeders, source_id, mirrors, scope, size in connection.execute(query):
        result["records"] += 1
        result["bytes"] += size
        ids = source_ids(source_id, json.loads(mirrors or "[]"))
        if ids & active:
            result["active"] += 1
            result["scopes"][scope] += 1
        if seeders is None or not ids or not ids <= filtered:
            continue
        result["candidates"].append(Candidate(key, str(source_id or min(ids)), int(seeders), str(last_seen or "")))
        result["sizes"][key] = (size, scope)
    return result


def project(scanned: dict, removed: set[str], live: dict | None, catalog_bytes: int) -> dict:
    sizes = [scanned["sizes"][key] for key in removed]
    scopes = Counter(scanned["scopes"])
    scopes.subtract(scope for _size, scope in sizes)
    items = scanned["active"] - len(sizes)
    pruned = round(catalog_bytes * (1 - sum(size for size, _scope in sizes) / max(1, scanned["bytes"])))
    projection = {
        "removed": len(sizes), "item_count": items, "counts_by_scope": dict(scopes),
        "catalog_bytes_after_prune": pruned, "build_space_needed_bytes": pruned * BUILD_SPACE_FACTOR,
    }
    if live:
        def change(count: int, base: int) -> float | None:
            return round(100 * (count / base - 1), 2) if base else None
        live_scopes = live.get("counts_by_scope") or {}
        projection["change_vs_live_percent"] = change(items, int(live.get("item_count", 0)))
        projection["scope_change_vs_live_percent"] = {k: change(scopes.get(k, 0), int(v)) for k, v in live_scopes.items()}
        candidate = {"item_count": items, "counts_by_scope": dict(scopes), "healthy_source_count": live.get("healthy_source_count", 0)}
        projection["gate_errors"] = evaluate(candidate, {}, live, max_item_drop=0.10, max_scope_drop=0.15, max_healthy_drop=2)
    return projection


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/sources.yml")
    parser.add_argument("--catalog", default=None)
    parser.add_argument("--sources", nargs="+", default=["the_pirate_bay", "yts_meta_search"])
    parser.add_argument("--checks", default="artifacts/liveness-dry-run.sqlite", help="Where to keep the evidence")
    parser.add_argument("--output", default="artifacts/liveness-report.json")
    parser.add_argument("--sample", type=int, default=20_000, help="Random items with a nonzero count to check")
    parser.add_argument("--seed", type=int, default=20261222)
    parser.add_argument("--budget-seconds", type=float, default=900)
    args = parser.parse_args()

    config = load_config(Path(args.config))
    settings = config.get("settings", {})
    catalog = Path(args.catalog or settings["state"]["path"])
    active = {str(s["id"]) for s in config["sources"] if s.get("enabled")}
    active.update(str(item["source_id"]) for item in config.get("manual_items") or [] if item.get("source_id"))
    connection = open_read_only(catalog)
    try:
        scanned = scan(connection, active, set(args.sources))
    finally:
        connection.close()
    candidates = scanned["candidates"]
    print(f"Scanned {scanned['records']:,} records; {len(candidates):,} report a seeder count", flush=True)

    zeros = [item for item in candidates if item.seeders == 0]
    others = sorted((item for item in candidates if item.seeders > 0), key=lambda item: item.key)
    sample = random.Random(args.seed).sample(others, min(args.sample, len(others)))
    now = utc_now_iso()
    trackers = make_trackers((settings.get("liveness") or {}).get("trackers") or DEFAULT_TRACKERS)
    with LivenessStore(Path(args.checks)) as store:
        try:
            usable, status = usable_trackers(trackers, pick_controls(candidates))
            print(json.dumps(status, indent=1), flush=True)
            order = order_candidates(zeros + sample, store.check_times(), now)
            outcome = recheck(store, order, usable, now, budget_seconds=args.budget_seconds, dry_run=True)
        finally:
            for tracker in trackers:
                tracker.close()
        rows = store.connection.execute("SELECT dedupe_key, state, source_seeders, tracker_seeders, trackers_answered, known_to_tracker FROM checks").fetchall()

    try:
        live = fetch_live_status(DEFAULT_LIVE_STATUS_URL)
    except Exception as exc:  # noqa: BLE001 - the report is still useful without a comparison
        print(f"Live status unavailable: {exc}")
        live = None
    by_key = {item.key: item for item in candidates}
    rows = [row for row in rows if row[0] in by_key]
    zero_rows = [row for row in rows if row[2] == 0]
    sample_rows = [row for row in rows if row[2] > 0]
    dead = {row[0] for row in zero_rows if row[1] == "dead"}
    catalog_bytes = catalog.stat().st_size
    report = {
        "generated_at": now,
        "catalog": {"records": scanned["records"], "bytes": catalog_bytes, "active_items": scanned["active"]},
        "trackers": status,
        "run": outcome,
        "zeros": {
            "total": len(zeros), "checked": len(zero_rows), "confirmed_dead": len(dead),
            "revived": sum(row[1] == "alive" for row in zero_rows),
            "unverified": len(zeros) - len(zero_rows),
            "dead_never_known_to_a_tracker": sum(row[1] == "dead" and not row[5] for row in zero_rows),
        },
        "nonzero": {
            "total": len(others), "sample": len(sample), "checked": len(sample_rows),
            "alive": sum(row[1] == "alive" for row in sample_rows),
            "suspect": sum(row[1] == "suspect" for row in sample_rows),
            "suspect_never_known_to_a_tracker": sum(row[1] == "suspect" and not row[5] for row in sample_rows),
            "suspect_by_source_count": {
                label: {"checked": len(band), "suspect": sum(row[1] == "suspect" for row in band)}
                for label, low, high in (("1-2", 1, 2), ("3-9", 3, 9), ("10+", 10, 10**9))
                for band in [[row for row in sample_rows if low <= row[2] <= high]]
            },
        },
        "live": None if live is None else {k: live.get(k) for k in ("release_id", "item_count", "counts_by_scope")},
        "projection": {
            "no_filter": project(scanned, set(), live, catalog_bytes),
            "confirmed_dead_removed": project(scanned, dead, live, catalog_bytes),
            "all_zeros_removed": project(scanned, {item.key for item in zeros}, live, catalog_bytes),
        },
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
