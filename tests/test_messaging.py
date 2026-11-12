"""WP-10, ADR-001: time limits are scheduled Service Bus messages, and the notices a run sends are published after
it commits. A wait with a deadline schedules its time limit; the message, when it arrives, moves the matter on only if
it still waits for that request. An unreachable Service Bus never stops the court. A stand-in bus here."""

from datetime import UTC, datetime, timedelta

from governed_case_agents.core.clock import CourtClock
from governed_case_agents.core.messaging import MAX_DELIVERIES, NOTICES, TIME_LIMITS, MemoryBus, Messaging
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.workflow import decide, deliver_time_limit, rectify, start_matter

CASE = "EPO-2026-0002"


async def waiting_for_the_claimant(state, filing, bus):
    await start_matter(Runtime.create(state, bus=bus), filing(CASE))
    return await decide(Runtime.create(state, bus=bus), CASE, GateDecision(decision="approve", by="registrar-7"))


def thirty_one_days_later(state, bus):
    """The deadline passes: on the court clock, and for Service Bus, which then releases the scheduled message."""
    CourtClock(state / "clock.json").advance(timedelta(days=31))
    bus.now = lambda: datetime.now(UTC) + timedelta(days=31)


def deliver(state, bus):
    return bus.drain(TIME_LIMITS, lambda body: deliver_time_limit(Runtime.create(state, bus=bus), body))


async def test_a_wait_with_a_deadline_schedules_its_time_limit_and_the_notice_goes_out_after_the_commit(tmp_path,
                                                                                                        filing):
    bus = MemoryBus()
    run = await waiting_for_the_claimant(tmp_path, filing, bus)
    assert run.state == "AwaitingRectification"
    pending = Runtime.create(tmp_path).store.get(CASE)["pending_gate"]
    timers = bus.peek(TIME_LIMITS)
    assert len(timers) == 1 and timers[0]["body"]["request_id"] == pending["request_id"]
    assert abs(timers[0]["at"] - datetime.fromisoformat(pending["deadline"])) < timedelta(seconds=5)
    notices = bus.peek(NOTICES)
    form_b = [notice for notice in notices if notice["body"]["kind"] == "form_b_notice"]
    assert len(form_b) == 1 and form_b[0]["message_id"] == form_b[0]["body"]["idempotency_key"]
    assert form_b[0]["properties"] == {"case_id": CASE, "kind": "form_b_notice"}


async def test_the_time_limit_arrives_from_the_bus_and_the_matter_moves_on(tmp_path, filing):
    bus = MemoryBus()
    await waiting_for_the_claimant(tmp_path, filing, bus)
    assert await deliver(tmp_path, bus) == 0, "nothing is due before the deadline"
    thirty_one_days_later(tmp_path, bus)
    assert await deliver(tmp_path, bus) == 1
    assert Runtime.create(tmp_path).store.get(CASE)["state"] == "RejectionDrafted"
    assert bus.peek(TIME_LIMITS) == [], "the wait for a judge's signature has no time limit"


async def test_a_time_limit_for_a_matter_that_moved_on_is_spent_without_effect(tmp_path, filing, corrected):
    bus = MemoryBus()
    await waiting_for_the_claimant(tmp_path, filing, bus)
    await rectify(Runtime.create(tmp_path, bus=bus), CASE, corrected(CASE))  # the claimant replied in time
    before = Runtime.create(tmp_path).store.get(CASE)
    thirty_one_days_later(tmp_path, bus)
    assert await deliver(tmp_path, bus) == 1
    after = Runtime.create(tmp_path).store.get(CASE)
    assert (after["state"], after["version"]) == (before["state"], before["version"])


