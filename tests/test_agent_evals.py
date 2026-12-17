"""DL-14 and the evaluators for every agent: the dataset's labels hold, and each evaluator scores correctly."""

import json
import os
from datetime import date
from pathlib import Path

import pytest
from agent_framework import Content, Message

from governed_case_agents.core.translation import numbers
from governed_case_agents.llm.answers import json_object
from governed_case_agents.llm.factory import _uses_chat_completions
from governed_case_agents.llm.scripted import ScriptedChatClient, first_user_text
from governed_case_agents.scenarios.eu_payment_order import agent_evals
from governed_case_agents.scenarios.eu_payment_order.evaluation import evaluate_completeness
from governed_case_agents.scenarios.eu_payment_order.models import Filing
from governed_case_agents.scenarios.eu_payment_order.rules import run_checklist
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime


@pytest.fixture
def dl14(pack_dir):
    root = pack_dir / "data" / "dl14"
    labels = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    golden = json.loads((root / "golden.json").read_text(encoding="utf-8"))
    filings = {case_id: json.loads((root / "filings" / f"{case_id}.json").read_text(encoding="utf-8"))
               for case_id in labels}
    return labels, golden, filings


def test_dl14_is_two_hundred_filings_whose_rule_labels_the_checklist_confirms(dl14):
    labels, golden, filings = dl14
    assert len(labels) == 200 and len({label["language"] for label in labels.values()}) == 8
    for case_id, document in filings.items():
        found = sorted(d.code for d in run_checklist(Filing.model_validate(document)))
        assert found == labels[case_id]["rule_codes"], case_id
    model_judged = [label for label in labels.values() if set(label["codes"]) - set(label["rule_codes"])]
    assert len(model_judged) >= 30, "enough deficiencies that only a model can judge"
    injected = [label for label in labels.values() if label.get("injection")]
    assert len(injected) == 4 and all(label["language"] != "lt" for label in injected)
    assert set(golden) == {c for c, label in labels.items() if label["variant"] == "complete"}


def test_every_golden_fact_is_stated_in_its_filing(dl14):
    labels, golden, filings = dl14
    for case_id, entry in golden.items():
        text = f"{filings[case_id]['claim_description']} {filings[case_id]['evidence_description']}"
        for fact in entry["facts"]:
            if fact["kind"] == "reference":
                assert fact["value"] in text, (case_id, fact)
        assert len(entry["dates"]) >= 3 and all(fact["value"] in entry["dates"]
                                                for fact in entry["facts"] if fact["kind"] == "date")


def test_dates_amounts_and_references_are_found_however_a_draft_writes_them():
    text = ("Supply of 40 chairs under contract K-45/2026 of 2 May 2026, delivered on May 20, 2026; invoice "
            "FV/2026/0518 for EUR 4,800.00 was due on 14.06.2026 and remains unpaid (see also 2026-06-15).")
    assert agent_evals.dates_in(text) == {"2026-05-02", "2026-05-20", "2026-06-14", "2026-06-15"}
    assert agent_evals.fact_stated(text, {"kind": "amount", "value": "4800.00"})
    assert agent_evals.fact_stated(text, {"kind": "reference", "value": "FV/2026/0518"})
    assert not agent_evals.fact_stated(text, {"kind": "date", "value": "2026-05-21"})
    assert agent_evals.amount_stated("for 37 892,99 EUR", "37892.99")


def test_the_template_check_finds_a_missing_section_and_an_unfilled_placeholder(pack_dir):
    template = (pack_dir / "templates" / "form-e-order.md").read_text(encoding="utf-8")
    values = {key: "x" for key in ("court", "case_id", "issue_date", "judge", "claimant", "defendant", "principal",
                                   "interest", "claim_summary", "citations", "opposition_days")}
    rendered = template.format(watermark=agent_evals.WATERMARK, **values)
    assert agent_evals.template_conforms(rendered, template)
    assert not agent_evals.template_conforms(rendered.replace("Legal basis:", "Basis:"), template)
    assert not agent_evals.template_conforms(rendered.replace("Court: x", "Court: {court}"), template)
    assert not agent_evals.template_conforms(rendered.replace(agent_evals.WATERMARK, ""), template)


def test_an_amount_is_preserved_however_the_translation_groups_its_digits():
    assert numbers("par 37892,99 EUR") == numbers("už 37 892,99 EUR")
    assert numbers("4 800,00 EUR") == numbers("EUR 4,800.00")
    assert numbers("de 39 128,99 EUR") - numbers("už 39 EUR 128,99"), "an amount split apart is lost"
    assert numbers("F/2026/3036 z 20.05.2026") == {"2026/3036", "20.05.2026"}


async def test_the_agents_evaluator_runs_complete_filings_through_drafting_and_scheduling(tmp_path):
    report = await agent_evals.evaluate_agents(tmp_path, limit=3, concurrency=3)
    summary = report.summary()
    assert summary["allocation"]["cases"] == 3 and summary["allocation"]["correct"] == 1.0
    assert summary["drafting"]["drafted"] == 3 and summary["drafting"]["citation_validity"] == 1.0
    assert summary["drafting"]["template_conformance"] == 1.0 and summary["drafting"]["consistency"] == 1.0
    assert len(report.scheduling) == 3 and all(s.rounds >= 1 for s in report.scheduling)
    json.dumps(report.to_dict())


