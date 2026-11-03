"""ADR-005 and WP-09: the solver computes every candidate slot, resolution ignores the order of the answers, and no
booking ever breaks a hard constraint."""

import itertools
import json
import random
from datetime import date

import pytest

from governed_case_agents.scenarios.eu_payment_order import scheduling

TODAY = date(2026, 11, 3)


@pytest.fixture
def rules(pack_dir):
    return scheduling.SchedulingRules.from_yaml(pack_dir / "rules" / "scheduling.yaml")


@pytest.fixture
def calendars(pack_dir):
    return scheduling.Calendars.from_json(pack_dir / "data" / "calendars.json")


def test_zero_conflicts_across_1000_simulated_hearings(rules, calendars, pack_dir):
    roster = json.loads((pack_dir / "data" / "roster.json").read_text(encoding="utf-8"))
    judges = [judge["judge_id"] for judge in roster["judges"]]
    result = scheduling.simulate(rules, calendars, judges, hearings=1000, seed=7, today=TODAY)
    assert result["conflicts"] == 0 and result["violations"] == 0
    assert result["max_round"] <= rules.max_rounds and result["booked"] >= 900, result


def test_an_offer_keeps_every_hard_constraint(rules, calendars):
    offer = scheduling.candidates(rules, calendars, scheduling.Bookings(None), "judge-3", ["pl", "lt"], TODAY)
    assert len(offer) == rules.offer_slots and len({slot.day for slot in offer}) == len(offer), "different days"
    for slot in offer:
        day = date.fromisoformat(slot.day)
        assert rules.notice_days <= (day - TODAY).days <= rules.horizon_days and day.weekday() < 5
        assert not calendars.busy("judge", "judge-3", slot.day, slot.time)
        assert len(slot.interpreters) == 1 and slot.interpreters[0].startswith("int-pl")
        assert set(slot.public()) == {"slot_id", "date", "time", "courtroom", "interpreter"}, "no judge, no calendar"
    again = scheduling.candidates(rules, calendars, scheduling.Bookings(None), "judge-3", ["pl"], TODAY,
                                  [slot.start for slot in offer])
    assert not {slot.start for slot in again} & {slot.start for slot in offer}, "a new round offers new times"


def test_the_outcome_does_not_depend_on_the_order_of_the_answers(rules, calendars):
    offer = scheduling.candidates(rules, calendars, scheduling.Bookings(None), "judge-5", [], TODAY)
    rng = random.Random(3)
    parties = ["claimant", "defendant", "intervener"]
    answers = {party: {slot.slot_id: {"available": rng.random() < 0.8, "rank": rng.randint(1, 3)} for slot in offer}
               for party in parties}
    outcomes = {scheduling.resolve(offer, dict(order), parties)[0]
                for order in itertools.permutations(answers.items())}
    assert len(outcomes) == 1


def test_a_slot_any_party_declines_is_never_chosen(rules, calendars):
    offer = scheduling.candidates(rules, calendars, scheduling.Bookings(None), "judge-1", [], TODAY)
    declined = {"defendant": {slot.slot_id: {"available": False, "reason": "other_hearing"} for slot in offer}}
    chosen, why = scheduling.resolve(offer, {**declined, "claimant": {}}, ["claimant", "defendant"])
    assert chosen is None and "declined" in why
    one = {"defendant": {offer[1].slot_id: {"available": True}}, "claimant": {}}
    chosen, why = scheduling.resolve(offer, one, ["claimant", "defendant"])
    assert chosen == offer[0] and "no objection" in why, "an unanswered slot is not an objection"


def test_a_booking_never_shares_a_judge_a_room_or_an_interpreter(rules, calendars, tmp_path):
    bookings = scheduling.Bookings(tmp_path / "bookings.json")
    slot = scheduling.candidates(rules, calendars, bookings, "judge-3", ["pl"], TODAY)[0]
    bookings.book("EPO-1", "judge-3", slot, by="registrar-7")
    for judge, other in (("judge-3", scheduling.Slot(slot.day, slot.time, "999")),
                         ("judge-8", slot),
                         ("judge-8", scheduling.Slot(slot.day, slot.time, "999", slot.interpreters))):
        with pytest.raises(scheduling.SchedulingConflict):
            bookings.book("EPO-2", judge, other, by="registrar-7")
    assert not scheduling.still_free(calendars, bookings, "judge-3", slot)
    bookings.release("EPO-1")
    assert scheduling.still_free(calendars, bookings, "judge-3", slot)
