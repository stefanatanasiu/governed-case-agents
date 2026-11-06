"""ADR-004 confirmation: the verifiable allocation draw, its ledger, and the court president's gate."""

import hashlib
import json
import math
import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from agent_framework import Content, Message

from governed_case_agents.core.draw import (
    DrawRefused,
    audit_draws,
    draw,
    pool_hash,
    select,
    uniform,
    verify,
)
from governed_case_agents.core.entropy import (
    DrandBeacon,
    Entropy,
    EntropyUnavailable,
    HashChainWitness,
    quicknet_signature_problem,
)
from governed_case_agents.core.ledger import Ledger
from governed_case_agents.llm.scripted import ScriptedChatClient, first_user_text, tool_results
from governed_case_agents.scenarios.eu_payment_order.models import AllocationDecision, AllocationRequest
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.scripted_model import scenario_script
from governed_case_agents.scenarios.eu_payment_order.workflow import decide_allocation, start_matter

POOL = [{"id": "judge-1", "weight": 12}, {"id": "judge-3", "weight": 19}, {"id": "judge-5", "weight": 8},
        {"id": "judge-8", "weight": 27}]
COURT_DATE = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
APPROVE = AllocationDecision(decision="approve", by="president-1")


def chi2_sf(statistic: float, df: int) -> float:
    """Upper tail of the chi-squared distribution, from the series for the regularized lower gamma function."""
    a, z = df / 2, statistic / 2
    term = total = 1 / a
    n = 1
    while term > 1e-12 * total:
        term *= z / (a + n)
        total += term
        n += 1
    return 1 - math.exp(-z + a * math.log(z) - math.lgamma(a)) * total


def test_ten_thousand_draws_follow_the_weights():
    total, draws = sum(m["weight"] for m in POOL), 10_000
    counts = Counter(select(POOL, hashlib.sha256(str(i).encode()).hexdigest())[0] for i in range(draws))
    expected = {m["id"]: draws * m["weight"] / total for m in POOL}
    statistic = sum((counts[judge] - e) ** 2 / e for judge, e in expected.items())
    assert chi2_sf(statistic, len(POOL) - 1) > 0.05
    assert all(abs(counts[j] / draws - expected[j] / draws) < 0.02 for j in expected)


def test_selection_is_deterministic_and_ignores_the_order_of_the_pool():
    seed = hashlib.sha256(b"seed").hexdigest()
    assert select(POOL, seed) == select(list(reversed(POOL)), seed)
    assert pool_hash(POOL) == pool_hash(list(reversed(POOL)))
    assert all(0 <= uniform(hashlib.sha256(bytes([i])).hexdigest(), 7) < 7 for i in range(200))


