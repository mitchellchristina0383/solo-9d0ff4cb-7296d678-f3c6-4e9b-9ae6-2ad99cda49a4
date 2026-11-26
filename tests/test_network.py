from __future__ import annotations

import random
import sys
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.network import NetworkEngine  # noqa: E402


class FakeClock:
    def __init__(self, value: int = 0) -> None:
        self.value = value

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += ms


def make_engine() -> tuple[NetworkEngine, FakeClock]:
    clock = FakeClock(1_000)
    return NetworkEngine(now_func=clock), clock


def reached_component(engine: NetworkEngine, source: str) -> set[str]:
    snapshot = engine.snapshot()
    adjacency: dict[str, set[str]] = defaultdict(set)
    for link in snapshot["links"]:
        if link["state"] == "forwarding":
            adjacency[link["source"]].add(link["target"])
            adjacency[link["target"]].add(link["source"])
    seen = {source}
    stack = [source]
    while stack:
        node = stack.pop()
        for neighbor in adjacency[node]:
            if neighbor not in seen:
                seen.add(neighbor)
                stack.append(neighbor)
    return seen


def assert_forest_and_probe_matches(engine: NetworkEngine) -> None:
    snapshot = engine.snapshot()
    assert snapshot["topology"]["loop_free"] is True

    parent = {switch["id"]: switch["id"] for switch in snapshot["switches"]}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for link in snapshot["links"]:
        if link["state"] != "forwarding":
            continue
        a, b = find(link["source"]), find(link["target"])
        assert a != b, f"forwarding cycle at {link['id']}"
        parent[b] = a

    for source in ("s1", "s2", "s3", "s4"):
        probe = engine.send_broadcast(source)
        expected = reached_component(engine, source)
        assert set(probe["reached"]) == expected
        assert probe["loop_free"] is True


def test_initial_ring_blocks_designated_backup_and_broadcast_reaches_all() -> None:
    engine, _ = make_engine()
    snapshot = engine.snapshot()

    states = {link["id"]: link["state"] for link in snapshot["links"]}
    assert states == {"l12": "forwarding", "l23": "forwarding", "l34": "forwarding", "l41": "blocked"}
    assert snapshot["topology"]["loop_free"] is True

    probe = engine.send_broadcast("s1")
    assert set(probe["reached"]) == {"s1", "s2", "s3", "s4"}
    assert set(probe["forwarding_link_ids"]) == {"l12", "l23", "l34"}
    assert "l41" not in probe["forwarding_link_ids"]


def test_unplug_stops_immediately_then_backup_opens_at_original_deadline() -> None:
    engine, clock = make_engine()
    engine.set_delays("l41", open_delay_ms=5000, block_delay_ms=2000)
    engine.set_delays("l23", open_delay_ms=3000)

    snapshot = engine.unplug("l23")
    l23 = next(link for link in snapshot["links"] if link["id"] == "l23")
    assert l23["state"] == "down"

    backup_command = next(command for command in snapshot["commands"] if command["link_id"] == "l41")
    assert backup_command["status"] == "pending"
    assert backup_command["execute_at_clock_ms"] == 5000

    probe = engine.send_broadcast("s1")
    assert set(probe["reached"]) == {"s1", "s2"}
    assert set(probe["unreached"]) == {"s3", "s4"}

    clock.advance(4999)
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "blocked"

    clock.advance(1)
    executed = engine.process_due_commands()
    assert any(command["id"] == backup_command["id"] and command["result"] == "forwarding" for command in executed)
    assert engine._link_locked("l41")["state"] == "forwarding"

    probe = engine.send_broadcast("s2")
    assert set(probe["reached"]) == {"s1", "s2", "s3", "s4"}
    assert set(probe["forwarding_link_ids"]) == {"l12", "l34", "l41"}
    assert_forest_and_probe_matches(engine)