async def test_a_time_limit_that_arrives_early_or_names_another_request_ends_nothing(tmp_path, filing):
    """Whoever can send to the queue cannot end a wait before the court clock reaches its deadline (T-17)."""
    bus = MemoryBus()
    await waiting_for_the_claimant(tmp_path, filing, bus)
    before = Runtime.create(tmp_path).store.get(CASE)
    pending = before["pending_gate"]
    early = {"case_id": CASE, "request_id": pending["request_id"], "gate": pending["gate"],
             "deadline": pending["deadline"]}
    assert await deliver_time_limit(Runtime.create(tmp_path, bus=bus), early)
    assert await deliver_time_limit(Runtime.create(tmp_path, bus=bus), {**early, "request_id": "req-forged"})
    after = Runtime.create(tmp_path).store.get(CASE)
    assert (after["state"], after["version"]) == (before["state"], before["version"]), "nothing moved"
    timers = bus.peek(TIME_LIMITS)
    assert len(timers) == 2, "the early one was placed again for the deadline; the forged one was spent"
    deadline = datetime.fromisoformat(pending["deadline"])
    assert all(abs(timer["at"] - deadline) < timedelta(seconds=5) for timer in timers)


async def test_a_court_clock_ahead_of_real_time_places_the_time_limit_earlier_in_real_time(tmp_path, filing):
    CourtClock(tmp_path / "clock.json").advance(timedelta(days=10))
    bus = MemoryBus()
    await waiting_for_the_claimant(tmp_path, filing, bus)
    deadline = datetime.fromisoformat(Runtime.create(tmp_path).store.get(CASE)["pending_gate"]["deadline"])
    at = bus.peek(TIME_LIMITS)[0]["at"]
    assert abs(deadline - at - timedelta(days=10)) < timedelta(seconds=5)


async def test_an_unreachable_bus_never_stops_the_court_and_the_messages_go_out_later(tmp_path, filing):
    bus = MemoryBus(fail=1000)
    run = await waiting_for_the_claimant(tmp_path, filing, bus)
    assert run.state == "AwaitingRectification"
    messaging = Messaging(tmp_path, bus)
    kept = len(messaging.pending())
    assert kept >= 2 and not bus.queues
    bus.fail = 0
    assert messaging.retry() == (kept, 0) and messaging.pending() == []
    assert len(bus.peek(TIME_LIMITS)) == 1 and bus.peek(NOTICES)


def test_the_command_line_lists_the_scheduled_time_limits_and_delivers_the_due_ones(tmp_path, filing, monkeypatch,
                                                                                   capsys):
    import asyncio

    from governed_case_agents import cli
    from governed_case_agents.core import messaging

    bus = MemoryBus()
    monkeypatch.setattr(messaging, "from_environment", lambda: bus)
    asyncio.run(waiting_for_the_claimant(tmp_path, filing, bus))
    capsys.readouterr()
    assert cli.main(["--state", str(tmp_path), "bus"]) == 0
    out = capsys.readouterr().out
    assert "Queue time-limits: 1 message(s)" in out and f"{CASE}  rectification" in out and "form_b_notice" in out
    thirty_one_days_later(tmp_path, bus)
    assert cli.main(["--state", str(tmp_path), "bus", "deliver"]) == 0
    assert "dealt with: 1" in capsys.readouterr().out
    assert Runtime.create(tmp_path).store.get(CASE)["state"] == "RejectionDrafted"


def test_a_time_limit_that_fails_at_every_delivery_is_dead_lettered_and_listed(tmp_path, filing, monkeypatch, capsys):
    import asyncio

    from governed_case_agents import cli
    from governed_case_agents.core import messaging

    bus = MemoryBus()
    monkeypatch.setattr(messaging, "from_environment", lambda: bus)
    asyncio.run(waiting_for_the_claimant(tmp_path, filing, bus))
    thirty_one_days_later(tmp_path, bus)

    async def broken(body):
        raise RuntimeError("the matter could not be resumed")

    for _ in range(MAX_DELIVERIES):
        assert asyncio.run(bus.drain(TIME_LIMITS, broken)) == 0
    assert bus.peek(TIME_LIMITS) == [], "Service Bus gives up after the queue's maximum delivery count"
    capsys.readouterr()
    assert cli.main(["--state", str(tmp_path), "bus"]) == 0
    out = capsys.readouterr().out
    assert "Queue time-limits: 0 message(s), 1 dead-lettered" in out
    assert f"Dead letter on time-limits: {CASE}  rectification  (MaxDeliveryCountExceeded)" in out
