"""Hearing scheduling (ADR-005, WP-09): candidate slots from a constraint solver, and resolution of the parties'
answers. The language model never chooses a slot.

Hard constraints: the assigned judge, a courtroom and, when a party does not use the court's language, an interpreter
are all free; the slot is at least the notice period away and within the horizon, on a court day at a hearing time.
The court's own bookings are part of every calendar, so two hearings never share a judge, a room or an interpreter.
Soft goals: as early as possible, the offer's slots on different days, and the least used courtrooms first.

OR-Tools CP-SAT chooses the slots of an offer. Resolution takes the parties' structured answers keyed by party and
slot, so the order in which they arrived cannot change the outcome: the slot every party can attend, with the best
combined ranking, then the earliest. Free text never enters it.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from ...core import statefs

_lock = threading.Lock()


class SchedulingConflict(RuntimeError):
    """A booking would share a judge, a courtroom or an interpreter with another hearing."""


@dataclass(frozen=True)
class SchedulingRules:
    version: str
    hearing_type: str
    notice_days: int
    horizon_days: int
    weekdays: frozenset[int]
    times: tuple[str, ...]
    offer_slots: int
    max_rounds: int
    response_days: int
    court_language: str
    reasons: tuple[str, ...]

    @classmethod
    def from_yaml(cls, path: Path) -> SchedulingRules:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        rules = cls(doc["version"], doc["hearing_type"], int(doc["notice_days"]), int(doc["horizon_days"]),
                    frozenset(doc["weekdays"]), tuple(doc["times"]), int(doc["offer_slots"]), int(doc["max_rounds"]),
                    int(doc["response_days"]), doc["court_language"], tuple(doc["reasons"]))
        if not 0 < rules.notice_days < rules.horizon_days or rules.offer_slots < 1 or rules.max_rounds < 1:
            raise ValueError("Scheduling rules need 0 < notice_days < horizon_days, offer_slots >= 1, max_rounds >= 1")
        return rules


@dataclass(frozen=True)
class Slot:
    day: str  # YYYY-MM-DD, court time
    time: str  # HH:MM, court time
    courtroom: str
    interpreters: tuple[str, ...] = ()

    @property
    def start(self) -> str:
        return f"{self.day}T{self.time}"

    @property
    def slot_id(self) -> str:
        return "/".join((self.start, self.courtroom, *self.interpreters))

    def public(self) -> dict[str, Any]:
        """What a party sees: never the judge, nor which interpreter."""
        return {"slot_id": self.slot_id, "date": self.day, "time": self.time, "courtroom": self.courtroom,
                "interpreter": bool(self.interpreters)}

    def to_dict(self) -> dict[str, Any]:
        return {"day": self.day, "time": self.time, "courtroom": self.courtroom,
                "interpreters": list(self.interpreters)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Slot:
        return cls(data["day"], data["time"], data["courtroom"], tuple(data.get("interpreters") or ()))


@dataclass(frozen=True)
class Calendars:
    """Synthetic availability: whether a judge, room, interpreter or firm is busy comes from a seeded hash."""

    seed: str
    courtrooms: tuple[str, ...]
    interpreters: Mapping[str, tuple[str, ...]]
    busy_rate: Mapping[str, float]
    firms: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    representation: Mapping[str, str | None] = field(default_factory=dict)

    @classmethod
    def from_json(cls, path: Path) -> Calendars:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data["seed"], tuple(data["courtrooms"]),
                   {lang: tuple(ids) for lang, ids in data["interpreters"].items()}, dict(data["busy_rate"]),
                   data.get("firms", {}), data.get("representation", {}))

    def busy(self, kind: str, resource: str, day: str, at: str, rate: float | None = None) -> bool:
        digest = hashlib.sha256(f"{self.seed}|{kind}|{resource}|{day}|{at}".encode()).digest()
        return int.from_bytes(digest[:4], "big") / 2**32 < (self.busy_rate[kind] if rate is None else rate)

    def firm_busy(self, firm_id: str, day: str, at: str) -> bool:
        return self.busy("firm", firm_id, day, at, self.firms[firm_id]["busy_rate"])


class Bookings:
    """The court's hearing bookings. A judge, a courtroom and an interpreter each hold one hearing at a time."""

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path else None
        self._memory: list[dict[str, Any]] = []

    def _load(self) -> list[dict[str, Any]]:
        if self.path is None:
            return self._memory
        try:
            return json.loads(statefs.read_text(self.path))
        except FileNotFoundError:
            return []

    def _save(self, entries: list[dict[str, Any]]) -> None:
        if self.path is None:
            self._memory = entries
            return
        statefs.write_text(self.path, json.dumps(entries, indent=1))

    def active(self) -> list[dict[str, Any]]:
        return [entry for entry in self._load() if entry["status"] == "booked"]

    def taken(self, *, besides: str | None = None) -> set[tuple[str, str, str]]:
        """Judges, courtrooms and interpreters already holding a hearing, by start time; `besides` a case's own."""
        held = set()
        for entry in self.active():
            if entry["case_id"] == besides:
                continue
            slot = Slot.from_dict(entry["slot"])
            held.add(("judge", entry["judge_id"], slot.start))
            held.add(("courtroom", slot.courtroom, slot.start))
            held.update(("interpreter", interpreter, slot.start) for interpreter in slot.interpreters)
        return held

    def room_load(self) -> Counter[str]:
        return Counter(entry["slot"]["courtroom"] for entry in self.active())

    def book(self, case_id: str, judge_id: str, slot: Slot, *, by: str) -> dict[str, Any]:
        """Book the hearing. A case holds one hearing at a time: booking the same slot again returns that booking,
        and a different slot replaces it, as when a run that booked is delivered again after a crash (ADR-001)."""
        with _lock:
            entries = self._load()
            for entry in entries:
                if entry["case_id"] == case_id and entry["status"] == "booked" and entry["slot_id"] == slot.slot_id:
                    return entry
            held = self.taken(besides=case_id)
            clashes = [("judge", judge_id), ("courtroom", slot.courtroom),
                       *(("interpreter", interpreter) for interpreter in slot.interpreters)]
            for kind, resource in clashes:
                if (kind, resource, slot.start) in held:
                    raise SchedulingConflict(f"The {kind} {resource} already has a hearing at {slot.start}")
            entry = {"case_id": case_id, "judge_id": judge_id, "slot": slot.to_dict(), "slot_id": slot.slot_id,
                     "status": "booked", "by": by}
            self._save([*({**e, "status": "released"} if e["case_id"] == case_id and e["status"] == "booked" else e
                          for e in entries), entry])
            return entry

    def release(self, case_id: str) -> None:
        with _lock:
            self._save([{**entry, "status": "released"} if entry["case_id"] == case_id and entry["status"] == "booked"
                        else entry for entry in self._load()])


