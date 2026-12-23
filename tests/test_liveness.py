from __future__ import annotations

import json
import socket
import struct
import threading
from pathlib import Path

import pytest
import yaml

import jtorrent_backend.builder as builder
import jtorrent_backend.liveness as liveness_module
from jtorrent_backend.catalog import CatalogStore
from jtorrent_backend.historical import open_catalog
from jtorrent_backend.liveness import (
    ALIVE, DEAD, REASON_SOURCE_ZERO, REASON_TWO_CHECKS, SUSPECT, UNVERIFIED,
    Candidate, LivenessStore, catalog_candidates, decide, order_candidates, recheck, usable_trackers,
)
from jtorrent_backend.models import TorrentItem
from jtorrent_backend.tracker_scrape import ScrapeResult, TrackerError, UdpTracker, parse_connect_reply, parse_scrape_reply

NOW = "2026-12-22T12:00:00Z"
DAY6 = "2026-12-28T11:59:59Z"
DAY7 = "2026-12-29T12:00:00Z"


def item(number: int, seeders: int | None, source: str = "tpb") -> TorrentItem:
    return TorrentItem.from_mapping({
        "title": f"Item {number}", "source_id": source, "source_name": source, "category": "general",
        "infohash": f"{number:040x}", "magnet": f"magnet:?xt=urn:btih:{number:040x}",
        "seeders": seeders, "policy_scope": "third-party-unverified",
    })


def key(number: int) -> str:
    return f"infohash:{number:040x}"


def stored(store: CatalogStore) -> dict[str, int | None]:
    return {row[0]: json.loads(row[1])["seeders"] for row in store.connection.execute("SELECT dedupe_key, payload_json FROM records")}


class FakeTracker:
    """Answers from a table. An unknown hash gets 0, as a real tracker does."""

    def __init__(self, name: str, seeders: dict[str, int] | None = None, *, fail: bool = False, address: str | None = None):
        self.name, self.seeders, self.fail, self.address, self.calls = name, seeders or {}, fail, address or name, 0

    def resolve(self) -> str:
        return self.address

    def scrape(self, hashes):
        self.calls += 1
        if self.fail:
            raise TrackerError("timed out")
        return [ScrapeResult(self.seeders.get(value, 0), 0, 0) for value in hashes]


@pytest.fixture
def liveness(tmp_path: Path):
    with LivenessStore(tmp_path / "liveness.sqlite") as store:
        yield store


@pytest.fixture
def catalog(tmp_path: Path, liveness: LivenessStore):
    with CatalogStore(tmp_path / "catalog.sqlite", liveness) as store:
        yield store


# Intake

def test_new_item_without_seeders_is_skipped_until_it_has_some(catalog: CatalogStore) -> None:
    catalog.merge([item(1, 0), item(2, 4), item(3, None)], NOW, filter_dead=True)
    assert stored(catalog) == {key(2): 4, key(3): None}
    catalog.merge([item(1, 2)], DAY7, filter_dead=True)
    assert stored(catalog)[key(1)] == 2


def test_existing_item_that_drops_to_zero_is_kept_at_intake(catalog: CatalogStore) -> None:
    catalog.merge([item(1, 5)], NOW, filter_dead=True)
    catalog.merge([item(1, 0)], DAY7, filter_dead=True)
    assert stored(catalog) == {key(1): 0}


def test_filter_off_keeps_todays_behaviour(tmp_path: Path, catalog: CatalogStore) -> None:
    rows = [item(1, 0), item(2, 4), item(3, None)]
    with CatalogStore(tmp_path / "plain.sqlite") as plain:
        plain.merge(rows, NOW)
        catalog.merge(rows, NOW)
        assert stored(plain) == stored(catalog) == {key(1): 0, key(2): 4, key(3): None}


# Dead list

