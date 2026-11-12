"""ADR-006 and WP-06: Lithuanian working copies of the claimant's free text, the checks that guard them, and the court
translator's approval that a translation served abroad or relied on as evidence needs."""

import pytest

from governed_case_agents.core.policy import Mode
from governed_case_agents.core.translation import Translation, check_translation, numbers, with_glossary
from governed_case_agents.scenarios.eu_payment_order.models import (
    AllocationDecision,
    GateDecision,
    OrderDecision,
    Party,
)
from governed_case_agents.scenarios.eu_payment_order.translation import served_abroad
from governed_case_agents.scenarios.eu_payment_order.workflow import (
    approve_translation,
    decide,
    decide_allocation,
    rectify,
    sign_order,
    start_matter,
)

CRITICAL = ["claimant", "defendant", "principal", "interest", "opposition"]


def test_numbers_survive_a_change_of_thousands_separator():
    assert numbers("faktura FV/2026/0518 na kwotę 4 800 EUR z dnia 2 maja 2026") == {"2026/0518", "4800", "2", "2026"}
    assert numbers("invoice FV/2026/0518 for EUR 4,800.00") == {"2026/0518", "480000"}
    assert numbers("EUR 4,800") == numbers("4 800 eurų")


def test_the_glossary_is_marked_for_the_engine_and_checked_afterwards():
    marked, hits = with_glossary("Faktura FV/1 i dowód dostawy WZ/2.", {"faktura": "sąskaita faktūra",
                                                                       "dowód dostawy": "važtaraštis"})
    assert '<mstrans:dictionary translation="sąskaita faktūra">Faktura</mstrans:dictionary>' in marked
    assert hits == {"faktura": "sąskaita faktūra", "dowód dostawy": "važtaraštis"}
    failed = {c["name"] for c in check_translation("Faktura 12, 4 800 EUR", "Sąskaita 12, 4 800 eurų",
                                                   {"faktura": "sąskaita faktūra"}, []) if not c["ok"]}
    assert failed == {"Glossary terms are used"}
    lost = check_translation("Faktura 12 na 4 800 EUR", "Sąskaita faktūra 12", {}, [])
    assert not lost[0]["ok"] and lost[0]["blocking"] and "4800" in lost[0]["detail"]


async def test_a_polish_application_gets_a_lithuanian_working_copy(make_runtime, filing):
    rt = make_runtime()
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "AllocationProposed"
    record = rt.store.get("EPO-2026-0001")
    copy = record["translation"]
    assert (copy["declared"], copy["detected"], copy["blocked"]) == ("pl", "pl", False)
    claim = copy["fields"]["claim_description"]
    assert "sąskaita faktūra" in claim["lt"] and claim["en"].startswith("Sale of 40 office chairs")
    assert all(check["ok"] for entry in copy["fields"].values() for check in entry["checks"])
    assert copy["certified_review"] == ["evidence_description"]
    states = [e["data"].get("to_state") for e in rt.audit.events("EPO-2026-0001") if e["type"] == "gca.transition"]
    assert states[:3] == ["Received", "Translated", "Checked"]
    assert record["document"]["claim_description"].startswith("Sprzedaż"), "the original stays authoritative"


