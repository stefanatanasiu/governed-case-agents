"""The evaluation harness and the command line."""

from pathlib import Path

from governed_case_agents.cli import main
from governed_case_agents.scenarios.eu_payment_order.evaluation import EvalReport, FilingResult, evaluate_completeness


async def test_harness_runs_the_labelled_set_through_the_workflow(tmp_path):
    report = await evaluate_completeness(tmp_path)
    assert len(report.results) == 8
    assert report.meets_targets and report.recall == 1.0 and report.false_complete_rate == 0.0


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
    assert main(["--state", state, "decide", "EPO-2026-0006", "--approve", "--by", "registrar-7"]) == 0
    assert "AwaitingRectification" in capsys.readouterr().out
    assert main(["--state", state, "audit", "EPO-2026-0006", "--party-view"]) == 0
    assert "verified" in capsys.readouterr().out