def mark_dead(liveness: LivenessStore, number: int, seeders: int = 0, now: str = NOW) -> None:
    verdict = decide(seeders, [0, 0], "2026-01-01T00:00:00Z", now)
    liveness.record([(Candidate(key(number), "tpb", seeders), verdict, [ScrapeResult(0, 0, 0)] * 2)], now, dry_run=False)


def test_dead_items_leave_the_build_but_stay_in_the_catalog(catalog: CatalogStore, liveness: LivenessStore) -> None:
    catalog.merge([item(1, 0), item(2, 4)], NOW)
    mark_dead(liveness, 1)
    assert [row.infohash for row in catalog.iter_active({"tpb"})] == [f"{2:040x}"]
    assert catalog.count() == 2


def test_listed_item_is_refused_until_a_source_reports_a_seeder(catalog: CatalogStore, liveness: LivenessStore) -> None:
    mark_dead(liveness, 1)
    catalog.merge([item(1, 0)], DAY7, filter_dead=True)
    catalog.merge([item(1, None)], DAY7, filter_dead=True)
    assert catalog.count() == 0 and liveness.is_dead(key(1))
    catalog.merge([item(1, 1)], DAY7, filter_dead=True)
    assert stored(catalog) == {key(1): 1} and not liveness.is_dead(key(1))


def test_another_source_brings_a_listed_item_back(catalog: CatalogStore, liveness: LivenessStore) -> None:
    mark_dead(liveness, 1)
    catalog.merge([item(1, None, "archive")], DAY7)
    assert stored(catalog) == {key(1): None} and not liveness.is_dead(key(1))


def test_old_snapshot_does_not_bring_a_listed_item_back(catalog: CatalogStore, liveness: LivenessStore) -> None:
    mark_dead(liveness, 1)
    catalog.begin_snapshot({"id": "s", "name": "S", "source_id": "tpb", "snapshot_date": "2020-01-01",
                            "provenance_url": "https://example.org", "archive_url": "https://example.org"}, NOW)
    catalog.merge_snapshot([item(1, 9), item(2, 9)], snapshot_id="s", observed_at="2020-01-01T00:00:00Z")
    assert set(stored(catalog)) == {key(2)} and liveness.is_dead(key(1))


def test_historical_import_uses_the_dead_list_when_there_is_one(tmp_path: Path) -> None:
    with open_catalog(tmp_path / "catalog.sqlite") as store:
        assert store.liveness is None
    with LivenessStore(tmp_path / "liveness.sqlite") as store:
        mark_dead(store, 1)
    with open_catalog(tmp_path / "catalog.sqlite") as store:
        assert store.liveness.is_dead(key(1))


def test_dead_list_survives_a_restart(tmp_path: Path) -> None:
    with LivenessStore(tmp_path / "l.sqlite") as store:
        mark_dead(store, 1)
    with LivenessStore(tmp_path / "l.sqlite") as store:
        assert store.is_dead(key(1))


# Rules

@pytest.mark.parametrize(("source", "answers", "since", "now", "state", "reason"), [
    (0, [0, 0], None, NOW, DEAD, REASON_SOURCE_ZERO),
    (0, [0, 3], None, NOW, ALIVE, None),
    (9, [0, 1], NOW, DAY7, ALIVE, None),
    (0, [0], None, NOW, UNVERIFIED, None),
    (0, [], NOW, DAY7, UNVERIFIED, None),
    (5, [0], NOW, DAY7, UNVERIFIED, None),
    (5, [0, 0], None, NOW, SUSPECT, None),
    (5, [0, 0], NOW, DAY6, SUSPECT, None),
    (5, [0, 0], NOW, DAY7, DEAD, REASON_TWO_CHECKS),
])
def test_rules(source, answers, since, now, state, reason) -> None:
    verdict = decide(source, answers, since, now)
    assert (verdict.state, verdict.reason) == (state, reason)


# Recheck

def run(liveness, candidates, trackers, now=NOW, **options):
    return recheck(liveness, order_candidates(candidates, liveness.check_times(), now), trackers, now, **options)


