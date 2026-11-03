"""ADR-003 confirmation: truth table, manifest checks against ceilings, and the scenario's example decisions."""

from pathlib import Path

import pytest

from governed_case_agents.core.policy import (
    LEVEL_CLASSES,
    ActionClass,
    AgentManifest,
    AgentPolicy,
    Level,
    Mode,
    Outcome,
    PolicyDecision,
    PolicyEngine,
    PolicyError,
    PolicyRequest,
    ToolSpec,
)
from governed_case_agents.scenarios.eu_payment_order import CEILINGS

TOOLS = {f"{c.value.lower()}_tool": ToolSpec(f"{c.value.lower()}_tool", c) for c in ActionClass}


def engine(level: Level, mode: Mode) -> PolicyEngine:
    manifest = AgentManifest("agent", level, TOOLS)
    return PolicyEngine({"agent": manifest}, {"agent": AgentPolicy(mode, "registrar")}, "test", validate=False)


def expected(level: Level, cls: ActionClass, mode: Mode) -> Outcome:
    if cls is ActionClass.DECIDE or cls not in LEVEL_CLASSES[level] or mode is Mode.SUSPENDED:
        return Outcome.DENY
    if cls in (ActionClass.READ, ActionClass.TRANSFORM, ActionClass.DRAFT):
        return Outcome.ALLOW
    return {Mode.SHADOW: Outcome.SHADOW, Mode.PRE_APPROVAL: Outcome.REQUIRE_APPROVAL,
            Mode.POST_REVIEW: Outcome.ALLOW_WITH_POST_REVIEW}[mode]


@pytest.mark.parametrize("mode", list(Mode))
@pytest.mark.parametrize("cls", list(ActionClass))
@pytest.mark.parametrize("level", list(Level))
def test_truth_table_covers_every_level_class_and_mode(level, cls, mode):
    decision = engine(level, mode).evaluate(
        PolicyRequest("agent", f"{cls.value.lower()}_tool", "CASE-1", {"case_id": "CASE-1"}))
    assert decision.outcome is expected(level, cls, mode)
    assert decision.policy_version == "test"


def test_no_level_permits_decide():
    assert all(ActionClass.DECIDE not in classes for classes in LEVEL_CLASSES.values())


@pytest.mark.parametrize("cls", [ActionClass.DECIDE, ActionClass.ACT])
def test_manifest_above_ceiling_fails_to_load(cls):
    manifest = AgentManifest("drafting", Level.L2, {"t": ToolSpec("t", cls)})
    with pytest.raises(PolicyError):
        PolicyEngine({"drafting": manifest}, {"drafting": AgentPolicy(Mode.PRE_APPROVAL)}, "v")


def test_policy_for_unknown_agent_or_tool_fails_to_load():
    manifest = AgentManifest("a", Level.L3, {"t": ToolSpec("t", ActionClass.READ)})
    with pytest.raises(PolicyError):
        PolicyEngine({"a": manifest}, {"a": AgentPolicy(Mode.PRE_APPROVAL), "ghost": AgentPolicy(Mode.SHADOW)}, "v")
    with pytest.raises(PolicyError):
        PolicyEngine({"a": manifest}, {"a": AgentPolicy(Mode.PRE_APPROVAL, bounds={"other": {}})}, "v")


def test_agent_without_a_ceiling_in_code_fails_to_load(tmp_path: Path, pack_dir: Path):
    agents = tmp_path / "agents.yaml"
    agents.write_text("agents:\n  rogue_agent:\n    tools:\n      t: {class: READ}\n", encoding="utf-8")
    with pytest.raises(PolicyError, match="no ceiling"):
        PolicyEngine.from_files(agents, pack_dir / "policy.yaml", CEILINGS)


@pytest.fixture
def scenario_engine(pack_dir: Path) -> PolicyEngine:
    return PolicyEngine.from_files(pack_dir / "agents.yaml", pack_dir / "policy.yaml", CEILINGS)


def test_shipped_manifests_and_policy_load_and_are_versioned(scenario_engine):
    assert scenario_engine.version.startswith("2026.11.03-1+")
    assert scenario_engine.mode_for("filing_completeness") is Mode.PRE_APPROVAL


def test_the_allocation_agent_may_propose_but_never_act(scenario_engine, tmp_path: Path, pack_dir: Path):
    request = PolicyRequest("allocation", "propose_allocation", "C-1", {"case_id": "C-1", "judge_id": "judge-1"})
    decision = scenario_engine.evaluate(request)
    assert decision.outcome is Outcome.REQUIRE_APPROVAL and decision.approver_role == "court_president"
    agents = tmp_path / "agents.yaml"
    agents.write_text("agents:\n  filing_completeness:\n    tools: {}\n  allocation:\n    tools:\n"
                      "      assign_judge: {class: ACT}\n", encoding="utf-8")
    with pytest.raises(PolicyError, match="exceeds ceiling L2"):
        PolicyEngine.from_files(agents, pack_dir / "policy.yaml", CEILINGS)


def ask(engine_: PolicyEngine, tool: str, args: dict, bound: str | None = "EPO-1") -> PolicyDecision:
    return engine_.evaluate(PolicyRequest("filing_completeness", tool, bound, args))


def test_form_b_with_listed_codes_requires_registrar_approval(scenario_engine):
    decision = ask(scenario_engine, "send_form_b_notice", {"case_id": "EPO-1", "deficiency_codes": ["D01", "D05"]})
    assert decision.outcome is Outcome.REQUIRE_APPROVAL
    assert decision.approver_role == "registrar"


@pytest.mark.parametrize("codes", [["X01"], ["D01", "X01"], ["D99"], []])
def test_form_b_outside_rule_bounds_is_denied(scenario_engine, codes):
    decision = ask(scenario_engine, "send_form_b_notice", {"case_id": "EPO-1", "deficiency_codes": codes})
    assert decision.outcome is Outcome.DENY
    assert "rule bounds" in decision.reason


def test_reading_another_case_is_denied(scenario_engine):
    assert ask(scenario_engine, "get_filing", {"case_id": "EPO-2"}).outcome is Outcome.DENY


def test_call_without_a_bound_case_is_denied(scenario_engine):
    assert ask(scenario_engine, "get_filing", {"case_id": "EPO-1"}, bound=None).outcome is Outcome.DENY


def test_tool_outside_the_allow_list_is_denied(scenario_engine):
    assert ask(scenario_engine, "issue_payment_order", {"case_id": "EPO-1"}).outcome is Outcome.DENY


def test_stop_button_denies_everything(scenario_engine):
    suspended = scenario_engine.with_mode("filing_completeness", Mode.SUSPENDED)
    assert ask(suspended, "get_filing", {"case_id": "EPO-1"}).outcome is Outcome.DENY
    assert "filing_completeness=suspended" in suspended.version