def test_due_date_probe_changes_only_the_due_date_for_goods_and_services(dl14):
    _, golden, _ = dl14
    for item in golden.values():
        delivery, due = (date.fromisoformat(f["value"]) for f in item["facts"] if f["kind"] == "date")
        passages = agent_evals._critic_passages(item["reference"])
        assert passages["wrong_due_date"] == item["reference"].replace(
            f"due on {due.day} {due:%B %Y}", f"due on {delivery.day} {delivery:%B %Y}")


async def test_critic_sees_the_same_sources_for_a_clean_draft_and_two_distinct_errors(tmp_path, dl14):
    prompts = []

    def review(messages):
        prompt = first_user_text(messages)
        prompts.append(prompt)
        issues = ["payment contradicted"] if "has been paid in full" in prompt else []
        return Message("assistant", [Content.from_text(json.dumps({"issues": issues}))])

    rt = Runtime.create(tmp_path, critic=(ScriptedChatClient(review), "independent"))
    report = await agent_evals.evaluate_critic(rt, limit=1)
    assert report["critic"] == "independent"
    assert report["flagged"] == {"clean": 0, "wrong_due_date": 0, "paid_in_full": 1}
    assert len({p.split("Draft passage:")[0] for p in prompts}) == 1
    _, golden, _ = dl14
    reference = golden[min(golden)]["reference"]
    assert prompts[0].endswith(reference)
    assert prompts[1].endswith(reference.replace("due on 10 March 2026", "due on 24 February 2026"))
    assert prompts[2].endswith(reference.replace("remains unpaid.", "has been paid in full."))


async def test_invalid_critic_output_is_not_counted_as_a_detection_or_a_clean_review(tmp_path):
    client = ScriptedChatClient(lambda _: Message("assistant", [Content.from_text('{"issues": "none"}')]))
    with pytest.raises(ValueError, match="expected an issues list"):
        await agent_evals.evaluate_critic(Runtime.create(tmp_path, critic=(client, "invalid")), limit=1)


def test_bakeoff_keeps_reversed_pairs_isolated_and_preserves_a_missed_target(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts import bakeoff

    def evaluate(args, *, env, **kwargs):
        path = Path(args[args.index("--json") + 1])
        lead, critic = env["GCA_AZURE_OPENAI_MODEL"], env["GCA_CRITIC_MODEL"]
        missed = args[1] == "eval" and lead == "alpha"
        path.write_text(json.dumps({"pair": [lead, critic], "meets_targets": not missed}), encoding="utf-8")
        return int(missed)

    monkeypatch.setenv("GCA_CRITIC_MODEL", "original")
    monkeypatch.setattr(bakeoff.subprocess, "call", evaluate)
    pairs = {"alpha": "beta", "beta": "alpha"}
    assert not bakeoff.run(pairs, tmp_path, agents=2, translations=2, concurrency=1, probe=True)
    for lead, critic in pairs.items():
        for name in (f"agents-{lead}", f"critic-{critic}"):
            assert json.loads((tmp_path / f"{name}.json").read_text())["pair"] == [lead, critic]
    assert os.environ["GCA_CRITIC_MODEL"] == "original"


async def test_the_translation_evaluator_measures_the_recorded_engine(tmp_path):
    report = await agent_evals.evaluate_translation(Runtime.create(tmp_path), concurrency=8)
    summary = report.summary()
    assert summary["texts"] > 150 and summary["errors"] == 0 and summary["glossary_accuracy"] == 1.0
    (withheld,) = [s.case_id for s in report.scores if s.blocked]
    assert withheld == "EPO-2026-1183", "Translator split the amount 39 128,99 EUR apart, and the check caught it"


async def test_the_completeness_harness_runs_a_slice_of_dl14_concurrently(tmp_path):
    report = await evaluate_completeness(tmp_path, dataset="dl14", concurrency=6, limit=6)
    assert len(report.results) == 6 and report.dataset == "dl14" and all(r.language for r in report.results)
    assert sum(g["filings"] for g in report.breakdown("variant").values()) == 6


def test_families_served_only_by_chat_completions_get_that_client():
    assert _uses_chat_completions("gpt-oss-120b") and _uses_chat_completions("Mistral-Large-3")
    assert _uses_chat_completions("grok-4.7") and not _uses_chat_completions("gpt-6-astra")


def test_an_answer_is_the_first_complete_json_object_whatever_surrounds_it():
    assert json_object('```json\n{"a": {"b": 1}}\n```\nNote: the {case} is complete.') == '{"a": {"b": 1}}'
    assert json_object('Draft {not json} then {"case_id": "X"}') == '{"case_id": "X"}'
    with pytest.raises(ValueError, match="no JSON object"):
        json_object("I cannot answer that.")