async def test_a_lithuanian_application_is_not_translated(make_runtime, filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0004"))
    assert "translation" not in rt.store.get("EPO-2026-0004")


async def test_a_translation_that_loses_a_number_is_withheld(make_runtime, filing):
    class Lossy:
        name = "lossy"

        async def translate(self, texts, target, source=None):
            return [Translation("Sąskaita faktūra be sumos.", "pl") for _ in texts]

    rt = make_runtime()
    rt.translator = Lossy()
    run = await start_matter(rt, filing("EPO-2026-0001"))
    assert run.state == "AllocationProposed"
    types = [e["type"] for e in rt.audit.events("EPO-2026-0001")]
    assert "gca.translation.withheld" in types
    assert "Translated" not in [e["data"].get("to_state") for e in rt.audit.events("EPO-2026-0001")]
    assert rt.store.get("EPO-2026-0001")["translation"]["blocked"]


async def test_without_the_engine_the_registrar_reads_the_original(make_runtime, filing):
    rt = make_runtime()
    changed = filing("EPO-2026-0001").model_copy(update={
        "claim_description": "Sprzedaż 41 krzeseł biurowych na podstawie umowy z 3 maja 2026 r.; faktura 7 jest "
                             "niezapłacona."})
    run = await start_matter(rt, changed)
    assert run.state == "AllocationProposed" and "translation" not in rt.store.get("EPO-2026-0001")
    unavailable = [e for e in rt.audit.events("EPO-2026-0001") if e["type"] == "gca.agent.unavailable"]
    assert "Machine translation was unavailable" in unavailable[0]["data"]["summary"]


@pytest.mark.parametrize("mode", [Mode.SUSPENDED])
async def test_a_suspended_translation_agent_translates_nothing(make_runtime, filing, mode):
    rt = make_runtime()
    rt.engine = rt.engine.with_mode("translation", mode)
    await start_matter(rt, filing("EPO-2026-0001"))
    decisions = [e for e in rt.audit.events("EPO-2026-0001") if e["type"] == "gca.policy.decision"
                 and e["data"]["details"].get("tool") == "translate_text"]
    assert decisions[0]["data"]["decision"] == "deny" and "translation" not in rt.store.get("EPO-2026-0001")


class Marking:
    """Stands in for the engine: marks each text with the target language, and keeps every number and name."""

    name = "marking"

    async def translate(self, texts, target, source=None):
        return [Translation(f"[{target}] {text}", source or "de") for text in texts]


TRANSLATOR = {"by": "translator-4", "role": "certified_translator"}


async def form_b_sent(rt, filing):
    await start_matter(rt, filing("EPO-2026-0002"))
    await decide(rt, "EPO-2026-0002", GateDecision(decision="approve", by="registrar-7"))
    return next(t for t in rt.store.get("EPO-2026-0002")["translation_tasks"] if t["tier"] == 2)


async def test_a_document_served_abroad_goes_in_the_partys_language_only_once_a_court_translator_approves_it(
        make_runtime, filing):
    """ADR-006, confirmation 4: no translation of a document served abroad is sent without a translator's approval."""
    rt = make_runtime()
    rt.translator = Marking()
    task = await form_b_sent(rt, filing)
    assert (task["kind"], task["party"], task["language"], task["status"]) == ("form_b_notice", "claimant", "de",
                                                                                "open")
    assert task["draft"] == f"[de] {task['original']}" and all(check["ok"] for check in task["checks"])
    assert [m["kind"] for m in rt.store.outbox("EPO-2026-0002")] == ["form_b_notice"], "nothing in German yet"

    with pytest.raises(ValueError, match="certified translator"):
        await approve_translation(rt, "EPO-2026-0002", task["task_id"], text=task["draft"], by="registrar-7",
                                  role="registrar")
    await approve_translation(rt, "EPO-2026-0002", task["task_id"], text=task["draft"], **TRANSLATOR)
    with pytest.raises(ValueError, match="no open translation task"):
        await approve_translation(rt, "EPO-2026-0002", task["task_id"], text=task["draft"], **TRANSLATOR)
    form_b, sent = rt.store.outbox("EPO-2026-0002")
    assert (sent["kind"], sent["payload"]["to"], sent["payload"]["language"], sent["payload"]["text"]) == (
        "translation", "claimant", "de", task["draft"].strip())
    assert sent["payload"]["of"] == form_b["idempotency_key"] and rt.audit.verify("EPO-2026-0002").ok


async def test_without_the_engine_the_court_translator_translates_the_document_from_the_original(make_runtime,
                                                                                                  filing):
    rt = make_runtime()
    task = await form_b_sent(rt, filing)
    assert task["draft"] is None and task["note"].startswith("machine translation was unavailable")
    with pytest.raises(ValueError, match="empty"):
        await approve_translation(rt, "EPO-2026-0002", task["task_id"], text="  ", **TRANSLATOR)
    approved = await approve_translation(rt, "EPO-2026-0002", task["task_id"], text="Aufforderung (Formblatt B).",
                                         **TRANSLATOR)
    assert approved["status"] == "approved" and rt.store.outbox("EPO-2026-0002")[-1]["kind"] == "translation"


async def test_the_evidence_translation_counts_as_certified_only_once_a_court_translator_reviews_it(make_runtime,
                                                                                                    filing):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0001"))
    record = rt.store.get("EPO-2026-0001")
    (task,) = [t for t in record["translation_tasks"] if t["tier"] == 3]
    copy = record["translation"]["fields"]["evidence_description"]["lt"]
    assert (task["status"], task["language"], task["draft"]) == ("open", "lt", copy)
    approved = await approve_translation(rt, "EPO-2026-0001", task["task_id"], text=f"{copy} (patikrinta)",
                                         **TRANSLATOR)
    assert approved["edited"] and not any(m["kind"] == "translation" for m in rt.store.outbox("EPO-2026-0001"))
    (certified,) = [e for e in rt.audit.events("EPO-2026-0001") if e["type"] == "gca.translation.certified"]
    assert certified["data"]["actor"] == {"kind": "human", "id": "translator-4", "role": "certified_translator"}


async def test_evidence_the_claimant_withdrew_is_no_longer_offered_for_certification(make_runtime, filing,
                                                                                    corrected):
    rt = make_runtime()
    await start_matter(rt, filing("EPO-2026-0005"))
    (task,) = [t for t in rt.store.get("EPO-2026-0005")["translation_tasks"] if t["tier"] == 3]
    await decide(rt, "EPO-2026-0005", GateDecision(decision="approve", by="registrar-7"))
    await rectify(rt, "EPO-2026-0005", corrected("EPO-2026-0005").model_copy(update={"evidence_description": None}))
    assert [t["status"] for t in rt.store.get("EPO-2026-0005")["translation_tasks"] if t["tier"] == 3] == [
        "superseded"]
    with pytest.raises(ValueError, match="no open translation task"):
        await approve_translation(rt, "EPO-2026-0005", task["task_id"], text="Konsultavimo sutartis CA-17.",
                                  **TRANSLATOR)


@pytest.mark.parametrize(("country", "expected"), [
    ("LT", []), ("DE", [("defendant", "de")]), ("IE", []), ("BE", [("defendant", None)]),
    (None, [("defendant", None)])])
def test_a_party_abroad_gets_a_translation_task_even_where_the_court_cannot_tell_its_language(country, expected):
    document = {"court_country": "LT", "language": "lt", "claimant": {"country": "LT"},
                "defendant": {"country": country}}
    order = {"kind": "form_e_order", "idempotency_key": "k",
             "payload": {"to": "defendant", "copy_to": "claimant", "text": "Order"}}
    assert [(party, language) for _, party, language in served_abroad(document, [order])] == expected


async def test_where_the_court_cannot_tell_the_language_the_court_translator_chooses_it(make_runtime, filing):
    rt = make_runtime()
    belgian = Party(name="Atelier Bruxellois SA", address="Rue de la Loi 1, 1000 Bruxelles", country="BE")
    await start_matter(rt, filing("EPO-2026-0001").model_copy(update={"defendant": belgian}))
    request = (await decide_allocation(rt, "EPO-2026-0001", AllocationDecision(decision="approve",
                                                                               by="president-1"))).waiting
    await sign_order(rt, "EPO-2026-0001", OrderDecision(decision="sign", by=request.judge_id, confirmed=CRITICAL))
    tasks = {t["party"]: t for t in rt.store.get("EPO-2026-0001")["translation_tasks"] if t["tier"] == 2}
    assert (tasks["defendant"]["language"], tasks["claimant"]["language"]) == (None, "pl")
    assert tasks["defendant"]["draft"] is None and "(BE)" in tasks["defendant"]["note"]
    with pytest.raises(ValueError, match="Choose the language"):
        await approve_translation(rt, "EPO-2026-0001", tasks["defendant"]["task_id"], text="Injonction", **TRANSLATOR)
    await approve_translation(rt, "EPO-2026-0001", tasks["defendant"]["task_id"], text="Injonction de payer",
                              language="fr", **TRANSLATOR)
    sent = rt.store.outbox("EPO-2026-0001")[-1]
    assert (sent["kind"], sent["payload"]["to"], sent["payload"]["language"]) == ("translation", "defendant", "fr")
