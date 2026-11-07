"""ADR-010 tier 3: the audit trails and the ledger are anchored in an independent ledger, Azure Confidential Ledger in
Azure and an in-memory stand-in here. A trail cut short, or rewritten with every hash recomputed, still verifies by
itself, but no longer matches its anchors. An unreachable ledger never stops the court: the anchor is written later."""

import copy

from governed_case_agents.core import anchors
from governed_case_agents.core.anchors import Anchoring, MemoryAnchors, audit_collection, verify_case, verify_ledger
from governed_case_agents.core.audit import sha256_of, verify_chain
from governed_case_agents.scenarios.eu_payment_order.models import AllocationDecision
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.workflow import decide_allocation, start_matter

CASE = "EPO-2026-0001"


async def lodge_and_allocate(state, filing, memory):
    await start_matter(Runtime.create(state, anchors=memory), filing(CASE))
    await decide_allocation(Runtime.create(state, anchors=memory), CASE,
                            AllocationDecision(decision="approve", by="president-1"))
    return Runtime.create(state, anchors=memory)


async def test_every_committed_run_anchors_the_case_head_and_every_ledger_entry_is_anchored(tmp_path, filing):
    memory = MemoryAnchors()
    rt = await lodge_and_allocate(tmp_path, filing, memory)
    events, heads = rt.audit.events(CASE), memory.records(audit_collection(CASE))
    assert len(heads) >= 2, "one anchor per committed run at least"
    assert heads[-1]["events"] == len(events) and heads[-1]["head"] == events[-1]["hash"]
    assert verify_case(events, heads).ok
    entries, anchored = rt.ledger.entries(), memory.records(anchors.ledger_collection())
    assert [anchor["seq"] for anchor in anchored] == [entry["seq"] for entry in entries]
    assert {"rules.approved", "draw.commit", "draw.reveal"} <= {anchor["entry_kind"] for anchor in anchored}
    assert verify_ledger(entries, anchored).ok


async def test_a_trail_cut_short_or_rewritten_verifies_by_itself_but_not_against_its_anchors(tmp_path, filing):
    memory = MemoryAnchors()
    rt = await lodge_and_allocate(tmp_path, filing, memory)
    events, heads = rt.audit.events(CASE), memory.records(audit_collection(CASE))

    cut = events[:-3]
    assert verify_chain(cut).ok
    assert "cut short" in verify_case(cut, heads).describe(CASE)

    rewritten, previous = copy.deepcopy(events), None
    rewritten[1]["data"]["summary"] = "Nothing happened."
    for event in rewritten:  # every hash recomputed, so the chain itself is sound
        event["prevhash"] = previous or event["prevhash"]
        event.pop("hash")
        event["hash"] = previous = sha256_of(event)
    assert verify_chain(rewritten).ok
    assert "rewritten" in verify_case(rewritten, heads).describe(CASE)

    entries = rt.ledger.entries()
    entries[-1] = {**entries[-1], "digest": "0" * 64}
    assert not verify_ledger(entries, memory.records(anchors.ledger_collection())).ok


async def test_an_unreachable_ledger_never_stops_the_court_and_the_anchors_are_written_later(tmp_path, filing):
    memory = MemoryAnchors(fail=1000)
    rt = await lodge_and_allocate(tmp_path, filing, memory)
    assert rt.store.get(CASE)["state"] == "OrderDrafted", "the matter went on without its anchors"
    anchoring = Anchoring(tmp_path, memory)
    kept = len(anchoring.pending())
    assert kept and not memory.collections
    memory.fail = 0
    assert anchoring.retry() == (kept, 0) and anchoring.pending() == []
    assert verify_case(rt.audit.events(CASE), memory.records(audit_collection(CASE))).ok
    assert verify_ledger(rt.ledger.entries(), memory.records(anchors.ledger_collection())).ok


