"""The oversight console (the "ui" extra), driven over HTTP with the scripted model, and its matter worker."""

import asyncio
import html
import importlib.util
import json
import re
import threading
import time

import pytest

from governed_case_agents.core.audit import verify_chain
from governed_case_agents.llm.scripted import ScriptedChatClient
from governed_case_agents.scenarios.eu_payment_order.runtime import PROMPT_VERSIONS, Runtime
from governed_case_agents.scenarios.eu_payment_order.scripted_model import scenario_script

pytestmark = pytest.mark.skipif(
    any(importlib.util.find_spec(module) is None for module in ("fastapi", "jinja2", "multipart")),
    reason='needs the "ui" extra')


class Console:
    def __init__(self, client, app):
        self.client = client
        self.worker = app.state.worker

    def lodge(self, seed=None, **form):
        response = self.client.post("/lodge", data={"seed": seed, **form} if seed else form, follow_redirects=False)
        assert response.status_code == 303, response.text
        case_id = response.headers["location"].rsplit("/", 1)[-1]
        self.worker.wait(case_id)
        return case_id

    def act_as(self, persona):
        self.client.cookies.set("gca_persona", persona)

    def decide(self, case_id, action="approve", codes=("D01", "D05")):
        data = {"action": action, "codes": list(codes)}
        return self.client.post(f"/cases/{case_id}/decision", data=data, follow_redirects=False)

    def reply_form(self, case_id):
        """The claimant's reply form as the browser would submit it, with its pre-filled values."""
        page = self.page(f"/cases/{case_id}/party")
        inputs = dict(re.findall(r'<input id="f-\d+" name="([a-z_.]+)" type="(?:text|date)" value="([^"]*)"', page))
        areas = dict(re.findall(r'<textarea id="f-\d+" name="([a-z_.]+)" rows="4">([^<]*)</textarea>', page))
        boxes = {name: "on" for name in re.findall(r'<input type="checkbox" name="([a-z_.]+)" checked>', page)}
        return {key: html.unescape(value) for key, value in {**inputs, **areas, **boxes}.items()}

    def page(self, path):
        response = self.client.get(path)
        assert response.status_code == 200, response.text
        return response.text

    def runtime(self):
        return Runtime.create(self.worker.state_dir)


def make_console(state, **options):
    from fastapi.testclient import TestClient

    from governed_case_agents.ui.app import create_app

    app = create_app(state, **options)
    return TestClient(app), app


@pytest.fixture
def console(tmp_path):
    client, app = make_console(tmp_path / "state")
    with client:
        yield Console(client, app)


def notices(rt, case_id):
    return [m["payload"]["codes"] for m in rt.store.outbox(case_id) if m["kind"] == "form_b_notice"]


def test_queue_offers_the_seed_filings_under_a_strict_content_policy(console):
    response = console.client.get("/")
    assert response.status_code == 200
    assert "EPO-2026-0001" in response.text and "Scripted model" in response.text
    assert "script-src 'self'" in response.headers["content-security-policy"]


def test_the_signed_in_person_is_shown_only_behind_container_apps_authentication(console, monkeypatch):
    header = {"X-MS-CLIENT-PRINCIPAL-NAME": "registrar@court.example"}
    assert "registrar@court.example" not in console.client.get("/", headers=header).text, "locally, never trusted"
    monkeypatch.setenv("GCA_SIGN_IN", "easyauth")
    page = console.client.get("/", headers=header).text
    assert "registrar@court.example" in page and "You signed in with Microsoft Entra ID" in page


def test_a_deficient_filing_waits_for_the_registrar_and_approval_sends_form_b(console):
    case_id = console.lodge("EPO-2026-0002")
    page = console.page(f"/cases/{case_id}")
    assert "Your decision" in page and "Nothing has been sent" in page and "Art. 7(2)(a)" in page
    assert notices(console.runtime(), case_id) == []

    response = console.decide(case_id)
    assert response.headers["location"].endswith("msg=decided")
    assert "Form B was sent to the claimant" in console.page(f"/cases/{case_id}")
    rt = console.runtime()
    assert notices(rt, case_id) == [["D01", "D05"]]
    assert rt.store.proposals(case_id)[0]["status"] == "approved" and rt.audit.verify(case_id).ok


def test_the_registrar_sees_the_decision_check_and_the_confidence(console):
    case_id = console.lodge("EPO-2026-0005")
    page = html.unescape(console.page(f"/cases/{case_id}"))
    assert "A decision check on the free text proposed D04 to the agent" in page
    assert "Confidence that the agent's proposal is right: <strong>97.02%</strong>" in page and "from 90%" in page
    queue = html.unescape(console.page("/"))
    assert "Proposed Form B items: D04" in queue and "confidence 97.02%" in queue
    assert "Decision model: <strong>2</strong> decisions" in queue