def test_repair_waits_for_block_delay_then_opens_original_line() -> None:
    engine, clock = make_engine()
    engine.set_delays("l41", open_delay_ms=100, block_delay_ms=2000)
    engine.set_delays("l23", open_delay_ms=3000)

    engine.unplug("l23")
    clock.advance(100)
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "forwarding"

    clock.advance(100)  # t=200 relative drill clock
    snapshot = engine.plug("l23")
    l23 = next(link for link in snapshot["links"] if link["id"] == "l23")
    assert l23["state"] == "blocked"

    block_command = next(
        command
        for command in snapshot["commands"]
        if command["link_id"] == "l41" and command["action"] == "block" and command["status"] == "pending"
    )
    assert block_command["execute_at_clock_ms"] == 2200

    # Before the block deadline the old backup remains forward, while the
    # reinserted original port stays blocked: there is no loop.
    clock.value = engine._start_ms + 2199
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "forwarding"
    assert engine._link_locked("l23")["state"] == "blocked"
    assert engine.snapshot()["topology"]["loop_free"] is True

    clock.value = engine._start_ms + 2200
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "blocked"
    open_command = next(
        command
        for command in engine.snapshot()["commands"]
        if command["link_id"] == "l23" and command["action"] == "open" and command["status"] == "pending"
    )
    assert open_command["execute_at_clock_ms"] == 5200

    clock.value = engine._start_ms + 5200
    engine.process_due_commands()
    final = engine.snapshot()
    states = {link["id"]: link["state"] for link in final["links"]}
    assert states == {"l12": "forwarding", "l23": "forwarding", "l34": "forwarding", "l41": "blocked"}
    assert_forest_and_probe_matches(engine)


def test_replug_during_failover_keeps_original_open_deadline_then_switches_back() -> None:
    engine, clock = make_engine()
    engine.set_delays("l41", open_delay_ms=10_000, block_delay_ms=2_000)
    engine.set_delays("l23", open_delay_ms=1_000)

    engine.unplug("l23")
    open_backup = next(c for c in engine.snapshot()["commands"] if c["link_id"] == "l41")
    assert open_backup["execute_at_clock_ms"] == 10_000

    # Reinsert during the long switchover delay.
    clock.value = engine._start_ms + 1_000
    snapshot = engine.plug("l23")
    assert next(link for link in snapshot["links"] if link["id"] == "l23")["state"] == "blocked"

    # The planner does not race a conflicting original-line open ahead of the
    # already-issued backup command, so its original deadline remains visible.
    assert not any(
        command["status"] == "pending" and command["link_id"] == "l23" and command["action"] == "open"
        for command in snapshot["commands"]
    )
    open_backup = next(command for command in snapshot["commands"] if command["id"] == open_backup["id"])
    assert open_backup["status"] == "pending"
    assert open_backup["execute_at_clock_ms"] == 10_000

    clock.value = engine._start_ms + 9_999
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "blocked"

    clock.value = engine._start_ms + 10_000
    engine.process_due_commands()
    open_backup = next(command for command in engine.snapshot()["commands"] if command["id"] == open_backup["id"])
    assert open_backup["status"] == "executed"
    assert open_backup["result"] == "forwarding"
    assert engine._link_locked("l41")["state"] == "forwarding"

    clock.value = engine._start_ms + 12_000
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "blocked"

    clock.value = engine._start_ms + 13_000
    engine.process_due_commands()
    assert engine._link_locked("l23")["state"] == "forwarding"
    assert engine.snapshot()["topology"]["loop_free"] is True
    probe = engine.send_broadcast("s4")
    assert set(probe["reached"]) == {"s1", "s2", "s3", "s4"}