def _needs(rules: SchedulingRules, languages: Iterable[str | None]) -> list[str]:
    return sorted({language for language in languages if language and language != rules.court_language})


def feasible(rules: SchedulingRules, calendars: Calendars, bookings: Bookings, judge_id: str,
             languages: Iterable[str | None], today: date, exclude: Iterable[str] = ()) -> list[Slot]:
    """Every slot that meets the hard constraints, leaving out start times already offered."""
    held, excluded, needs = bookings.taken(), set(exclude), _needs(rules, languages)
    slots = []
    for offset in range(rules.notice_days, rules.horizon_days + 1):
        day = today + timedelta(days=offset)
        if day.weekday() not in rules.weekdays:
            continue
        on = day.isoformat()
        for at in rules.times:
            start = f"{on}T{at}"
            if start in excluded or calendars.busy("judge", judge_id, on, at) or ("judge", judge_id, start) in held:
                continue
            interpreters = []
            for language in needs:
                free = [i for i in calendars.interpreters.get(language, ())
                        if not calendars.busy("interpreter", i, on, at) and ("interpreter", i, start) not in held]
                if not free:
                    break
                interpreters.append(free[0])
            if len(interpreters) < len(needs):
                continue
            slots += [Slot(on, at, room, tuple(interpreters)) for room in calendars.courtrooms
                      if not calendars.busy("courtroom", room, on, at) and ("courtroom", room, start) not in held]
    return slots


def candidates(rules: SchedulingRules, calendars: Calendars, bookings: Bookings, judge_id: str,
               languages: Iterable[str | None], today: date, exclude: Iterable[str] = ()) -> list[Slot]:
    """The slots of an offer, chosen by CP-SAT: as many as the rules allow, on different days, earliest first."""
    from ortools.sat.python import cp_model

    options = feasible(rules, calendars, bookings, judge_id, languages, today, exclude)
    if not options:
        return []
    load = bookings.room_load()
    model = cp_model.CpModel()
    chosen = [model.NewBoolVar(f"slot_{index}") for index in range(len(options))]
    days: dict[str, list[Any]] = defaultdict(list)
    for variable, slot in zip(chosen, options, strict=True):
        days[slot.day].append(variable)
    for same_day in days.values():
        model.Add(sum(same_day) <= 1)
    model.Add(sum(chosen) <= rules.offer_slots)
    # Each slot offered is worth far more than any penalty, so the offer is as full as possible; then the earliest
    # days, the earliest times, and the least used courtrooms.
    worth = 1_000_000
    model.Maximize(sum(variable * (worth - 100 * (date.fromisoformat(slot.day) - today).days
                                   - 10 * rules.times.index(slot.time) - load[slot.courtroom])
                       for variable, slot in zip(chosen, options, strict=True)))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = 5.0
    if solver.Solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return []
    return sorted((slot for variable, slot in zip(chosen, options, strict=True) if solver.Value(variable)),
                  key=lambda slot: slot.start)