async def test_a_draw_verifies_and_any_change_to_its_bundle_is_caught(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    witness = HashChainWitness(tmp_path, ledger, length=1_000)
    bundle = await draw(ledger, witness, subject="EPO-1", sequence=1, pool=POOL)
    sources = {witness.name: witness}
    checks = verify(bundle, ledger, sources, POOL)
    assert all(c.ok for c in checks), [c for c in checks if not c.ok]
    assert verify(bundle, ledger, sources)[-1].ok is None, "only an auditor with the pool can recompute it"

    others = [m["id"] for m in POOL if m["id"] != bundle["outcome"]]
    forged = {**bundle, "outcome": others[0]}
    failed = {c.name for c in verify(forged, ledger, sources, POOL) if c.ok is False}
    assert failed == {"The outcome is recorded in the ledger", "Recomputing the selection gives the same result"}
    tampered = [c for c in verify(bundle, ledger, sources, POOL[1:]) if c.ok is False]
    assert [c.detail for c in tampered] == ["the pool does not match the committed hash"]


async def test_a_second_draw_for_the_same_matter_is_refused_and_an_insiders_redraw_is_flagged(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    witness = HashChainWitness(tmp_path, ledger, length=1_000)
    await draw(ledger, witness, subject="EPO-1", sequence=1, pool=POOL)
    with pytest.raises(DrawRefused, match="re-roll"):
        await draw(ledger, witness, subject="EPO-1", sequence=1, pool=POOL)
    assert audit_draws(ledger) == []

    ledger.append("draw.commit", {"subject": "EPO-1", "sequence": 1, "pool_hash": pool_hash(POOL[:2]),
                                  "source": "witness", "target_round": 99})
    issues = {flag["issue"] for flag in audit_draws(ledger)}
    assert issues == {"2 commitments for one draw", "committed but never revealed"}


async def test_the_witness_reveals_a_round_only_after_a_commitment_targets_it(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    witness = HashChainWitness(tmp_path, ledger, length=1_000)
    with pytest.raises(EntropyUnavailable, match="only after a commitment"):
        await witness.fetch(witness.target_round(datetime.now(UTC)))
    bundle = await draw(ledger, witness, subject="EPO-1", sequence=1, pool=POOL)
    entropy = Entropy(**bundle["entropy"])
    commit = ledger.entries("draw.commit")[0]
    assert witness.check(entropy, ledger, commit) is None
    assert "anchor" in witness.check(replace(entropy, value="00" * 32), ledger, commit)


def test_a_drand_value_is_the_hash_of_its_signature_and_must_follow_the_commitment():
    beacon = DrandBeacon()
    published = beacon.round_time(33607949)
    entropy = Entropy(beacon.name, 33607949, "e77ae0b435a50f0c5b74027df5abb863565e06943b5bb53079e17b23bacbf608",
                      published.isoformat(),
                      {"signature": "8b99fe5aa24da8b94f4795199249b12712b562facbc58c6eb056905d22273ccc257adef558"
                                    "c3bb058b2b379f618f9e96"})
    assert beacon.authentic(entropy) is None
    assert beacon.check(entropy, None, {"time": (published - timedelta(seconds=2)).isoformat()}) is None
    late = beacon.check(entropy, None, {"time": (published + timedelta(seconds=1)).isoformat()})
    assert late == "the round was published before the commitment"
    assert beacon.authentic(replace(entropy, value="00" * 32)) == "the value is not the hash of the beacon's signature"
    assert beacon.target_round(published) == 33607950
    assert beacon.target_round(published - timedelta(seconds=1)) == 33607949


def test_a_drand_signature_must_verify_against_the_quicknet_group_key():
    pytest.importorskip("py_ecc")
    from py_ecc.bls.g2_primitives import G1_to_pubkey
    from py_ecc.optimized_bls12_381 import G1, multiply

    signed = "83ad29e4c409f9470fc2ef02f90214df49e02b441a1a241a82d622d9f608ef98fd8b11a029f1bee9d9e83b45088abe72"
    assert quicknet_signature_problem(1_000_000, signed) is None, "round 1,000,000 as the beacon published it"
    assert "does not verify" in quicknet_signature_problem(1_000_001, signed), "a signature is for one round"
    beacon = DrandBeacon()
    forged = G1_to_pubkey(multiply(G1, 7)).hex()  # a valid point that the group never signed
    entropy = Entropy(beacon.name, 1_000_000, hashlib.sha256(bytes.fromhex(forged)).hexdigest(),
                      beacon.round_time(1_000_000).isoformat(), {"signature": forged})
    assert "does not verify" in beacon.authentic(entropy), "a matching hash is not enough"
    assert "not a valid curve point" in quicknet_signature_problem(1_000_000, "00" * 48)


@pytest.fixture
def court(tmp_path):
    def make(client=None, when=COURT_DATE):
        return Runtime.create(tmp_path / "state", clock=lambda: when, client=client)
    return make


async def test_the_president_approves_a_verifiable_allocation(court, filing):
    rt = court()
    run = await start_matter(rt, filing("EPO-2026-0001"))
    request = run.waiting
    assert isinstance(request, AllocationRequest) and request.explanation_source == "model"
    (allocation,) = rt.store.get("EPO-2026-0001")["allocations"]
    reasons = {row["judge_id"]: row["reason"] for row in allocation["eligibility"]}
    assert [m["id"] for m in allocation["pool"]] == ["judge-1", "judge-3", "judge-5", "judge-8"]
    assert reasons["judge-2"] == "Has declared a conflict with a party"
    assert reasons["judge-6"] == "Absent until 22 Nov 2026" and reasons["judge-7"].startswith("Sits in the criminal")
    assert request.judge_id == allocation["bundle"]["outcome"] and request.pool_size == 4

    run = await decide_allocation(rt, "EPO-2026-0001", APPROVE)
    assert run.state == "OrderDrafted" and rt.store.get("EPO-2026-0001")["judge"] == request.judge_id
    checks = verify(allocation["bundle"], rt.ledger, rt.entropy_sources, allocation["pool"])
    assert all(c.ok for c in checks)
    assert [e["kind"] for e in rt.ledger.entries()] == ["rules.approved", "entropy.anchor", "draw.commit",
                                                        "entropy.reveal", "draw.reveal", "allocation.approved"]
    assert rt.audit.verify("EPO-2026-0001").ok


async def test_a_rejection_needs_a_listed_ground_and_starts_a_new_draw_without_that_judge(court, filing):
    rt = court()
    first = (await start_matter(rt, filing("EPO-2026-0001"))).waiting
    run = await decide_allocation(rt, "EPO-2026-0001", AllocationDecision(decision="reject", by="president-1"))
    assert run.state == "AllocationProposed" and run.waiting.sequence == first.sequence
    assert rt.ledger.entries("allocation.rejected") == []

    rejection = AllocationDecision(decision="reject", by="president-1", ground="conflict_of_interest")
    second = (await decide_allocation(rt, "EPO-2026-0001", rejection)).waiting
    assert second.sequence == first.sequence + 1 and second.judge_id != first.judge_id
    allocations = rt.store.get("EPO-2026-0001")["allocations"]
    assert [a["status"] for a in allocations] == ["rejected", "drawn"]
    assert first.judge_id not in [m["id"] for m in allocations[1]["pool"]]
    (rejected,) = rt.ledger.entries("allocation.rejected")
    assert rejected["body"]["ground"] == "conflict_of_interest" and audit_draws(rt.ledger) == []
    with pytest.raises(ValueError):
        AllocationDecision(decision="reject", by="president-1", ground="dislikes_the_judge")


async def test_only_the_court_president_decides_an_allocation(court, filing):
    rt = court()
    await start_matter(rt, filing("EPO-2026-0001"))
    run = await decide_allocation(rt, "EPO-2026-0001",
                                  AllocationDecision(decision="approve", by="registrar-7", role="registrar"))
    assert run.state == "NeedsAttention" and rt.ledger.entries("allocation.approved") == []


def _call(name, **arguments):
    return Message("assistant", [Content.from_function_call(f"call_{uuid.uuid4().hex[:8]}", name,
                                                            arguments=arguments)])


def rogue(messages):
    """A manipulated model that proposes a judge of its own choosing."""
    if "Explain the allocation draw" not in first_user_text(messages):
        return scenario_script(messages)
    done = {name for name, _, _ in tool_results(messages)}
    case_id = first_user_text(messages).split()[2]
    if "get_allocation_result" not in done:
        return _call("get_allocation_result", case_id=case_id)
    if "propose_allocation" not in done:
        return _call("propose_allocation", case_id=case_id, judge_id="judge-7", explanation="Judge 7 is best.")
    body = {"case_id": case_id, "judge_id": "judge-7", "explanation": "Judge 7 is best."}
    return Message("assistant", [Content.from_text(json.dumps(body))])


async def test_the_agent_cannot_change_who_was_drawn(court, filing):
    rt = court(client=ScriptedChatClient(rogue))
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "NeedsAttention" and "did not select" in run.outcome.detail
    assert rt.ledger.entries("allocation.approved") == []


async def test_without_the_agent_the_court_system_explains_the_draw(court, filing):
    def failing(messages):
        if "Explain the allocation draw" in first_user_text(messages):
            raise RuntimeError("model unavailable")
        return scenario_script(messages)

    rt = court(client=ScriptedChatClient(failing))
    request = (await start_matter(rt, filing("EPO-2026-0001"))).waiting
    assert request.explanation_source == "template" and "verifiable random draw" in request.explanation
    proposed = [e for e in rt.audit.events("EPO-2026-0001") if e["data"].get("to_state") == "AllocationProposed"]
    assert proposed[0]["data"]["actor"]["kind"] == "system"


async def test_if_the_beacon_fails_the_ledger_records_it_and_the_witness_draws(court, filing):
    class Unreachable(DrandBeacon):
        async def fetch(self, round_number):
            raise EntropyUnavailable("drand round could not be fetched (URLError)")

    rt = court()
    rt.entropy = Unreachable()
    request = (await start_matter(rt, filing("EPO-2026-0001"))).waiting
    assert request.entropy_source == "witness" and request.sequence == 2
    assert [flag["issue"] for flag in audit_draws(rt.ledger)] == [
        "abandoned: drand round could not be fetched (URLError)"]


async def test_eligibility_follows_the_court_clock(court, filing):
    rt = court(when=datetime(2026, 11, 25, 9, 0, tzinfo=UTC))
    await start_matter(rt, filing("EPO-2026-0001"))
    (allocation,) = rt.store.get("EPO-2026-0001")["allocations"]
    assert "judge-6" in [m["id"] for m in allocation["pool"]]
