"""Keep dead torrents out of the index.

Only sources with ``liveness_filter: true`` are affected. State lives in a small
file next to the catalog, so checking never changes the catalog itself.

An unknown seeder count is never treated as dead, and a tracker that fails to
answer is never evidence of anything.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from .tracker_scrape import MAX_HASHES_PER_PACKET, ScrapeResult, TrackerError, UdpTracker

INFOHASH_KEY_RE = re.compile(r"^infohash:([0-9a-f]{40})$")
MIN_TRACKERS = 2
RECHECK_DAYS = 7
DEFAULT_BUDGET_SECONDS = 15 * 60
DEFAULT_MAX_NEW_DEAD_PERCENT = 10
DEFAULT_TRACKERS = (
    "tracker.opentrackr.org:1337",
    "open.stealth.si:80",
    "tracker.torrent.eu.org:451",
    "open.demonii.com:1337",
    "tracker.dler.org:6969",
)

ALIVE = "alive"
DEAD = "dead"
SUSPECT = "suspect"
UNVERIFIED = "unverified"
WAITING = "waiting"

REASON_SOURCE_ZERO = "source-zero-and-trackers-zero"
REASON_TWO_CHECKS = "trackers-zero-twice"


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Candidate:
    key: str
    source_id: str
    seeders: int
    last_seen: str = ""

    @property
    def infohash(self) -> str:
        return self.key.removeprefix("infohash:")


@dataclass(frozen=True)
class Verdict:
    state: str
    reason: str | None = None
    seeders: int | None = None
    zero_since: str | None = None


def decide(source_seeders: int, tracker_seeders: Sequence[int], zero_since: str | None, now: str) -> Verdict:
    """Apply the rules to one item. ``tracker_seeders`` holds only trackers that answered."""
    if any(count > 0 for count in tracker_seeders):
        return Verdict(ALIVE, seeders=max(tracker_seeders))
    if len(tracker_seeders) < MIN_TRACKERS:
        return Verdict(UNVERIFIED, zero_since=zero_since)
    first_zero = zero_since or now
    if source_seeders == 0:
        return Verdict(DEAD, REASON_SOURCE_ZERO, zero_since=first_zero)
    if parse_time(now) - parse_time(first_zero) >= timedelta(days=RECHECK_DAYS):
        return Verdict(DEAD, REASON_TWO_CHECKS, zero_since=first_zero)
    return Verdict(SUSPECT, zero_since=first_zero)


class LivenessStore:
    """The dead list and the last tracker check of each item."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS dead_items (
                dedupe_key TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                first_dead TEXT NOT NULL,
                last_checked TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checks (
                dedupe_key TEXT PRIMARY KEY,
                checked_at TEXT,
                state TEXT NOT NULL,
                source_seeders INTEGER,
                tracker_seeders INTEGER,
                trackers_answered INTEGER NOT NULL,
                known_to_tracker INTEGER NOT NULL,
                zero_since TEXT
            );
            """
        )
        self.connection.commit()
        self._dead = {row[0] for row in self.connection.execute("SELECT dedupe_key FROM dead_items")}

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> "LivenessStore":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def is_dead(self, key: str) -> bool:
        return key in self._dead

    def dead_items(self) -> Iterator[Candidate]:
        rows = self.connection.execute("SELECT dedupe_key, source_id FROM dead_items ORDER BY last_checked").fetchall()
        return (Candidate(key, source_id, 0) for key, source_id in rows)

    def dead_count(self) -> int:
        return len(self._dead)

    def revive(self, keys: Iterable[str]) -> None:
        """Take items off the dead list. They go to the front of the next recheck."""
        keys = [(key,) for key in keys if key in self._dead]
        with self.connection:
            self.connection.executemany("DELETE FROM dead_items WHERE dedupe_key = ?", keys)
            self.connection.executemany("UPDATE checks SET checked_at = NULL WHERE dedupe_key = ?", keys)
        self._dead.difference_update(key for (key,) in keys)

    def check_times(self) -> dict[str, tuple[str | None, str | None]]:
        # A dry run can find an item dead without listing it. Treat it as due, so a real run settles it.
        rows = self.connection.execute(
            "SELECT c.dedupe_key, CASE WHEN c.state = 'dead' AND d.dedupe_key IS NULL THEN NULL ELSE c.checked_at END, "
            "c.zero_since FROM checks c LEFT JOIN dead_items d ON d.dedupe_key = c.dedupe_key"
        )
        return {key: (checked_at, zero_since) for key, checked_at, zero_since in rows}

    def record(self, rows: Sequence[tuple[Candidate, Verdict, Sequence[ScrapeResult]]], now: str, *, dry_run: bool) -> None:
        """Save checks. A dry run keeps the evidence but leaves the dead list alone."""
        # Too few answers is not a check, and an item over the cap waits: keep the older evidence so both stay due.
        rows = [row for row in rows if row[1].state not in (UNVERIFIED, WAITING)]
        with self.connection:
            self.connection.executemany(
                "INSERT OR REPLACE INTO checks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        item.key, now, verdict.state, item.seeders,
                        max(answer.seeders for answer in answers), len(answers),
                        int(any(answer.seeders or answer.leechers or answer.completed for answer in answers)),
                        verdict.zero_since,
                    )
                    for item, verdict, answers in rows
                ],
            )
            if dry_run:
                return
            dead = [(i.key, i.source_id, v.reason, now, now) for i, v, _ in rows if v.state == DEAD]
            self.connection.executemany(
                "INSERT INTO dead_items VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(dedupe_key) DO UPDATE SET last_checked = excluded.last_checked",
                dead,
            )
            alive = [(i.key,) for i, v, _ in rows if v.state == ALIVE]
            self.connection.executemany("DELETE FROM dead_items WHERE dedupe_key = ?", alive)
        self._dead.update(row[0] for row in dead)
        self._dead.difference_update(key for (key,) in alive)


def order_candidates(
    candidates: Iterable[Candidate],
    checks: dict[str, tuple[str | None, str | None]],
    now: str,
    *,
    recheck_days: int = RECHECK_DAYS,
) -> list[Candidate]:
    """Zeros first, then the oldest evidence. Anything checked in the last week waits."""
    cutoff = parse_time(now) - timedelta(days=recheck_days)
    due = []
    for item in candidates:
        if not INFOHASH_KEY_RE.fullmatch(item.key):
            continue
        checked_at = checks.get(item.key, (None, None))[0]
        if checked_at and parse_time(checked_at) > cutoff:
            continue
        due.append((item.seeders != 0, checked_at or "", item.last_seen, item.key, item))
    due.sort(key=lambda row: row[:4])
    return [row[4] for row in due]


def usable_trackers(
    trackers: Iterable[UdpTracker], controls: Sequence[str], *, minimum_ratio: float = 0.2
) -> tuple[list[UdpTracker], dict[str, str]]:
    """Keep trackers that report seeders for well-seeded items.

    A tracker that answers 0 for everything would otherwise look like proof that
    everything is dead. Two names for the same address count once.
    """
    controls = list(controls)[:MAX_HASHES_PER_PACKET]
    trackers = list(trackers)
    status: dict[str, str] = {}
    usable: list[UdpTracker] = []
    addresses: set[str] = set()

    def probe(tracker: UdpTracker) -> tuple[str, int]:
        return tracker.resolve(), sum(row.seeders > 0 for row in tracker.scrape(controls))

    if not controls or not trackers:
        return [], {tracker.name: "not tried: no control items" for tracker in trackers}
    with ThreadPoolExecutor(len(trackers)) as pool:
        futures = [(tracker, pool.submit(probe, tracker)) for tracker in trackers]
        for tracker, future in futures:
            try:
                address, seen = future.result()
            except TrackerError as exc:
                status[tracker.name] = f"skipped: {exc}"
                continue
            if address in addresses:
                status[tracker.name] = "skipped: same server as another tracker"
            elif seen < max(1, minimum_ratio * len(controls)):
                status[tracker.name] = f"skipped: saw only {seen} of {len(controls)} control items"
            else:
                addresses.add(address)
                usable.append(tracker)
                status[tracker.name] = f"used: saw {seen} of {len(controls)} control items"
    return usable, status


def recheck(
    store: LivenessStore,
    candidates: Sequence[Candidate],
    trackers: Sequence[UdpTracker],
    now: str,
    *,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    dry_run: bool = False,
    on_alive: Callable[[list[tuple[str, int]]], None] | None = None,
    batches_per_round: int = 10,
    max_failures: int = 5,
    max_new_dead: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Scrape the candidates in order until done or out of time. Progress is saved every round.

    ``max_new_dead`` limits how many items join the dead list. The rest wait for a later run.
    """
    zero_since = {key: value[1] for key, value in store.check_times().items()}
    counts: Counter[str] = Counter()
    answered: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    dropped: dict[str, str] = {}
    active = list(trackers)
    started = clock()
    position = 0
    new_dead = 0
    round_size = MAX_HASHES_PER_PACKET * max(1, batches_per_round)

    def ask(tracker: UdpTracker, rows: Sequence[Candidate]) -> dict[str, ScrapeResult]:
        answers: dict[str, ScrapeResult] = {}
        for offset in range(0, len(rows), MAX_HASHES_PER_PACKET):
            if clock() - started >= budget_seconds:
                break
            batch = rows[offset:offset + MAX_HASHES_PER_PACKET]
            try:
                results = tracker.scrape([item.infohash for item in batch])
            except TrackerError as exc:
                failures[tracker.name] += 1
                if failures[tracker.name] >= max_failures:
                    dropped[tracker.name] = str(exc)
                    break
                continue
            failures[tracker.name] = 0
            answered[tracker.name] += len(batch)
            answers.update((item.key, result) for item, result in zip(batch, results))
        return answers

    with ThreadPoolExecutor(max(1, len(active))) as pool:
        # One tracker can never meet the two-tracker rule, so stop rather than waste requests.
        while position < len(candidates) and len(active) >= MIN_TRACKERS and clock() - started < budget_seconds:
            rows = candidates[position:position + round_size]
            replies = list(pool.map(lambda tracker: ask(tracker, rows), active))
            judged = []
            for item in rows:
                answers = [reply[item.key] for reply in replies if item.key in reply]
                verdict = decide(item.seeders, [a.seeders for a in answers], zero_since.get(item.key), now)
                if verdict.state == DEAD and not store.is_dead(item.key):
                    if max_new_dead is not None and new_dead >= max_new_dead:
                        verdict = Verdict(WAITING)
                    else:
                        new_dead += 1
                revived = verdict.state == ALIVE and (item.seeders == 0 or store.is_dead(item.key))
                counts["revived" if revived else verdict.state] += 1
                judged.append((item, verdict, answers))
            store.record(judged, now, dry_run=dry_run)
            if on_alive and not dry_run:
                on_alive([(i.key, int(v.seeders or 0)) for i, v, _ in judged if v.state == ALIVE])
            position += len(rows)
            active = [tracker for tracker in active if tracker.name not in dropped]
    return {
        "candidates": len(candidates),
        "checked": position,
        "not_reached": len(candidates) - position,
        "counts": dict(counts),
        "new_dead": new_dead,
        "max_new_dead": max_new_dead,
        "answers_by_tracker": dict(answered),
        "dropped_trackers": dropped,
        "seconds": round(clock() - started, 1),
    }