def test_recheck_lists_dead_items_and_stores_new_counts(catalog: CatalogStore, liveness: LivenessStore) -> None:
    catalog.merge([item(1, 0), item(2, 0), item(3, 5), item(4, None)], NOW)
    candidates = list(catalog_candidates(catalog.connection, {"tpb"}))
    assert {row.key for row in candidates} == {key(1), key(2), key(3)}
    trackers = [FakeTracker("a", {f"{2:040x}": 7}), FakeTracker("b")]
    report = run(liveness, candidates, trackers, on_alive=catalog.update_seeders)
    assert report["counts"] == {"dead": 1, "revived": 1, "suspect": 1}
    assert stored(catalog) == {key(1): 0, key(2): 7, key(3): 5, key(4): None}
    assert liveness.is_dead(key(1)) and not liveness.is_dead(key(3))


def test_second_check_after_seven_days_lists_a_suspect(liveness: LivenessStore) -> None:
    rows, trackers = [Candidate(key(1), "tpb", 5)], [FakeTracker("a"), FakeTracker("b")]
    assert run(liveness, rows, trackers)["counts"] == {"suspect": 1}
    assert run(liveness, rows, trackers, DAY6)["checked"] == 0
    assert run(liveness, rows, trackers, DAY7)["counts"] == {"dead": 1}


def test_a_live_answer_between_checks_restarts_the_seven_days(liveness: LivenessStore) -> None:
    rows, dead = [Candidate(key(1), "tpb", 5)], [FakeTracker("a"), FakeTracker("b")]
    run(liveness, rows, dead)
    run(liveness, rows, [FakeTracker("a", {f"{1:040x}": 1}), FakeTracker("b")], DAY7)
    assert run(liveness, rows, dead, "2027-01-10T00:00:00Z")["counts"] == {"suspect": 1}


@pytest.mark.parametrize("trackers", [
    [], [FakeTracker("a")], [FakeTracker("a", fail=True), FakeTracker("b", fail=True)], [FakeTracker("a"), FakeTracker("b", fail=True)],
])
def test_failures_or_a_single_tracker_never_list_anything(liveness: LivenessStore, trackers) -> None:
    run(liveness, [Candidate(key(1), "tpb", 0)], trackers)
    assert liveness.dead_count() == 0 and liveness.check_times() == {}


def test_a_tracker_can_bring_a_listed_item_back(liveness: LivenessStore) -> None:
    mark_dead(liveness, 1)
    run(liveness, [Candidate(key(1), "tpb", 0)], [FakeTracker("a", {f"{1:040x}": 2}), FakeTracker("b")], DAY7)
    assert not liveness.is_dead(key(1))


def test_a_failing_tracker_is_dropped_and_the_budget_is_respected(liveness: LivenessStore) -> None:
    rows = [Candidate(key(n), "tpb", 0) for n in range(1, 74 * 8)]
    bad = FakeTracker("bad", fail=True)
    report = run(liveness, rows, [FakeTracker("a"), FakeTracker("b"), bad], max_failures=3, batches_per_round=2)
    assert "bad" in report["dropped_trackers"] and bad.calls == 3 and report["counts"]["dead"] == len(rows)
    assert recheck(liveness, rows, [FakeTracker("a"), FakeTracker("b")], NOW, budget_seconds=0)["checked"] == 0


def test_dry_run_lists_nothing_and_a_real_run_settles_it(liveness: LivenessStore) -> None:
    rows, trackers = [Candidate(key(1), "tpb", 0), Candidate(key(2), "tpb", 5)], [FakeTracker("a"), FakeTracker("b")]
    assert run(liveness, rows, trackers, dry_run=True)["counts"] == {"dead": 1, "suspect": 1}
    assert liveness.dead_count() == 0
    assert run(liveness, rows, trackers, DAY6)["counts"] == {"dead": 1}
    assert liveness.is_dead(key(1))


