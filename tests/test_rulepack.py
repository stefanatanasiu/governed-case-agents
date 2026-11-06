"""ADR-012 confirmation. Test 4: an unsigned or unapproved change to the rule pack is refused at load, and a change
two people approved and the rule authority signed is loaded and anchored in the ledger. Test 3: a case uses the
rules in force on the day its application was received, before and after a change."""

import json
import shutil
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from governed_case_agents.core import rulepack
from governed_case_agents.core.a2a import SigningKey
from governed_case_agents.core.clock import CourtClock
from governed_case_agents.core.rulepack import RulePackRejected
from governed_case_agents.scenarios.eu_payment_order.models import GateDecision
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.workflow import decide, start_matter

APPROVE = GateDecision(decision="approve", by="registrar-7")


@pytest.fixture
def pack(tmp_path, pack_dir, monkeypatch):
    """A copy of the scenario pack, approved under a test rule authority set in deployment configuration."""
    copy = shutil.copytree(pack_dir, tmp_path / "pack")
    key = SigningKey.generate()
    monkeypatch.setenv("GCA_RULES_AUTHORITY", key.public)

    def approve(signer: SigningKey = key) -> dict:
        rulepack.propose(copy, by="curator-1")
        return rulepack.approve(copy, signer, by="approver-2", role="rule_pack_approver")

    approve()
    return copy, approve


def edit(path, old, new):
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_the_scenario_pack_in_the_repository_is_approved_by_two_people(pack_dir):
    assert rulepack.problems(pack_dir) == []
    manifest = json.loads((pack_dir / rulepack.MANIFEST).read_text(encoding="utf-8"))
    assert manifest["proposed_by"] != manifest["approved_by"]["id"]
    assert {"scenario.yaml", "graph.yaml", "policy.yaml", "rules/orders.yaml",
            "templates/form-e-order.md"} <= set(manifest["files"])


def test_a_change_nobody_approved_is_refused_at_load(pack, tmp_path, monkeypatch):
    copy, _ = pack
    edit(copy / "rules" / "orders.yaml", "opposition_days: 30", "opposition_days: 60")
    with pytest.raises(RulePackRejected, match="rules/orders.yaml changed after it was approved"):
        Runtime.create(tmp_path / "state", pack_dir=copy)
    edit(copy / "scenario.yaml", "glossary: rules/glossary.yaml", "glossary: rules/glossary-new.yaml")
    shutil.copy(copy / "rules" / "glossary.yaml", copy / "rules" / "glossary-new.yaml")
    found = rulepack.problems(copy)
    assert "rules/glossary-new.yaml is read but was never approved" in found
    assert "rules/glossary.yaml was approved but is no longer read" in found

    monkeypatch.setenv("GCA_RULES_INTEGRITY", "warn")  # a rule author at work
    with pytest.warns(UserWarning, match="not the approved one"):
        assert Runtime.create(tmp_path / "state", pack_dir=copy).order_rules.opposition_days == 60


def test_a_change_takes_effect_once_a_second_person_approves_and_signs_it(pack, tmp_path):
    copy, approve = pack
    edit(copy / "rules" / "orders.yaml", "opposition_days: 30", "opposition_days: 60")
    rulepack.propose(copy, by="curator-1")
    with pytest.raises(RulePackRejected, match="cannot also approve"):
        rulepack.approve(copy, SigningKey.generate(), by="curator-1", role="rule_pack_approver")
    edit(copy / "rules" / "orders.yaml", "opposition_days: 60", "opposition_days: 90")
    with pytest.raises(RulePackRejected, match="changed after the proposal"):
        rulepack.approve(copy, SigningKey.generate(), by="approver-2", role="rule_pack_approver")

    approve()
    rt = Runtime.create(tmp_path / "state", pack_dir=copy)
    assert rt.order_rules.opposition_days == 90
    (anchored,) = rt.ledger.entries("rules.approved")
    assert anchored["body"]["manifest"] == rulepack.manifest_digest(copy)
    assert anchored["body"]["approved_by"] == {"id": "approver-2", "role": "rule_pack_approver"}
    Runtime.create(tmp_path / "state", pack_dir=copy)
    assert len(rt.ledger.entries("rules.approved")) == 1, "anchored once per approval"


def test_only_the_rule_authority_signs_and_nobody_edits_the_manifest_after(pack, tmp_path):
    copy, approve = pack
    edit(copy / "rules" / "orders.yaml", "opposition_days: 30", "opposition_days: 60")
    approve(SigningKey.generate())
    with pytest.raises(RulePackRejected, match="not the rule authority's"):
        Runtime.create(tmp_path / "state", pack_dir=copy)

    approve()
    manifest = json.loads((copy / rulepack.MANIFEST).read_text(encoding="utf-8"))
    manifest["approved_by"]["id"] = "someone-else"
    (copy / rulepack.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    assert "the manifest was edited after it was signed" in rulepack.problems(copy)


async def test_a_case_uses_the_rules_in_force_on_the_day_it_was_received(pack, tmp_path, filing):
    copy, approve = pack
    checklist = copy / "rules" / "form-a-checklist.yaml"
    (copy / "rules" / "history").mkdir()
    old = copy / "rules" / "history" / "form-a-checklist-0.1.0.yaml"
    shutil.copy(checklist, old)
    edit(old, "effective_from: 2026-10-30", "effective_from: 2008-12-12")
    takes_effect = (datetime.now(UTC) + timedelta(days=10)).date().isoformat()
    edit(checklist, "version: form-a-rules-0.1.0", "version: form-a-rules-0.2.0")
    edit(checklist, "effective_from: 2026-10-30",
         f"effective_from: {takes_effect}\nhistory: [rules/history/form-a-checklist-0.1.0.yaml]")
    edit(checklist, "rectification_days: 30", "rectification_days: 45")
    assert yaml.safe_load(checklist.read_text(encoding="utf-8"))["history"]
    approve()

    rt = Runtime.create(tmp_path / "state", pack_dir=copy)
    await start_matter(rt, filing("EPO-2026-0002"))
    await decide(rt, "EPO-2026-0002", APPROVE)
    CourtClock(tmp_path / "state" / "clock.json").advance(timedelta(days=11))
    later = filing("EPO-2026-0002").model_copy(update={"filing_id": "EPO-2026-0002-2"})
    await start_matter(rt, later)
    await decide(rt, "EPO-2026-0002-2", APPROVE)

    for case_id, days, version in (("EPO-2026-0002", 30, "form-a-rules-0.1.0"),
                                   ("EPO-2026-0002-2", 45, "form-a-rules-0.2.0")):
        waiting = rt.store.get(case_id)["pending_gate"]
        limit = datetime.fromisoformat(waiting["deadline"]) - datetime.fromisoformat(waiting["sent_at"])
        assert limit == timedelta(days=days), case_id
        recorded = {e["data"]["versions"].get("rules_version") for e in rt.audit.events(case_id)}
        assert recorded == {version}, f"{case_id} records the rules it was decided under"
    assert rt.rules.version == "form-a-rules-0.2.0", "outside a run, the newest"