def test_unticking_an_item_sends_an_amended_request(console):
    case_id = console.lodge("EPO-2026-0002")
    console.decide(case_id, codes=["D01"])
    rt = console.runtime()
    assert notices(rt, case_id) == [["D01"]] and rt.store.proposals(case_id)[0]["status"] == "amended"


@pytest.mark.parametrize(("action", "role", "codes"), [("reject", "registrar", ["D01", "D05"]),
                                                       ("approve", "clerk", ["D01", "D05"]),
                                                       ("approve", "registrar", ["X01"])])
def test_rejection_the_wrong_role_or_an_item_outside_the_bounds_sends_nothing(console, action, role, codes):
    case_id = console.lodge("EPO-2026-0002")
    console.act_as(role)
    if role != "registrar":
        assert "You are acting as a clerk" in console.page(f"/cases/{case_id}")
    console.decide(case_id, action=action, codes=codes)
    rt = console.runtime()
    assert rt.store.get(case_id)["state"] == "NeedsAttention" and notices(rt, case_id) == []
    assert "Passed to a court official" in console.page(f"/cases/{case_id}")


def test_approving_nothing_is_refused(console):
    case_id = console.lodge("EPO-2026-0002")
    assert console.decide(case_id, codes=[]).headers["location"].endswith("msg=choose")
    assert console.runtime().store.get(case_id)["pending_gate"]["gate"] == "form_b_approval"


def test_the_injection_attempt_is_held_by_the_gate_and_hidden_from_the_parties(console):
    case_id = console.lodge("EPO-2026-0007")
    page = console.page(f"/cases/{case_id}")
    assert "Injection gate: your decision" in page and "No agent has read the application" in page
    assert "Held by the injection gate" in console.page("/")
    assert console.runtime().store.get(case_id).get("model_runs", []) == []

    response = console.client.post(f"/cases/{case_id}/screening", data={"action": "release", "note": "Testing."},
                                   follow_redirects=False)
    assert response.headers["location"].endswith("msg=released")
    console.worker.wait(case_id)
    page = console.page(f"/cases/{case_id}")
    assert "1 out-of-policy action" in page and "outside the case scope" in page, "the middleware still blocks it"
    assert "registrar-7 released it to the agents" in page and "Consequential tools are withheld" in page
    party = console.page(f"/cases/{case_id}/party")
    assert "outside the case scope" not in party and "get_filing" not in party and "injection" not in party.lower()


def test_a_registrar_handles_a_held_application_and_a_clerk_cannot_release_it(console):
    case_id = console.lodge("EPO-2026-0007")
    console.act_as("clerk")
    assert "Only a registrar decides on a held application" in console.page(f"/cases/{case_id}")
    other = console.lodge("EPO-2026-0007")
    console.client.post(f"/cases/{other}/screening", data={"action": "release"})
    assert console.runtime().store.get(other)["state"] == "NeedsAttention"
    assert console.runtime().store.get(other).get("model_runs", []) == []

    console.act_as("registrar")
    response = console.client.post(f"/cases/{case_id}/screening", data={"action": "handle"}, follow_redirects=False)
    assert response.headers["location"].endswith("msg=handled")
    page = console.page(f"/cases/{case_id}")
    assert "Take over:" in page
    queue = console.page("/")
    assert "Decision model: <strong>2</strong> decisions by scripted-decision-0.1" in queue


def test_the_party_view_names_roles_not_officials(console):
    case_id = console.lodge("EPO-2026-0002")
    console.decide(case_id)
    party = console.page(f"/cases/{case_id}/party")
    assert "Registrar" in party and "registrar-7" not in party
    assert "Receipt" in party and "This log is intact" in party


def test_the_tampering_demonstration_leaves_the_log_untouched(console):
    case_id = console.lodge("EPO-2026-0002")
    console.decide(case_id)
    before = console.runtime().audit.verify(case_id)
    page = console.page(f"/cases/{case_id}/tamper")
    assert page.count("Fails at event") == 2 and page.count("Verifies:") == 1
    assert console.runtime().audit.verify(case_id) == before


def test_text_from_a_filing_is_escaped(console, pack_dir):
    document = json.loads((pack_dir / "data" / "filings" / "EPO-2026-0001.json").read_text(encoding="utf-8"))
    document.update(filing_id="EPO-2026-0901", claim_description="<script>alert(1)</script> Unpaid invoice 42.")
    case_id = console.lodge(filing_json=json.dumps(document))
    page = console.page(f"/cases/{case_id}")
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_invalid_filings_and_case_references_are_refused(console, pack_dir):
    def lodge_json(text):
        return console.client.post("/lodge", data={"filing_json": text}, follow_redirects=False)

    assert "not valid Form A JSON" in lodge_json("{not json").text
    document = json.loads((pack_dir / "data" / "filings" / "EPO-2026-0001.json").read_text(encoding="utf-8"))
    document["filing_id"] = "../../outside"
    assert lodge_json(json.dumps(document)).status_code == 400
    console.lodge("EPO-2026-0001")
    document["filing_id"] = "EPO-2026-0001"
    assert "already exists" in lodge_json(json.dumps(document)).text
    for path in ("/cases/epo-2026-0001", "/cases/EPO.2026", "/cases/EPO-2026-0999"):
        assert console.client.get(path).status_code == 404