def test_items_over_the_cap_stay_and_are_listed_by_a_later_run(liveness: LivenessStore) -> None:
    rows, trackers = [Candidate(key(n), "tpb", 0) for n in range(1, 6)], [FakeTracker("a"), FakeTracker("b")]
    report = run(liveness, rows, trackers, max_new_dead=2)
    assert report["counts"] == {"dead": 2, "waiting": 3} and liveness.dead_count() == 2
    # No seven-day wait for the rest, and items already listed do not use up the cap.
    assert run(liveness, rows, trackers, DAY6, max_new_dead=2)["counts"] == {"dead": 2, "waiting": 1}
    assert run(liveness, rows, trackers, DAY7, max_new_dead=0)["counts"] == {"dead": 2, "waiting": 1}
    assert liveness.dead_count() == 4


def test_a_waiting_suspect_keeps_its_first_check(liveness: LivenessStore) -> None:
    rows, trackers = [Candidate(key(1), "tpb", 5)], [FakeTracker("a"), FakeTracker("b")]
    run(liveness, rows, trackers)
    assert run(liveness, rows, trackers, DAY7, max_new_dead=0)["counts"] == {"waiting": 1}
    assert run(liveness, rows, trackers, DAY7, max_new_dead=1)["counts"] == {"dead": 1}


@pytest.mark.parametrize(("options", "expected"), [({}, 2), ({"max_new_dead_percent": 50}, 10)])
def test_the_cap_is_a_share_of_the_items_still_in_the_build(catalog: CatalogStore, liveness: LivenessStore, monkeypatch, options, expected) -> None:
    catalog.merge([item(n, 0) for n in range(1, 21)] + [item(n, 9) for n in range(21, 25)], NOW)
    for n in range(1, 5):
        mark_dead(liveness, n)
    good = {f"{n:040x}": 9 for n in range(21, 25)}
    fakes = [FakeTracker("a", good), FakeTracker("b", good)]
    for fake in fakes:
        fake.close = lambda: None
    monkeypatch.setattr(liveness_module, "make_trackers", lambda _names: fakes)
    report = liveness_module.recheck_catalog(catalog, liveness, {"tpb"}, options, NOW)
    assert report["new_dead"] == report["max_new_dead"] == expected
    assert liveness.dead_count() == 4 + expected


def test_order_is_zeros_first_then_oldest() -> None:
    rows = [Candidate(key(1), "tpb", 5, "2026-01-01"), Candidate(key(2), "tpb", 0, "2026-09-01"), Candidate(key(3), "tpb", 0, "2026-08-01"),
            Candidate("url:https://example.org/x", "tpb", 0)]
    assert [row.key for row in order_candidates(rows, {}, NOW)] == [key(3), key(2), key(1)]


def test_trackers_must_see_the_control_items_and_be_different_servers() -> None:
    controls = [f"{n:040x}" for n in range(1, 11)]
    good = dict.fromkeys(controls, 9)
    trackers = [FakeTracker("a", good), FakeTracker("alias", good, address="a"), FakeTracker("zeros"), FakeTracker("down", fail=True), FakeTracker("b", good)]
    usable, status = usable_trackers(trackers, controls)
    assert [tracker.name for tracker in usable] == ["a", "b"]
    assert "same server" in status["alias"] and "only 0 of 10" in status["zeros"] and "timed out" in status["down"]
    assert usable_trackers(trackers, [])[0] == []


# UDP protocol

@pytest.mark.parametrize("data", [
    b"", b"\0" * 7, struct.pack(">II", 2, 8) + b"\0" * 24, struct.pack(">II", 2, 7) + b"\0" * 23, struct.pack(">II", 2, 7) + b"\0" * 12,
    struct.pack(">II", 1, 7) + b"\0" * 24, struct.pack(">II", 3, 7) + b"busy", struct.pack(">II", 2, 7) + b"\xff" * 24,
])
def test_malformed_scrape_replies_are_failures(data: bytes) -> None:
    with pytest.raises(TrackerError):
        parse_scrape_reply(data, 7, 2)


