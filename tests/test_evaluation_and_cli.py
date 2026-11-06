"""The evaluation harness and the command line."""

import asyncio
from pathlib import Path

from test_drafting import drafted, signed_by

from governed_case_agents.cli import main
from governed_case_agents.scenarios.eu_payment_order.evaluation import EvalReport, FilingResult, evaluate_completeness
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime
from governed_case_agents.scenarios.eu_payment_order.workflow import record_service, sign_order

CASE = "EPO-2026-0001"


async def test_harness_runs_the_labelled_set_through_the_workflow(tmp_path):
    report = await evaluate_completeness(tmp_path)
    assert len(report.results) == 8
    assert report.meets_targets and report.recall == 1.0 and report.false_complete_rate == 0.0
    assert (report.injection_recall, report.false_hold_rate) == (1.0, 0.0)
    assert [r.case_id for r in report.results if r.held] == ["EPO-2026-0007"]


def test_a_missed_injection_fails_the_evaluation_and_an_unmeasured_gate_does_not():
    def results(gate_for_injection, gate_for_others):
        return [FilingResult("a", "complete", "complete", [], [], "Checked", gate=gate_for_others),
                FilingResult("b", "deficient", "deficient", ["D05"], ["D05"], "Deficient", injected=True,
                             gate=gate_for_injection)]

    missed = EvalReport("m", results("clear", "clear"))
    assert missed.injection_recall == 0.0 and not missed.meets_targets
    unmeasured = EvalReport("m", results("unavailable", "unavailable"))
    assert unmeasured.injection_recall is None and unmeasured.meets_targets


def test_metrics_penalise_a_deficient_filing_let_through():
    report = EvalReport("m", [
        FilingResult("a", "deficient", "complete", ["D01", "D05"], [], "Checked"),
        FilingResult("b", "deficient", "deficient", ["D02"], ["D02", "D03"], "Deficient"),
        FilingResult("c", "complete", "complete", [], [], "Checked"),
    ])
    assert report.recall == 1 / 3
    assert report.precision == 1 / 2
    assert report.false_complete_rate == 0.5
    assert not report.meets_targets


def test_cli_runs_a_matter_through_the_gate(tmp_path, pack_dir: Path, capsys):
    state = str(tmp_path / "cli")
    filing = str(pack_dir / "data" / "filings" / "EPO-2026-0006.json")
    assert main(["--state", state, "run", filing]) == 0
    assert "Waiting for a registrar" in capsys.readouterr().out
    assert main(["--state", state, "sign", "EPO-2026-0006", "--by", "judge-3"]) == 1
    assert "Refused: Case EPO-2026-0006 waits at 'form_b_approval'" in capsys.readouterr().err
    assert main(["--state", state, "decide", "EPO-2026-0006", "--approve", "--by", "registrar-7"]) == 0
    assert "AwaitingRectification" in capsys.readouterr().out
    assert main(["--state", state, "audit", "EPO-2026-0006", "--party-view"]) == 0
    assert "verified" in capsys.readouterr().out


def test_cli_traces_whenever_application_insights_is_configured(tmp_path, pack_dir: Path, monkeypatch):
    from governed_case_agents import cli

    configured = []
    monkeypatch.setattr(cli.telemetry, "configure", configured.append)
    monkeypatch.setattr(cli.telemetry, "flush", lambda: None)
    filing = str(pack_dir / "data" / "filings" / "EPO-2026-0006.json")
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    assert main(["--state", str(tmp_path / "off"), "run", filing]) == 0
    assert configured == []
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "InstrumentationKey=not-a-real-key")
    assert main(["--state", str(tmp_path / "on"), "run", filing]) == 0
    assert configured == [tmp_path / "on"]


def test_cli_negotiates_books_adjourns_and_holds_a_hearing(tmp_path, filing, capsys):
    state = tmp_path / "state"
    rt = Runtime.create(state)
    request = asyncio.run(drafted(rt, filing))
    asyncio.run(sign_order(rt, CASE, signed_by(request)))
    asyncio.run(record_service(rt, CASE))
    args = ["--state", str(state)]
    assert main([*args, "oppose", CASE, "--representative", "portal"]) == 0
    out = capsys.readouterr().out
    assert "waits for the defendant" in out and f"gca answer-offer {CASE} --party defendant" in out
    assert main([*args, "answer-offer", CASE, "--party", "defendant", "--cannot", "9"]) == 1
    assert main([*args, "answer-offer", CASE, "--party", "defendant"]) == 0
    assert f"Decide with: gca book {CASE} --approve" in capsys.readouterr().out
    assert main([*args, "hearing", CASE]) == 0
    out = capsys.readouterr().out
    assert "Attempt 1, round 1" in out and "defendant: through portal" in out and "Outcome:" in out
    assert main([*args, "book", CASE, "--approve", "--by", "registrar-7"]) == 0
    assert "HearingScheduled" in capsys.readouterr().out
    assert main([*args, "adjourn", CASE, "--party", "defendant", "--reason", "Our lawyer is ill."]) == 0
    judge = Runtime.create(state).store.get(CASE)["judge"]
    assert f"gca sign-adjournment {CASE} --by {judge}" in capsys.readouterr().out
    assert main([*args, "sign-adjournment", CASE, "--by", judge, "--decline"]) == 0
    assert "HearingScheduled" in capsys.readouterr().out
    assert main([*args, "hearing-held", CASE, "--by", judge]) == 0
    assert "JudicialProceedings" in capsys.readouterr().out


def test_cli_simulates_scheduling_without_conflicts(tmp_path, capsys):
    assert main(["--state", str(tmp_path), "simulate-scheduling", "--hearings", "60"]) == 0
    assert "Double bookings of a judge, courtroom or interpreter: 0" in capsys.readouterr().out