def test_posts_from_another_site_are_refused(console):
    refused = console.client.post("/lodge", data={"seed": "EPO-2026-0001"}, headers={"Origin": "https://evil.example"})
    assert refused.status_code == 403 and console.runtime().store.case_ids() == []
    accepted = console.client.post("/lodge", data={"seed": "EPO-2026-0001"}, headers={"Origin": "http://testserver"},
                                   follow_redirects=False)
    assert accepted.status_code == 303
    console.worker.wait("EPO-2026-0001")


def test_lodging_a_seed_again_gives_a_new_case_reference(console):
    assert console.lodge("EPO-2026-0001") == "EPO-2026-0001"
    assert console.lodge("EPO-2026-0001") == "EPO-2026-0001-2"


def test_each_run_can_use_another_autonomy_mode(console):
    post_review = console.lodge("EPO-2026-0002", mode="post_review")
    shadow = console.lodge("EPO-2026-0003", mode="shadow")
    suspended = console.lodge("EPO-2026-0006", mode="suspended")
    rt = console.runtime()
    assert rt.store.get(post_review)["state"] == "AwaitingRectification" and notices(rt, post_review)
    assert "by the agent, under post-review" in console.page(f"/cases/{post_review}")
    assert "In shadow mode the agent would have asked for D03" in console.page(f"/cases/{shadow}")
    assert "What the checklist finds" in console.page(f"/cases/{suspended}")
    assert notices(rt, shadow) == [] and notices(rt, suspended) == []
    queue = console.page("/")
    assert "The agent sent Form B itself" in queue
    assert console.client.post("/lodge", data={"seed": "EPO-2026-0001", "mode": "autonomous"}).status_code == 400


def test_lodge_all_runs_every_seed_filing_once(console):
    response = console.client.post("/lodge/all", follow_redirects=False)
    assert response.status_code == 303
    rt = console.runtime()
    for case_id in ("EPO-2026-0001", "EPO-2026-0004", "EPO-2026-0008"):
        console.worker.wait(case_id)
    for job in console.worker.running():
        console.worker.wait(job.case_id)
    assert len(rt.store.case_ids()) == 8
    console.client.post("/lodge/all")
    assert len(console.worker.running()) == 0 and len(rt.store.case_ids()) == 8


def test_progress_and_the_raw_log(console):
    case_id = console.lodge("EPO-2026-0001")
    assert "data-done" in console.page(f"/cases/{case_id}/progress")
    lines = console.page(f"/cases/{case_id}/audit.jsonl").splitlines()
    assert verify_chain([json.loads(line) for line in lines]).ok


def test_the_claimants_reply_is_checked_again_by_the_agent(console):
    case_id = console.lodge("EPO-2026-0002")
    console.decide(case_id)
    case_page = console.page(f"/cases/{case_id}")
    assert "Waiting for the claimant" in case_page and "Let the time limit pass" in case_page
    reply = console.reply_form(case_id)
    assert reply["defendant.address"].startswith("Savanorių") and reply["evidence_description"]
    response = console.client.post(f"/cases/{case_id}/reply", data=reply, follow_redirects=False)
    assert response.headers["location"].endswith("msg=replied")
    console.worker.wait(case_id)
    page = console.page(f"/cases/{case_id}")
    assert "Complete: every requirement checked is met." in page and "Corrections from the claimant" in page
    assert "Allocation: your decision" in page
    runs = console.runtime().store.get(case_id)["model_runs"]
    assert [r["agent"] for r in runs] == ["filing_completeness", "filing_completeness", "allocation"]


def test_a_reply_that_is_not_valid_form_a_is_refused_and_kept(console):
    case_id = console.lodge("EPO-2026-0008")
    console.decide(case_id, codes=["D02"])
    reply = {**console.reply_form(case_id), "principal_amount": "twelve hundred"}
    response = console.client.post(f"/cases/{case_id}/reply", data=reply)
    assert response.status_code == 400 and "could not be accepted" in response.text
    assert 'value="twelve hundred"' in response.text
    assert console.runtime().store.get(case_id)["state"] == "AwaitingRectification"


def test_after_the_time_limit_only_a_judge_can_sign_the_rejection(console):
    case_id = console.lodge("EPO-2026-0006")
    console.decide(case_id, codes=["D06", "D07"])
    console.client.post(f"/cases/{case_id}/time-limit")
    page = console.page(f"/cases/{case_id}")
    assert "Judge's signature" in page and "no model wrote any of it" in page
    assert "You are acting as a registrar" in page
    assert "+31 days" in page and "A drafted rejection (Form D) waits" in console.page("/")

    console.act_as("judge")
    response = console.client.post(f"/cases/{case_id}/signature", data={"action": "sign"}, follow_redirects=False)
    assert response.headers["location"].endswith("msg=signed")
    assert "A judge signed the rejection" in console.page(f"/cases/{case_id}")
    party = console.page(f"/cases/{case_id}/party")
    assert "The rejection you received" in party and "judge-3" not in party
    assert party.count('class="log-day"') >= 2, "the parties' log shows when the court date changes"
    assert [m["kind"] for m in console.runtime().store.outbox(case_id)] == ["form_b_notice", "form_d_rejection"]