def still_free(calendars: Calendars, bookings: Bookings, judge_id: str, slot: Slot, *,
               case_id: str | None = None) -> bool:
    """Re-validate a slot just before booking: another hearing may have taken it since the offer.

    The case's own booking does not count: it is there when a run that booked is delivered again (ADR-001).
    """
    held = bookings.taken(besides=case_id)
    if calendars.busy("judge", judge_id, slot.day, slot.time) or ("judge", judge_id, slot.start) in held:
        return False
    if calendars.busy("courtroom", slot.courtroom, slot.day, slot.time) or (
            "courtroom", slot.courtroom, slot.start) in held:
        return False
    return not any(calendars.busy("interpreter", i, slot.day, slot.time) or ("interpreter", i, slot.start) in held
                   for i in slot.interpreters)


def resolve(offered: list[Slot], answers: Mapping[str, Mapping[str, Mapping[str, Any]]],
            parties: Iterable[str]) -> tuple[Slot | None, str]:
    """The slot every party can attend, with the best combined ranking, then the earliest.

    `answers` maps each party to its answer for each slot ID: available or not, and an optional rank. A slot a party
    did not answer counts as no objection. Only these structured fields count; the result cannot depend on the order
    in which the answers arrived.
    """
    parties = sorted(parties)

    def answer(party: str, slot: Slot) -> Mapping[str, Any]:
        return (answers.get(party) or {}).get(slot.slot_id) or {}

    open_slots = [slot for slot in offered if all(answer(p, slot).get("available") is not False for p in parties)]
    if not open_slots:
        return None, (f"None of the {len(offered)} offered slots suits every party: each was declined by at least "
                      "one of them.")

    def score(slot: Slot) -> tuple[int, str]:
        return sum(answer(p, slot).get("rank") or len(offered) + 1 for p in parties), slot.start

    best = min(open_slots, key=score)
    silent = [p for p in parties if not answer(p, best)]
    which = "the only offered slot" if len(open_slots) == 1 else "the offered slot with the best combined ranking"
    return best, (f"{best.day} at {best.time}, courtroom {best.courtroom}, is {which} that every party can attend"
                  + (f"; {', '.join(silent)} did not answer for it, which counts as no objection" if silent else "")
                  + ". The order in which the answers arrived plays no part.")


def simulate(rules: SchedulingRules, calendars: Calendars, judges: list[str], *, hearings: int, seed: int,
             today: date) -> dict[str, Any]:
    """Book `hearings` hearings on random calendars and check every booking against every hard constraint."""
    rng, bookings = random.Random(seed), Bookings(None)
    rounds_used, unresolved, started = Counter(), 0, time.perf_counter()
    requested_on: dict[str, date] = {}
    for number in range(hearings):
        judge, language = rng.choice(judges), rng.choice(["lt", "lt", "pl", "de", "en"])
        requested = today + timedelta(days=number // 5)  # requests arrive over time, as they would at a court
        offered_before: list[str] = []
        for round_number in range(1, rules.max_rounds + 1):
            offer = candidates(rules, calendars, bookings, judge, [language], requested, offered_before)
            offered_before += [slot.start for slot in offer]
            answers = {party: {slot.slot_id: {"available": rng.random() < 0.6} for slot in offer}
                       for party in ("claimant", "defendant")}
            chosen, _ = resolve(offer, answers, answers)
            if chosen is not None and still_free(calendars, bookings, judge, chosen):
                bookings.book(f"SIM-{number}", judge, chosen, by="simulation")
                requested_on[f"SIM-{number}"] = requested
                rounds_used[round_number] += 1
                break
        else:
            unresolved += 1
    booked = bookings.active()
    seen: set[tuple[str, str, str]] = set()
    conflicts = violations = 0
    for entry in booked:
        slot = Slot.from_dict(entry["slot"])
        keys = [("judge", entry["judge_id"], slot.start), ("courtroom", slot.courtroom, slot.start),
                *(("interpreter", i, slot.start) for i in slot.interpreters)]
        conflicts += sum(key in seen for key in keys)
        seen.update(keys)
        offset = (date.fromisoformat(slot.day) - requested_on[entry["case_id"]]).days
        violations += (not rules.notice_days <= offset <= rules.horizon_days
                       or date.fromisoformat(slot.day).weekday() not in rules.weekdays
                       or calendars.busy("judge", entry["judge_id"], slot.day, slot.time)
                       or calendars.busy("courtroom", slot.courtroom, slot.day, slot.time))
    return {"hearings": hearings, "booked": len(booked), "unresolved": unresolved, "conflicts": conflicts,
            "violations": violations, "rounds": dict(sorted(rounds_used.items())),
            "max_round": max(rounds_used) if rounds_used else 0, "seconds": round(time.perf_counter() - started, 1)}
