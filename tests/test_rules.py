"""The deterministic Form A checklist against the labelled seed filings, and rule-pack consistency."""

from pathlib import Path

import pytest

from governed_case_agents.core.policy import PolicyEngine
from governed_case_agents.scenarios.eu_payment_order import CEILINGS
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