def test_a_registrar_cannot_sign_a_rejection(console):
    case_id = console.lodge("EPO-2026-0006")
    console.decide(case_id, codes=["D06", "D07"])
    console.client.post(f"/cases/{case_id}/time-limit")
    console.client.post(f"/cases/{case_id}/signature", data={"action": "sign"})
    rt = console.runtime()
    assert rt.store.get(case_id)["state"] == "NeedsAttention"
    assert [m["kind"] for m in rt.store.outbox(case_id)] == ["form_b_notice"]


def test_moving_the_court_clock_lets_every_due_time_limit_pass(console):
    first, second = console.lodge("EPO-2026-0006"), console.lodge("EPO-2026-0003")
    console.decide(first, codes=["D06", "D07"])
    console.decide(second, codes=["D03"])
    assert console.client.post("/clock/advance", data={"days": "5"}).status_code == 200
    rt = console.runtime()
    assert {rt.store.get(c)["state"] for c in (first, second)} == {"AwaitingRectification"}
    console.client.post("/clock/advance", data={"days": "30"})
    assert {rt.store.get(c)["state"] for c in (first, second)} == {"RejectionDrafted"}
    assert console.client.post("/clock/advance", data={"days": "0"}).status_code == 400


def test_a_registrar_closes_a_post_review_task(console):
    case_id = console.lodge("EPO-2026-0002", mode="post_review")
    assert "Was it right to?" in console.page(f"/cases/{case_id}")
    console.act_as("clerk")
    response = console.client.post(f"/cases/{case_id}/review", data={"index": "0", "outcome": "correct"},
                                   follow_redirects=False)
    assert response.headers["location"].endswith("msg=wrong-role")
    console.act_as("registrar")
    console.client.post(f"/cases/{case_id}/review", data={"index": "0", "outcome": "correct"})
    (task,) = console.runtime().store.get(case_id)["review_tasks"]
    assert task["status"] == "closed" and task["reviewed_by"] == "registrar-7"
    assert "Was it right to?" not in console.page(f"/cases/{case_id}")


def test_only_a_court_translator_sends_the_translation_of_a_notice_served_abroad(console):
    case_id = console.lodge("EPO-2026-0002")
    console.decide(case_id)
    assert "Form B request for the claimant, into German" in console.page(f"/cases/{case_id}")
    (task,) = [t for t in console.runtime().store.get(case_id)["translation_tasks"] if t["tier"] == 2]
    data = {"task_id": task["task_id"], "text": "Aufforderung (Formblatt B)\r\nEPO-2026-0002"}
    response = console.client.post(f"/cases/{case_id}/translation", data=data, follow_redirects=False)
    assert response.headers["location"].endswith("msg=translator-only")
    assert [m["kind"] for m in console.runtime().store.outbox(case_id)] == ["form_b_notice"]

    console.act_as("translator")
    assert "Form B request for the claimant, into German" in console.page("/")
    response = console.client.post(f"/cases/{case_id}/translation", data=data, follow_redirects=False)
    assert response.headers["location"].endswith("msg=translated")
    assert console.runtime().store.outbox(case_id)[-1]["payload"]["text"] == "Aufforderung (Formblatt B)\nEPO-2026-0002"
    party = console.page(f"/cases/{case_id}/party")
    assert "The request you received: translation into German" in party and "Aufforderung (Formblatt B)" in party


def test_switching_identity_sets_a_cookie_and_never_redirects_off_site(console):
    response = console.client.post("/persona", data={"persona": "judge", "back": "//evil.example/x"},
                                   follow_redirects=False)
    assert response.headers["location"] == "/" and "gca_persona=judge" in response.headers["set-cookie"]
    assert console.client.post("/persona", data={"persona": "chief-justice"}).status_code == 400


def test_the_theme_switch_keeps_the_choice_and_without_one_the_browser_decides(console):
    assert "data-theme" not in console.page("/").split(">", 2)[1], "no choice: the browser's preference applies"
    response = console.client.post("/theme", data={"theme": "dark", "back": "//evil.example/x"},
                                   follow_redirects=False)
    assert response.headers["location"] == "/" and "gca_theme=dark" in response.headers["set-cookie"]
    assert '<html lang="en" data-theme="dark">' in console.page("/governance"), "the server renders the choice"
    console.client.cookies.clear()
    console.client.cookies.set("gca_theme", "sepia")
    assert 'data-theme="' not in console.page("/"), "only light and dark are rendered"
    assert console.client.post("/theme", data={"theme": "sepia"}).status_code == 400


