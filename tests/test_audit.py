"""ADR-010 confirmation: chain verification, tamper detection, minimal personal data and party-view redaction."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from governed_case_agents.core.audit import AuditLog, party_view, verify_chain

CASE = "EPO-T-1"
AGENT = {"kind": "agent", "id": "filing_completeness", "role": "filing completeness"}
REGISTRAR = {"kind": "human", "id": "registrar-7", "role": "registrar"}


def make_log(tmp_path: Path) -> AuditLog:
    start = datetime(2026, 10, 30, 12, 0, tzinfo=UTC)
    ticks = iter(range(10_000))
    return AuditLog(tmp_path, clock=lambda: start + timedelta(seconds=next(ticks)))


def seed(log: AuditLog) -> None:
    log.append(CASE, "transition", actor={"kind": "system", "id": "supervisor"}, summary="Received.",
               to_state="Received", inputs={"claimant": "Bałtyk Meble Sp. z o.o."}, party_visible=True)
    log.append(CASE, "policy.decision", actor=AGENT, summary="no external effect", decision="allow")
    log.append(CASE, "security.denied", actor=AGENT, summary="get_filing denied", decision="deny", party_visible=True)
    log.append(CASE, "gate.decided", actor=REGISTRAR, approver=REGISTRAR, summary="A registrar approved.",
               decision="approve", party_visible=True)
    log.append(CASE, "transition", actor=REGISTRAR, summary="Form B approved.", from_state="Deficient",
               to_state="AwaitingRectification", party_visible=True)


def rewrite(log: AuditLog, events: list[dict]) -> None:
    (log.root / f"{CASE}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def test_chain_verifies(tmp_path):
    log = make_log(tmp_path)
    seed(log)
    result = log.verify(CASE)
    assert result.ok and result.events == 5 and result.head == log.head(CASE)


def test_altered_event_is_detected(tmp_path):
    log = make_log(tmp_path)
    seed(log)
    events = log.events(CASE)
    events[3]["data"]["decision"] = "reject"
    rewrite(log, events)
    result = log.verify(CASE)
    assert not result.ok and result.index == 3


def test_deleted_event_is_detected(tmp_path):
    log = make_log(tmp_path)
    seed(log)
    events = log.events(CASE)
    rewrite(log, events[:2] + events[3:])
    assert log.verify(CASE).index == 2


def test_reordered_events_are_detected(tmp_path):
    log = make_log(tmp_path)
    seed(log)
    events = log.events(CASE)
    events[1], events[2] = events[2], events[1]
    assert not verify_chain(events).ok


def test_events_hold_hashes_not_contents(tmp_path):
    log = make_log(tmp_path)
    seed(log)
    raw = (tmp_path / f"{CASE}.jsonl").read_text(encoding="utf-8")
    assert "Bałtyk" not in raw
    assert log.events(CASE)[0]["data"]["inputs_hash"]


def test_party_view_excludes_internal_events_and_officials_identities(tmp_path):
    log = make_log(tmp_path)
    seed(log)
    events = log.events(CASE)
    events[2]["data"]["party_visible"] = True
    view = party_view(events)
    assert [entry["what"] for entry in view] == ["Received.", "A registrar approved.", "Form B approved."]
    assert all("registrar-7" not in json.dumps(entry) for entry in view)
    assert view[1]["who"] == "Registrar"
