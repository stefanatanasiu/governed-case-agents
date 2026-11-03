"""ADR-006 and WP-06: Lithuanian working copies of the claimant's free text, and the checks that guard them."""

import pytest

from governed_case_agents.core.policy import Mode
from governed_case_agents.core.translation import Translation, check_translation, numbers, with_glossary
from governed_case_agents.scenarios.eu_payment_order.workflow import start_matter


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