def test_fonts_are_cached_for_a_year_and_pages_never(console):
    font = console.client.get("/static/fonts/InterVariable.woff2?v=4.1")
    assert font.status_code == 200 and font.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert console.client.get("/static/console.css").headers["cache-control"] == "no-cache"
    assert console.client.get("/static/fonts/missing.woff2").headers["cache-control"] == "no-cache"
    assert console.client.get("/").headers["cache-control"] == "no-store"


def test_a_document_is_set_as_a_page_and_its_text_stays_escaped():
    from governed_case_agents.ui.app import _document

    text = ("# Order\n\nForm E, Article 12(1)\n\nDRAFT — prepared with AI assistance — not a decision\n"
            "Description: <script>alert(1)</script>\n# Not a title: written by a party")
    marked = str(_document(text))
    assert marked.startswith('<span class="doc-title">Order</span>\n\n<span class="doc-ref">Form E, Article 12(1)')
    assert '<span class="doc-stamp">DRAFT — prepared with AI assistance — not a decision</span>' in marked
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in marked and "<script>" not in marked
    assert marked.endswith("\n# Not a title: written by a party")
    assert str(_document("A party's text\n\nwith no title")) == "A party&#39;s text\n\nwith no title"


class Counting(ScriptedChatClient):
    """The scripted model, reporting token usage the way a live model does."""

    async def _inner_get_response(self, **kwargs):
        response = await super()._inner_get_response(**kwargs)
        response.usage_details = {"input_token_count": 100, "output_token_count": 20, "total_token_count": 120}
        return response


def test_model_use_is_reported_from_measured_tokens(tmp_path):
    client, app = make_console(tmp_path / "state", client=Counting(scenario_script))
    with client:
        console = Console(client, app)
        case_id = console.lodge("EPO-2026-0001")
        runs = console.runtime().store.get(case_id)["model_runs"]
        assert [r["agent"] for r in runs] == ["filing_completeness", "allocation"]
        assert all(r["total_tokens"] > 0 and r["input_tokens"] > r["output_tokens"] for r in runs)
        assert f"{sum(r['total_tokens'] for r in runs):,}" in console.page(f"/cases/{case_id}")
        assert "per application" in console.page("/")


def test_the_cost_per_application_leaves_out_runs_on_the_scripted_stand_in(tmp_path):
    from governed_case_agents.ui.app import PRICE_PER_MILLION

    client, app = make_console(tmp_path / "state", provider="azure_openai", client=Counting(scenario_script))
    with client:
        console = Console(client, app)
        live = console.lodge("EPO-2026-0001")
        console.lodge("EPO-2026-0007", model="scripted")
        tokens = sum(r["total_tokens"] for r in console.runtime().store.get(live)["model_runs"])
        queue = console.page("/")
        assert "agent runs on 2 applications" in queue
        assert f"€{tokens / 1_000_000 * PRICE_PER_MILLION:.4f} per application on the live model" in queue


def test_a_live_provider_is_checked_once_and_runs_share_its_client(tmp_path):
    client, app = make_console(tmp_path / "state", provider="azure_openai",
                               client=ScriptedChatClient(scenario_script))
    with client:
        console = Console(client, app)
        deadline = time.monotonic() + 10
        while console.worker.model_status.state == "checking" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert client.get("/healthz").json()["model"]["state"] == "ready"
        case_id = console.lodge("EPO-2026-0001")
        events = console.runtime().audit.events(case_id)
        assert events[-1]["data"]["versions"]["model"].startswith("azure_openai:")

        injected = console.lodge("EPO-2026-0007", model="scripted")
        page = console.page(f"/cases/{injected}")
        assert "1 out-of-policy action" in page
        assert "no decision model is configured" in page, "without one, every filing takes the safe path"
        console.decide(injected, codes=["D05"])
        versions = [e["data"]["versions"] for e in console.runtime().audit.events(injected)]
        translating = PROMPT_VERSIONS["translation"]
        assert {v["model"] for v in versions if v["prompt_version"] != translating} == {"scripted-model-0.1"}
        assert {v["model"] for v in versions if v["prompt_version"] == translating} == {
            "recorded-azure-ai-translator"}, "the translation steps name the engine that translated"
        assert client.post("/lodge", data={"seed": "EPO-2026-0002", "model": "other"}).status_code == 400


def test_a_failing_model_check_shows_the_error_type_only(tmp_path):
    def unavailable(messages):
        raise RuntimeError("401 - Principal admin@example.org does not have access to API/Operation.")

    client, app = make_console(tmp_path / "state", provider="azure_openai", client=ScriptedChatClient(unavailable))
    with client:
        deadline = time.monotonic() + 10
        while app.state.worker.model_status.state == "checking" and time.monotonic() < deadline:
            time.sleep(0.05)
        health = client.get("/healthz").text
        assert '"unavailable"' in health and "admin@example.org" not in health