def source_ids(source_id: str | None, mirrors: Iterable[dict[str, Any]]) -> set[str]:
    values = {str(source_id)} if source_id else set()
    values.update(str(mirror["source_id"]) for mirror in mirrors if mirror.get("source_id"))
    return values


CATALOG_COLUMNS = (
    "dedupe_key, last_seen, json_extract(payload_json, '$.seeders'), json_extract(payload_json, '$.source_id'), "
    "json_extract(payload_json, '$.mirrors'), json_extract(payload_json, '$.policy_scope')"
)


def catalog_candidates(connection: sqlite3.Connection, filtered_sources: set[str]) -> Iterator[Candidate]:
    """Items that only filtered sources list and that report a seeder count."""
    for key, last_seen, seeders, source_id, mirrors, _scope in connection.execute(f"SELECT {CATALOG_COLUMNS} FROM records"):
        if seeders is None:
            continue
        ids = source_ids(source_id, json.loads(mirrors or "[]"))
        if ids and ids <= filtered_sources:
            yield Candidate(key, str(source_id or sorted(ids)[0]), int(seeders), str(last_seen or ""))


def pick_controls(candidates: Iterable[Candidate]) -> list[str]:
    """The best-seeded items, used to prove that a tracker really reports counts."""
    rows = [item for item in candidates if item.seeders > 0 and INFOHASH_KEY_RE.fullmatch(item.key)]
    rows.sort(key=lambda item: (-item.seeders, item.key))
    return [item.infohash for item in rows[:MAX_HASHES_PER_PACKET]]