def test_without_a_ledger_nothing_is_anchored_and_verification_says_so(tmp_path, monkeypatch):
    monkeypatch.delenv("GCA_ANCHOR_LEDGER_URL", raising=False)
    assert anchors.from_environment() is None
    assert not Anchoring(tmp_path, None).enabled
    assert verify_case([], []).describe(CASE) == f"{CASE}: no anchors yet"


async def test_a_new_session_never_meets_the_anchors_or_traces_of_another(tmp_path, filing, monkeypatch):
    """Sessions (scripts/demo-azure.ps1 -Reset) reuse case IDs and start the ledger afresh: each needs its own."""
    from governed_case_agents.core import telemetry

    memory = MemoryAnchors()
    monkeypatch.delenv("GCA_STATE_BLOB_PREFIX", raising=False)
    first = await lodge_and_allocate(tmp_path / "default", filing, memory)
    default_trace = telemetry.case_trace_id(CASE)
    assert (anchors.ledger_collection(), audit_collection(CASE)) == ("ledger", f"audit-{CASE}")
    default_heads, default_entries = memory.records(f"audit-{CASE}"), memory.records("ledger")

    monkeypatch.setenv("GCA_STATE_BLOB_PREFIX", "session-20261107-2024/")
    rt = await lodge_and_allocate(tmp_path / "session", filing, memory)
    assert anchors.ledger_collection() == "session-20261107-2024-ledger"
    assert audit_collection(CASE) == f"session-20261107-2024-audit-{CASE}"
    assert telemetry.case_trace_id(CASE) != default_trace

    heads, entries = memory.records(audit_collection(CASE)), memory.records(anchors.ledger_collection())
    assert len(heads) >= 2 and len(entries) == len(rt.ledger.entries())
    assert verify_case(rt.audit.events(CASE), heads).ok and verify_ledger(rt.ledger.entries(), entries).ok
    assert (memory.records(f"audit-{CASE}"), memory.records("ledger")) == (default_heads, default_entries)
    assert verify_ledger(first.ledger.entries(), default_entries).ok
    assert not verify_ledger(rt.ledger.entries(), default_entries).ok, "shared collections would cry tampering"


async def test_a_trail_written_before_anchoring_began_is_anchored_by_the_backfill_once(tmp_path, filing, monkeypatch):
    monkeypatch.delenv("GCA_ANCHOR_LEDGER_URL", raising=False)
    await lodge_and_allocate(tmp_path, filing, None)  # no ledger yet
    memory = MemoryAnchors()
    rt = Runtime.create(tmp_path, anchors=memory)
    cases = {case_id: rt.audit.events(case_id) for case_id in rt.store.case_ids()}
    entries = rt.ledger.entries()
    assert rt.anchoring.backfill(cases, entries) == (len(entries), 1)
    assert verify_case(cases[CASE], memory.records(audit_collection(CASE))).ok
    assert verify_ledger(entries, memory.records(anchors.ledger_collection())).ok
    assert rt.anchoring.backfill(cases, entries) == (0, 0), "a second backfill anchors nothing again"


async def test_the_command_line_checks_every_case_and_the_ledger_against_their_anchors(tmp_path, filing, monkeypatch,
                                                                                      capsys):
    from governed_case_agents.cli import main

    memory = MemoryAnchors()
    monkeypatch.setattr(anchors, "from_environment", lambda: memory)
    await lodge_and_allocate(tmp_path, filing, memory)
    capsys.readouterr()
    assert main(["--state", str(tmp_path), "anchors"]) == 0
    out = capsys.readouterr().out
    assert f"Audit trail of {CASE}: matches all" in out and "Ledger (" in out and "matches all" in out

    trail = tmp_path / "audit" / f"{CASE}.jsonl"
    lines = trail.read_text(encoding="utf-8").splitlines(keepends=True)
    trail.write_text("".join(lines[:-2]), encoding="utf-8")  # an operator removes the last two events
    assert main(["--state", str(tmp_path), "anchors", "verify", CASE]) == 1
    assert "cut short" in capsys.readouterr().out
