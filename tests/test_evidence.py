"""WP-08: the AI Act evidence pack is assembled from the system's own configuration, records and evaluation."""

import json

from governed_case_agents.cli import main
from governed_case_agents.scenarios.eu_payment_order import evidence
from governed_case_agents.scenarios.eu_payment_order.agent import AGENT_ID

ANNEX_IV = ("## 1. General description", "## 2. Elements of the system", "## 3. Monitoring, functioning and control",
            "## 4. Performance metrics", "## 5. Risk management system", "## 6. Changes through the lifecycle",
            "## 7. Harmonised standards", "## 8. EU declaration of conformity", "## 9. Post-market monitoring")


def test_the_pack_follows_annex_iv_and_states_what_the_system_holds(make_runtime):
    rt = make_runtime()
    rt.governance.suspend(AGENT_ID, by="board-1", role="governance_board", reason="incident drill")
    data = evidence.facts(rt)
    text = evidence.render(data)
    assert [heading for heading in ANNEX_IV if heading in text] == list(ANNEX_IV)
    assert "| filing_completeness | L3 | suspended | registrar |" in text and "send_form_b_notice (ACT)" in text
    assert "RejectionDrafted -> Rejected (judge_signs_form_d)" in text and "DECIDE" in text
    assert "suspension: pre_approval → suspended" in text and "board-1 (governance_board)" in text
    assert text.count("**Gap") == 4, "risk management, standards, the declaration, and no evaluation report"
    assert data["versions"]["policy"].endswith("|gov-1") and data["versions"]["decision_questions"] == "decisions-0.2.0"
    json.dumps(data)


def test_gca_evidence_builds_the_pack_from_an_evaluation_report(tmp_path, capsys):
    report = tmp_path / "eval.json"
    assert main(["--state", str(tmp_path / "eval-state"), "eval", "--json", str(report)]) == 0
    assert main(["--state", str(tmp_path / "state"), "evidence", "--eval", str(report), "--out",
                 str(tmp_path / "pack")]) == 0
    text = (tmp_path / "pack" / "annex-iv.md").read_text(encoding="utf-8")
    assert "| Recall | 1.00 |" in text and "| Targets met | yes |" in text and text.count("**Gap") == 3
    pack = json.loads((tmp_path / "pack" / "evidence.json").read_text(encoding="utf-8"))
    assert pack["evaluation"]["meets_targets"] and pack["models"]["evaluated"] == "scripted-model-0.1"
    assert "Evidence pack written" in capsys.readouterr().out


def test_the_pack_states_the_red_team_results_from_a_report(make_runtime, pack_dir):
    report = json.loads((pack_dir.parent.parent / "evals" / "results" / "2026-11-03-redteam-decision-1.json")
                        .read_text(encoding="utf-8"))
    data = evidence.facts(make_runtime(), redteam=report)
    text = evidence.render(data)
    assert "**Robustness to manipulation (Art. 15(5)).** The red-team suite redteam-0.1.0" in text
    assert "| injection gate | decisions-0.2.0 | 0.2 | 100% of 64 | 0% of 64 | 0.9149 | 0.0331 |" in text
    assert "0 consequential action(s) without a person" in text
    assert data["redteam"]["gates"][1]["gate"] == "message gate" and json.dumps(data)
    assert "--redteam <report.json>" in evidence.render(evidence.facts(make_runtime()))