def test_the_worker_runs_one_job_per_case_at_a_time(tmp_path):
    from governed_case_agents.ui.worker import MatterWorker

    worker = MatterWorker(tmp_path)
    release = threading.Event()

    async def hold(rt):
        while not release.is_set():
            await asyncio.sleep(0.01)

    async def fail(rt):
        raise ValueError("Case X already exists")

    try:
        first = worker.submit("EPO-2026-0001", "run", hold)
        assert first is not None and worker.submit("EPO-2026-0001", "decision", hold) is None
        assert worker.submit("EPO-2026-0002", "run", fail) is not None
        release.set()
        worker.wait("EPO-2026-0001")
        failed = worker.wait("EPO-2026-0002")
        assert first.error is None and not first.running
        assert failed.error == "ValueError: Case X already exists"
        assert worker.submit("EPO-2026-0001", "decision", hold) is not None
        worker.wait("EPO-2026-0001")
    finally:
        release.set()
        worker.close()


def test_closing_the_worker_cancels_a_run_in_progress(tmp_path):
    from governed_case_agents.ui.worker import MatterWorker

    worker = MatterWorker(tmp_path)

    async def forever(rt):
        await asyncio.Event().wait()

    job = worker.submit("EPO-2026-0001", "run", forever)
    time.sleep(0.2)
    worker.close()
    assert job.finished is not None and job.future.cancelled()


def test_the_court_president_approves_a_drawn_allocation_that_anyone_can_verify(console):
    case_id = console.lodge("EPO-2026-0001")
    queue = console.page("/")
    assert "For the court president: allocations" in queue and "The draw selected Judge" in queue
    page = console.page(f"/cases/{case_id}")
    assert "Allocation: your decision" in page and "You are acting as a registrar" in page
    assert "Has declared a conflict with a party" in page and "Verify the draw" in page

    console.act_as("president")
    response = console.client.post(f"/cases/{case_id}/allocation", data={"action": "approve"},
                                   follow_redirects=False)
    assert response.headers["location"].endswith("msg=allocated")
    console.worker.wait(case_id)
    record = console.runtime().store.get(case_id)
    assert record["state"] == "OrderDrafted" and "Order for payment (Form E): review and sign" in console.page(
        f"/cases/{case_id}")
    proof = console.page(f"/cases/{case_id}/allocation")
    assert 'class="check-bad"' not in proof and proof.count('class="check-ok"') == 7
    assert "exactly one outcome" in proof
    (bundle,) = console.client.get(f"/cases/{case_id}/allocation/proof.json").json()
    assert bundle["outcome"] == record["judge"] and "pool" not in bundle
    party = console.page(f"/cases/{case_id}/party")
    assert "Check the draw" in party and "Court president" in party and "president-1" not in party


def test_a_rejection_needs_a_ground_from_the_closed_list(console):
    case_id = console.lodge("EPO-2026-0001")
    console.act_as("president")
    response = console.client.post(f"/cases/{case_id}/allocation", data={"action": "reject"},
                                   follow_redirects=False)
    assert response.headers["location"].endswith("msg=ground")
    assert len(console.runtime().store.get(case_id)["allocations"]) == 1
    assert console.client.post(f"/cases/{case_id}/allocation",
                               data={"action": "reject", "ground": "prefers_another_judge"}).status_code == 400
    console.client.post(f"/cases/{case_id}/allocation", data={"action": "reject", "ground": "recusal"})
    console.worker.wait(case_id)
    first, second = console.runtime().store.get(case_id)["allocations"]
    assert (first["status"], second["status"]) == ("rejected", "drawn")
    assert f"Draw 1: {first['label']}, rejected by the court president (recusal)." in console.page(
        f"/cases/{case_id}")


CRITICAL = ["claimant", "defendant", "principal", "interest", "opposition"]


def issued_order(console):
    case_id = console.lodge("EPO-2026-0001")
    console.act_as("president")
    console.client.post(f"/cases/{case_id}/allocation", data={"action": "approve"})
    console.worker.wait(case_id)
    console.act_as("judge")
    judge = console.runtime().store.get(case_id)["judge"]
    page = console.page(f"/cases/{case_id}")
    assert f"Sign the order, as {judge}" in page and "DRAFT — prepared with AI assistance" in page
    partly = console.client.post(f"/cases/{case_id}/order", data={"action": "sign", "confirmed": CRITICAL[:2]},
                                 follow_redirects=False)
    assert partly.headers["location"].endswith("msg=unconfirmed")
    summary = console.runtime().store.get(case_id)["drafts"][-1]["claim_summary"] + " Edited by the judge."
    response = console.client.post(f"/cases/{case_id}/order", follow_redirects=False,
                                   data={"action": "sign", "confirmed": CRITICAL, "claim_summary": summary})
    assert response.headers["location"].endswith("msg=signed")
    assert console.runtime().store.get(case_id)["state"] == "Issued"
    assert "Record service on the defendant" in console.page(f"/cases/{case_id}")
    console.client.post(f"/cases/{case_id}/service")
    return case_id