def test_unplug_and_replug_during_block_delay_honors_block_then_restores() -> None:
    engine, clock = make_engine()
    engine.set_delays("l41", open_delay_ms=100, block_delay_ms=5_000)
    engine.set_delays("l23", open_delay_ms=3_000)

    engine.unplug("l23")
    clock.advance(100)
    engine.process_due_commands()
    assert engine._link_locked("l41")["state"] == "forwarding"

    clock.advance(100)
    engine.plug("l23")
    block_command = next(
        c for c in engine.snapshot()["commands"] if c["link_id"] == "l41" and c["action"] == "block" and c["status"] == "pending"
    )
    original_block_deadline = block_command["execute_at_clock_ms"]
    assert original_block_deadline == 5200

    # Operator changes their mind during the blocking delay, then repairs again.
    clock.value = engine._start_ms + 1_000
    engine.unplug("l23")
    clock.value = engine._start_ms + 2_000
    engine.plug("l23")

    block_command = next(c for c in engine.snapshot()["commands"] if c["id"] == block_command["id"])
    assert block_command["status"] == "pending"
    assert block_command["execute_at_clock_ms"] == original_block_deadline

    clock.value = engine._start_ms + original_block_deadline
    engine.process_due_commands()
    block_command = next(c for c in engine.snapshot()["commands"] if c["id"] == block_command["id"])
    assert block_command["status"] == "executed"
    assert engine._link_locked("l41")["state"] == "blocked"

    # The second plug is still blocked; after the old block job completes the
    # planner safely opens L23 using its configured open delay.
    open_l23 = next(
        c for c in engine.snapshot()["commands"] if c["link_id"] == "l23" and c["action"] == "open" and c["status"] == "pending"
    )
    clock.value = engine._start_ms + open_l23["execute_at_clock_ms"]
    engine.process_due_commands()
    assert engine._link_locked("l23")["state"] == "forwarding"
    assert_forest_and_probe_matches(engine)


def test_delay_change_does_not_reschedule_issued_command() -> None:
    engine, _ = make_engine()
    engine.set_delays("l41", open_delay_ms=5000)
    engine.unplug("l23")
    command = next(c for c in engine.snapshot()["commands"] if c["link_id"] == "l41")
    assert command["execute_at_clock_ms"] == 5000

    engine.set_delays("l41", open_delay_ms=100)
    command = next(c for c in engine.snapshot()["commands"] if c["id"] == command["id"])
    assert command["execute_at_clock_ms"] == 5000
    assert engine._link_locked("l41")["open_delay_ms"] == 100


def test_late_scheduler_anchors_followup_deadline_to_original_deadline() -> None:
    """A late makeup run must not push follow-up deadlines to 'now'.

    Continuous backup re-selection created a block->open chain.  When the
    scheduler arrived late, the follow-up open was re-timed from the late
    processing instant, leaving a link that should already have recovered
    visibly pending and splitting broadcast reachability.
    """

    engine, clock = make_engine()
    for link_id in ("l12", "l23", "l34", "l41"):
        engine.set_delays(link_id, open_delay_ms=1000, block_delay_ms=1000)

    engine.set_backup("l23")  # block L23 due at drill t=1000

    # Scheduler is stalled until drill t=3000; the page poll performs catch-up.
    clock.value = engine._start_ms + 3000
    snapshot = engine.snapshot()

    states = {link["id"]: link["state"] for link in snapshot["links"]}
    assert states["l23"] == "blocked"
    assert states["l41"] == "forwarding"

    open_l41 = next(
        command
        for command in snapshot["commands"]
        if command["link_id"] == "l41" and command["action"] == "open"
    )
    # Triggered by the L23 block originally due at 1000 + 1000 ms open delay.
    assert open_l41["issued_at_clock_ms"] == 1000
    assert open_l41["execute_at_clock_ms"] == 2000
    assert open_l41["status"] == "executed"
    assert open_l41["result"] == "forwarding"
    assert open_l41["executed_at_clock_ms"] == 2000

    probe = engine.send_broadcast("s1")
    assert set(probe["reached"]) == {"s1", "s2", "s3", "s4"}
    assert snapshot["topology"]["loop_free"] is True