def test_malformed_connect_replies_are_failures() -> None:
    assert parse_connect_reply(struct.pack(">IIQ", 0, 7, 99), 7) == 99
    for data in (b"", struct.pack(">IIQ", 0, 8, 99), struct.pack(">IIQ", 3, 7, 99)):
        with pytest.raises(TrackerError):
            parse_connect_reply(data, 7)


@pytest.fixture
def udp_server():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(5)
    actions: list[int] = []
    behaviour = {"scrape": "ok"}

    def serve() -> None:
        while True:
            try:
                data, peer = server.recvfrom(4096)
            except OSError:
                return
            _connection, action, transaction = struct.unpack(">QII", data[:16])
            actions.append(action)
            if action == 0:
                server.sendto(struct.pack(">IIQ", 0, transaction, 42), peer)
            elif behaviour["scrape"] == "ok":
                server.sendto(struct.pack(">II", 2, transaction ^ 1) + b"\0" * 12, peer)  # stale reply, must be ignored
                rows = [data[i:i + 20] for i in range(16, len(data), 20)]
                server.sendto(struct.pack(">II", 2, transaction) + b"".join(struct.pack(">III", r[-1], 1, 2) for r in rows), peer)
            elif behaviour["scrape"] == "garbage":
                server.sendto(struct.pack(">II", 2, transaction) + b"\0" * 5, peer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield server.getsockname()[1], actions, behaviour
    server.close()


def test_client_only_connects_and_scrapes(udp_server) -> None:
    port, actions, behaviour = udp_server
    tracker = UdpTracker("127.0.0.1", port, timeout=0.3, min_interval=0)
    assert [row.seeders for row in tracker.scrape([f"{5:040x}", f"{0:040x}"])] == [5, 0]
    tracker.scrape([f"{1:040x}"])
    assert actions == [0, 2, 2]  # connect once, then scrape; action 1 (announce) is never sent
    for mode in ("garbage", "silent"):
        behaviour["scrape"] = mode
        with pytest.raises(TrackerError):
            tracker.scrape([f"{1:040x}"])
    tracker.close()


# Whole build

@pytest.mark.parametrize("enabled", [False, True])
def test_build_with_filter_on_and_off(tmp_path: Path, monkeypatch, enabled: bool) -> None:
    class Adapter:
        def __init__(self, source, http):
            self.warnings: list[str] = []

        def fetch(self):
            return iter([item(1, 0), item(2, 3), item(3, None)])

    def no_network(*_args, **_kwargs):
        if not enabled:
            raise AssertionError("the filter must not run when it is off")
        raise RuntimeError("no trackers in tests")

    monkeypatch.setitem(builder.SOURCE_TYPES, "fake", Adapter)
    monkeypatch.setattr(builder, "recheck_catalog", no_network)
    config = {
        "settings": {
            "output_dir": str(tmp_path / "public"), "base_url": "https://example.org",
            "state": {"enabled": True, "path": str(tmp_path / "state" / "catalog.sqlite")},
            "output": {"v4_only": True, "search_v4": {"enabled": True}},
        },
        "sources": [{"id": "tpb", "name": "T", "type": "fake", "enabled": True, "required": False,
                     "policy_scope": "third-party-unverified", "liveness_filter": enabled}],
    }
    path = tmp_path / "sources.yml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    manifest = builder.build_index(path)
    assert manifest["item_count"] == (2 if enabled else 3)
    assert (tmp_path / "state" / "liveness.sqlite").exists() is enabled
    # A failed recheck is a warning. It neither blocks the build nor removes anything.
    assert any("recheck stopped early" in warning for warning in manifest["warnings"]) is enabled