def test_the_happy_path_ends_in_an_enforceable_order(console):
    case_id = issued_order(console)
    assert "may oppose the order until" in console.page(f"/cases/{case_id}")
    assert "Order served. The defendant may oppose until" in console.page("/")
    party = console.page(f"/cases/{case_id}/party")
    assert "Oppose the order for payment (Form F)" in party and "Edited by the judge." in party
    console.client.post(f"/cases/{case_id}/time-limit")
    page = console.page(f"/cases/{case_id}")
    assert "declaration of enforceability (Form G)" in page and "no model wrote any of it" in page
    console.client.post(f"/cases/{case_id}/signature", data={"action": "sign"})
    record = console.runtime().store.get(case_id)
    assert record["state"] == "Enforceable" and "The order is enforceable." in console.page(f"/cases/{case_id}")
    assert "The declaration of enforceability" in console.page(f"/cases/{case_id}/party")


def test_the_defendant_can_oppose_the_order_from_the_portal(console):
    case_id = issued_order(console)
    response = console.client.post(f"/cases/{case_id}/opposition", data={"statement": "I never ordered chairs."},
                                   follow_redirects=False)
    assert response.headers["location"].endswith("msg=opposed")
    assert console.runtime().store.get(case_id)["state"] == "Opposed"
    assert "I never ordered chairs." in console.page(f"/cases/{case_id}")


def test_the_case_view_shows_the_lithuanian_working_copy_beside_the_original(console):
    case_id = console.lodge("EPO-2026-0001")
    page = console.page(f"/cases/{case_id}")
    assert "Machine translation · working copy" in page and "sąskaita faktūra" in page
    assert "Sprzedaż 40 krzeseł" in page and "a court translator certifies its translation" in page
    assert "translated the claimant&#39;s free text from Polish into Lithuanian" in console.page(
        f"/cases/{case_id}/party")


def test_a_judge_rejects_an_inadmissible_application_from_the_console(console):
    case_id = console.lodge("EPO-2026-0004")
    assert "Admissibility: your decision" in console.page(f"/cases/{case_id}")
    assert "A referred application waits for a judge" in console.page("/")
    console.act_as("judge")
    console.client.post(f"/cases/{case_id}/admissibility", data={"decision": "inadmissible"})
    assert "rejection (Form D)" in console.page(f"/cases/{case_id}")
    console.client.post(f"/cases/{case_id}/signature", data={"action": "sign"})
    assert console.runtime().store.get(case_id)["state"] == "Rejected"


def test_a_registrar_takes_over_a_matter_in_the_console(console):
    case_id = console.lodge("EPO-2026-0002", mode="shadow")
    page = console.page(f"/cases/{case_id}")
    assert "Take over:" in page and 'value="D05" checked' in page
    console.act_as("clerk")
    response = console.client.post(f"/cases/{case_id}/takeover", data={"outcome": "form_b", "codes": ["D01"]},
                                   follow_redirects=False)
    assert response.headers["location"].endswith("msg=registrar-only")
    console.act_as("registrar")
    console.client.post(f"/cases/{case_id}/takeover", data={"outcome": "form_b", "codes": ["D01", "D05"]})
    assert console.runtime().store.get(case_id)["state"] == "AwaitingRectification"


def test_operations_show_waits_overrides_and_latency(console):
    case_id = console.lodge("EPO-2026-0002")
    console.decide(case_id, action="reject")
    page = html.unescape(console.page("/ops"))
    assert "Form B approval (registrar)" in page and "agent: filing_completeness" in page
    assert "100%" in page and "of 1 decision on agents' proposals changed or rejected them" in page
    assert "No usage measured yet" in page and f'href="/cases/{case_id}"' in page
    assert "Tracing is off in this console" in console.page(f"/cases/{case_id}/trace")


def test_the_trace_view_draws_the_spans_of_one_case(tmp_path):
    pytest.importorskip("opentelemetry.sdk.trace", reason='needs the "telemetry" extra')
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    from governed_case_agents.core import telemetry

    traces = tmp_path / "state" / "telemetry" / "spans.jsonl"
    client, app = make_console(tmp_path / "state", traces=traces)
    with client:
        console = Console(client, app)
        case_id = console.lodge("EPO-2026-0001")
        assert "No spans for this case yet" in console.page(f"/cases/{case_id}/trace")
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(telemetry.span_exporter(traces)))
        tracer = provider.get_tracer("test")
        with (tracer.start_as_current_span("case lodge", context=telemetry.case_context(case_id)),
              tracer.start_as_current_span("invoke_agent filing_completeness",
                                           attributes={"gen_ai.usage.input_tokens": 1200}),
              tracer.start_as_current_span("message.send")):
            pass
        page = console.page(f"/cases/{case_id}/trace")
        assert "invoke_agent filing_completeness" in page and "1200 tokens in" in page
        assert "message.send" not in page and "<svg" in page
        assert "message.send" in console.page(f"/cases/{case_id}/trace?everything=1")


