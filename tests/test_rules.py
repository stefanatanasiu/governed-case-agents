"""The deterministic Form A checklist against the labelled seed filings, and rule-pack consistency."""

from pathlib import Path

import pytest

from governed_case_agents.core.policy import PolicyEngine
from governed_case_agents.scenarios.eu_payment_order import CEILINGS
from governed_case_agents.scenarios.eu_payment_order.models import Filing
from governed_case_agents.scenarios.eu_payment_order.rules import RulePack, render_form_b, run_checklist

CASES = [f"EPO-2026-000{i}" for i in range(1, 9)]


@pytest.fixture
def rules(pack_dir: Path) -> RulePack:
    return RulePack.from_yaml(pack_dir / "rules" / "form-a-checklist.yaml")


@pytest.mark.parametrize("case_id", CASES)
def test_checklist_finds_exactly_the_rule_detectable_codes(case_id, filing, labels):
    assert sorted(d.code for d in run_checklist(filing(case_id))) == labels[case_id]["rule_codes"]


def test_policy_bounds_match_the_rectifiable_codes(rules, pack_dir):
    engine = PolicyEngine.from_files(pack_dir / "agents.yaml", pack_dir / "policy.yaml", CEILINGS)
    bounds = engine.policies["filing_completeness"].bounds["send_form_b_notice"]["deficiency_codes"]
    assert bounds == rules.rectifiable
    assert "X01" not in bounds


def test_form_b_lists_each_item_with_its_article(rules, pack_dir):
    template = (pack_dir / "templates" / "form-b-notice.md").read_text(encoding="utf-8")
    text = render_form_b(template, case_id="EPO-X", court="Test court", codes=["D05", "D01"], rules=rules)
    assert "EPO-X" in text and f"{rules.rectification_days} days" in text
    assert text.index(rules.codes["D01"].notice) < text.index(rules.codes["D05"].notice)
    assert "(Art. 7(2)(e))" in text


# One change per checklist item that breaks only that item, on a complete filing (ADR-012, confirmation test 5).
BREAK_ONE = {
    "D01": {"defendant": {"name": "UAB Baldai", "address": "", "country": "LT"}},
    "D02": {"principal_amount": None},
    "D03": {"interest": {"demanded": True, "rate_percent": None, "basis": "", "from_date": "2026-06-15"}},
    "D04": {"claim_description": " "},
    "D05": {"evidence_description": None},
    "D06": {"jurisdiction_ground": ""},
    "D07": {"declaration_signed": False},
    "X01": {"claimant": {"name": "UAB Pirkėjas", "address": "Gedimino pr. 1, Vilnius", "country": "LT"}},
}


@pytest.mark.parametrize("code", sorted(BREAK_ONE))
def test_each_checklist_item_is_found_on_its_own_and_cites_its_provision(code, rules, filing):
    complete = filing("EPO-2026-0001").model_dump(mode="json")
    assert run_checklist(Filing.model_validate(complete)) == []
    broken = Filing.model_validate({**complete, **BREAK_ONE[code]})
    assert [d.code for d in run_checklist(broken)] == [code]
    assert rules.codes[code].article.startswith("Art. "), "every item points to its provision"


def test_every_item_in_the_rule_pack_has_its_own_test(rules):
    assert set(rules.codes) == set(BREAK_ONE)