def test_continuous_backup_reselection_late_catchup_equals_punctual() -> None:
    """Repeated backup changes: late catch-up must reproduce punctual results."""

    def scripted_run(late: bool):
        engine, clock = make_engine()
        rotations = ["l23", "l34", "l41", "l12", "l23", "l34", "l41", "l12"]
        schedule: list[tuple[int, str, str | None]] = [(0, "delays", None)]
        t = 0
        for link_id in rotations:
            t += 250
            schedule.append((t, "backup", link_id))
        schedule.append((t + 300, "unplug", "l12"))
        schedule.append((t + 700, "plug", "l12"))
        schedule.append((t + 900, "unplug", "l34"))
        schedule.append((t + 2600, "plug", "l34"))
        end = t + 8000

        by_time: dict[int, list[tuple[int, str, str | None]]] = defaultdict(list)
        for item in schedule:
            by_time[item[0]].append(item)

        observations = (250, 1000, 1750, 2500, 4000, 6000, 9000, end)
        views: dict[int, tuple] = {}

        def apply(item) -> None:
            _, kind, arg = item
            if kind == "delays":
                for link_id in ("l12", "l23", "l34", "l41"):
                    engine.set_delays(link_id, open_delay_ms=1000, block_delay_ms=1000)
            elif kind == "backup":
                engine.set_backup(arg)  # type: ignore[arg-type]
            elif kind == "unplug":
                engine.unplug(arg)  # type: ignore[arg-type]
            else:
                engine.plug(arg)  # type: ignore[arg-type]

        if late:
            times = sorted(set(list(by_time) + list(observations)))
            for drill_t in times:
                clock.value = engine._start_ms + drill_t
                for item in by_time.get(drill_t, []):
                    apply(item)
                if drill_t in observations:
                    snap = engine.snapshot()
                    probe = engine.send_broadcast("s2")
                    views[drill_t] = (
                        tuple(sorted((l["id"], l["state"]) for l in snap["links"])),
                        tuple(
                            (
                                c["id"],
                                c["link_id"],
                                c["action"],
                                c["status"],
                                c["issued_at_clock_ms"],
                                c["execute_at_clock_ms"],
                                c["result"],
                            )
                            for c in snap["commands"]
                        ),
                        tuple(sorted(probe["reached"])),
                        snap["topology"]["loop_free"],
                    )
        else:
            for drill_t in range(end + 1):
                clock.value = engine._start_ms + drill_t
                engine.process_due_commands()
                for item in by_time.get(drill_t, []):
                    apply(item)
                if drill_t in observations:
                    snap = engine.snapshot()
                    probe = engine.send_broadcast("s2")
                    views[drill_t] = (
                        tuple(sorted((l["id"], l["state"]) for l in snap["links"])),
                        tuple(
                            (
                                c["id"],
                                c["link_id"],
                                c["action"],
                                c["status"],
                                c["issued_at_clock_ms"],
                                c["execute_at_clock_ms"],
                                c["result"],
                            )
                            for c in snap["commands"]
                        ),
                        tuple(sorted(probe["reached"])),
                        snap["topology"]["loop_free"],
                    )
        return views

    punctual = scripted_run(late=False)
    late = scripted_run(late=True)
    assert set(punctual) == set(late)
    for drill_t in punctual:
        assert late[drill_t] == punctual[drill_t], f"divergence at drill t={drill_t}"


def test_mutating_request_drains_due_cascade_before_change_takes_effect() -> None:
    engine, clock = make_engine()
    engine.set_delays("l41", open_delay_ms=100, block_delay_ms=2000)
    engine.unplug("l23")
    open_l41 = next(c for c in engine.snapshot()["commands"] if c["link_id"] == "l41")
    assert open_l41["execute_at_clock_ms"] == 100

    # At t=500 the open is long due but the scheduler never ran.  Changing
    # configuration now must first process the due command (and its cascade).
    clock.value = engine._start_ms + 500
    engine.set_delays("l41", open_delay_ms=9999)

    open_l41 = next(c for c in engine.snapshot()["commands"] if c["id"] == open_l41["id"])
    assert open_l41["status"] == "executed"
    assert open_l41["result"] == "forwarding"
    assert open_l41["executed_at_clock_ms"] == 100
    assert engine._link_locked("l41")["state"] == "forwarding"
    assert engine._link_locked("l41")["open_delay_ms"] == 9999

    # A plug request likewise observes all commands due at that moment first.
    clock.value = engine._start_ms + 600
    snapshot = engine.plug("l23")
    block_l41 = next(
        c for c in snapshot["commands"] if c["link_id"] == "l41" and c["action"] == "block"
    )
    # Triggered by the operator plug at t=600, so its deadline is 600 + 2000.
    assert block_l41["issued_at_clock_ms"] == 600
    assert block_l41["execute_at_clock_ms"] == 2600