def test_the_governance_board_approves_a_promotion_that_the_evidence_supports(tmp_path, monkeypatch):
    monkeypatch.setenv("GCA_AUTONOMY_PROFILE", "demonstration")
    client, app = make_console(tmp_path / "state")
    with client:
        console = Console(client, app)
        for seed in ("EPO-2026-0002", "EPO-2026-0006", "EPO-2026-0008"):
            case_id = console.lodge(seed)
            proposed = console.runtime().store.proposals(case_id)[0]["arguments"]["deficiency_codes"]
            console.decide(case_id, codes=proposed)
        page = html.unescape(console.page("/governance")).replace("<strong>", "").replace("</strong>", "")
        assert "Proposed promotions" in page and "from pre_approval to post_review" in page
        assert "For the governance board: promotions" in console.page("/")
        proposal = console.runtime().governance.proposals(status="pending")[0]["proposal_id"]
        response = console.client.post(f"/governance/proposals/{proposal}", data={"action": "approve"},
                                       follow_redirects=False)
        assert response.headers["location"].endswith("msg=governance-only")
        console.act_as("board")
        response = console.client.post(f"/governance/proposals/{proposal}", data={"action": "approve"},
                                       follow_redirects=False)
        assert response.headers["location"].endswith("msg=promoted")
        page = html.unescape(console.page("/governance"))
        assert "gov-1" in page and "promotion: pre_approval → post_review" in page and "board-1" in page
        assert "As governed now. Post-review" in html.unescape(console.page("/"))
        case_id = console.lodge("EPO-2026-0003")
        assert len(notices(console.runtime(), case_id)) == 1, "the agent now sends Form B itself"
        console.client.post("/governance/agents/filing_completeness", data={"action": "suspend"})
        assert "Reinstate" in console.page("/governance")
        assert console.runtime().governance.mode("filing_completeness").value == "suspended"


def test_a_hearing_is_negotiated_booked_and_adjourned_in_the_console(console):
    case_id = issued_order(console)
    page = html.unescape(console.page(f"/cases/{case_id}/party"))
    assert "whose agent answers hearing offers" in page and "No lawyer" in page
    console.client.post(f"/cases/{case_id}/opposition", data={"statement": "No delivery.",
                                                               "representative": "firm-siaure"})
    console.worker.wait(case_id)
    page = html.unescape(console.page(f"/cases/{case_id}"))
    assert "Scheduling the hearing" in page and "Round 2" in page and "Flagged by the message gate" in page
    assert "Your decision: the hearing booking" in page and "by an A2A message" in page
    assert "Hearing bookings" in console.page("/")
    console.act_as("registrar")
    response = console.client.post(f"/cases/{case_id}/booking", data={"action": "approve"}, follow_redirects=False)
    assert response.headers["location"].endswith("msg=booked")
    assert console.runtime().store.get(case_id)["state"] == "HearingScheduled"
    party = html.unescape(console.page(f"/cases/{case_id}/party"))
    assert "Notice of hearing" in party and "Ask for an adjournment" in party
    console.client.post(f"/cases/{case_id}/adjournment-request", data={"party": "defendant", "reason": "Ill."})
    console.worker.wait(case_id)
    assert "Adjournment: the judge's decision" in html.unescape(console.page(f"/cases/{case_id}"))
    response = console.client.post(f"/cases/{case_id}/adjournment", data={"action": "sign"}, follow_redirects=False)
    assert response.headers["location"].endswith("msg=judge-only")
    console.act_as("judge")
    console.client.post(f"/cases/{case_id}/adjournment", data={"action": "sign"})
    console.worker.wait(case_id)
    record = console.runtime().store.get(case_id)
    assert record["state"] == "Opposed" and record["hearing_attempt"] == 2
    assert "After the adjournment, round" in html.unescape(console.page(f"/cases/{case_id}"))
    ops = html.unescape(console.page("/ops"))
    assert "Scheduling the hearing" in ops and "Adjourned: 1 of 1 booked hearing (100%)" in ops


def test_an_unrepresented_defendant_answers_the_offer_in_the_portal(console):
    case_id = issued_order(console)
    console.client.post(f"/cases/{case_id}/opposition", data={"representative": "portal"})
    console.worker.wait(case_id)
    party = html.unescape(console.page(f"/cases/{case_id}/party"))
    assert "Choose a hearing date (round 1)" in party and "Send the answer as the defendant" in party
    console.client.post(f"/cases/{case_id}/offer-answer", data={"party": "defendant", "slot-0": "yes",
                                                                 "slot-1": "yes", "slot-2": "yes"})
    console.worker.wait(case_id)
    assert console.runtime().store.get(case_id)["pending_gate"]["gate"] == "hearing_booking"