def make_trackers(names: Iterable[str]) -> list[UdpTracker]:
    trackers = []
    for name in names:
        host, _, port = str(name).rpartition(":")
        if not host or not port.isdigit():
            raise ValueError(f"Tracker must be host:port, got {name!r}")
        trackers.append(UdpTracker(host, int(port)))
    return trackers


def recheck_catalog(catalog: Any, liveness: LivenessStore, filtered_sources: set[str], options: dict[str, Any], now: str) -> dict[str, Any]:
    """Recheck before a build and update the dead list and the stored counts."""
    in_catalog = list(catalog_candidates(catalog.connection, filtered_sources))
    known = {item.key for item in in_catalog}
    pool = in_catalog + [item for item in liveness.dead_items() if item.key not in known]
    # A share, not a fixed number, so the cap stays inside the publish gate as the listed items leave.
    in_build = sum(not liveness.is_dead(item.key) for item in in_catalog)
    max_new_dead = int(in_build * float(options.get("max_new_dead_percent", DEFAULT_MAX_NEW_DEAD_PERCENT)) / 100)
    trackers = make_trackers(options.get("trackers") or DEFAULT_TRACKERS)
    try:
        usable, status = usable_trackers(trackers, pick_controls(in_catalog))
        report = recheck(
            liveness, order_candidates(pool, liveness.check_times(), now), usable, now,
            budget_seconds=float(options.get("budget_seconds", DEFAULT_BUDGET_SECONDS)),
            on_alive=catalog.update_seeders,
            max_new_dead=max_new_dead,
        )
    finally:
        for tracker in trackers:
            tracker.close()
    report["trackers"] = status
    return report