def test_catchup_orders_existing_and_new_commands_by_deadline() -> None:
    """A follow-up due between two old commands must run before the later one.

    Timeline engineered here:
      t=1000  A: block L23 (existing)
      t=1200  F: re-open L23, triggered by A and anchored to t=1000 + 200 ms
      t=1500  B: block L34 (existing, issued at t=500)
    A naive "run every currently-due command, then reconcile" loop executes B
    before F; the makeup scheduler must interleave F by deadline.
    """

    engine, clock = make_engine()
    engine.set_delays("l23", open_delay_ms=200, block_delay_ms=1000)
    engine.set_delays("l34", block_delay_ms=1000)
    engine.set_delays("l41", open_delay_ms=100_000)

    engine.set_backup("l23")  # A: block L23 @1000
    command_a = next(
        c for c in engine.snapshot()["commands"] if c["link_id"] == "l23" and c["action"] == "block"
    )
    assert command_a["execute_at_clock_ms"] == 1000

    clock.value = engine._start_ms + 500
    engine.set_backup("l34")  # B: block L34 @1500, A stays untouched
    command_b = next(
        c for c in engine.snapshot()["commands"] if c["link_id"] == "l34" and c["action"] == "block"
    )
    assert command_b["execute_at_clock_ms"] == 1500
    assert command_a["status"] == "pending"

    # Scheduler stays late until t=5000, then a single makeup pass runs all.
    clock.value = engine._start_ms + 5000
    executed = engine.process_due_commands()

    sequence = [(c["id"], c["execute_at_clock_ms"], c["result"]) for c in executed]
    command_f = next(
        c
        for c in executed
        if c["link_id"] == "l23" and c["action"] == "open" and c["result"] == "forwarding"
    )
    assert [(c["id"], c["execute_at_clock_ms"]) for c in executed[:3]] == [
        (command_a["id"], 1000),
        (command_f["id"], 1200),
        (command_b["id"], 1500),
    ]
    assert [c["execute_at_clock_ms"] for c in executed] == sorted(
        c["execute_at_clock_ms"] for c in executed
    )
    assert all(c["executed_at_clock_ms"] == c["execute_at_clock_ms"] for c in executed)

    snapshot = engine.snapshot()
    assert snapshot["topology"]["loop_free"] is True
    assert_forest_and_probe_matches(engine)


def test_zero_delay_backup_bursts_converge_loop_free() -> None:
    engine, _ = make_engine()
    for link_id in ("l12", "l23", "l34", "l41"):
        engine.set_delays(link_id, open_delay_ms=0, block_delay_ms=0)

    # Rapid same-timestamp re-selection must fully drain every zero-delay chain.
    for link_id in ("l23", "l34", "l41", "l12", "l23", "l41", "l34", "l12"):
        engine.set_backup(link_id)
        snapshot = engine.snapshot()
        assert snapshot["topology"]["loop_free"] is True

    snapshot = engine.snapshot()
    assert all(c["status"] != "pending" for c in snapshot["commands"])
    assert_forest_and_probe_matches(engine)


def test_random_plug_events_never_create_forwarding_loop() -> None:
    random.seed(20261126)
    engine, clock = make_engine()
    link_ids = [link["id"] for link in engine.snapshot()["links"]]

    for step in range(500):
        clock.advance(random.randint(0, 250))
        engine.process_due_commands()

        action = random.random()
        if action < 0.55:
            link_id = random.choice(link_ids)
            link = engine._link_locked(link_id)
            engine.set_plugged(link_id, not link["plugged"])
        elif action < 0.75:
            link_id = random.choice(link_ids)
            engine.set_delays(
                link_id,
                open_delay_ms=random.choice([0, 50, 250, 1000, 5000]),
                block_delay_ms=random.choice([0, 50, 250, 1000, 5000]),
            )
        elif action < 0.9:
            engine.set_backup(random.choice(link_ids))
        else:
            engine.send_broadcast(random.choice(["s1", "s2", "s3", "s4"]))

        assert_forest_and_probe_matches(engine)

    # Drain all zero/short timers and finish in a valid state.
    for _ in range(20):
        clock.advance(5000)
        engine.process_due_commands()
        assert_forest_and_probe_matches(engine)
