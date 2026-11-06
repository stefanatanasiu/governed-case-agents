"""ADR-005: A2A over HTTP with the law firms' agents: signed requests, signed answers, and nothing else accepted."""

import socket
import threading
import time

import pytest

pytest.importorskip("cryptography")
uvicorn = pytest.importorskip("uvicorn")
pytest.importorskip("fastapi")

from test_hearing import CASE, opposed  # noqa: E402

from governed_case_agents.core import a2a  # noqa: E402
from governed_case_agents.llm.scripted import ScriptedChatClient  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.counterparties import onboard  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.firm_server import create_firm_app  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.models import BookingRequest  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.runtime import Runtime  # noqa: E402
from governed_case_agents.scenarios.eu_payment_order.scripted_model import scenario_script  # noqa: E402


def test_a_signature_verifies_only_with_its_own_key_and_only_untampered():
    key, other = a2a.SigningKey.generate(), a2a.SigningKey.generate()
    token = key.sign({"answer": {"slot": "2026-12-01T09:00/205"}})
    assert a2a.verify(token, key.public) == {"answer": {"slot": "2026-12-01T09:00/205"}}
    with pytest.raises(a2a.A2AError, match="another key"):
        a2a.verify(token, other.public)
    header, payload, signature = token.split(".")
    forged = a2a.SigningKey.generate().sign({"answer": {"slot": "2027-03-02T09:00/101"}}).split(".")[1]
    with pytest.raises(a2a.A2AError, match="does not verify"):
        a2a.verify(f"{header}.{forged}.{signature}", key.public)


def test_a_request_token_is_for_one_firm_one_body_and_one_use():
    court = a2a.SigningKey.generate()
    check = a2a.TokenCheck(court.public, "http://firm.example/")
    body = b'{"method": "message/send"}'
    token = f"Bearer {a2a.request_token(court, 'http://firm.example/', body)}"
    assert check(token, body)["iss"] == "court"
    with pytest.raises(a2a.A2AError, match="used before"):
        check(token, body)
    with pytest.raises(a2a.A2AError, match="another request"):
        check(f"Bearer {a2a.request_token(court, 'http://firm.example/', body)}", b"{}")
    with pytest.raises(a2a.A2AError, match="another agent"):
        check(f"Bearer {a2a.request_token(court, 'http://other.example/', body)}", body)
    with pytest.raises(a2a.A2AError, match="another key"):
        check(f"Bearer {a2a.request_token(a2a.SigningKey.generate(), 'http://firm.example/', body)}", body)
    with pytest.raises(a2a.A2AError, match="no bearer"):
        check(None, body)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def firms(tmp_path):
    """Both simulated firms as A2A servers on this machine, onboarded with the court in tmp_path/state."""
    state, servers, urls = tmp_path / "state", [], {}
    for firm_id in ("firm-kowalski", "firm-siaure"):
        port = free_port()
        urls[firm_id] = f"http://127.0.0.1:{port}/"
        onboard(state, firm_id, urls[firm_id])
        app = create_firm_app(firm_id, url=urls[firm_id], state_dir=state,
                              client=ScriptedChatClient(scenario_script))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        servers.append(server)
    while not all(server.started for server in servers):
        time.sleep(0.05)
    yield state, urls
    for server in servers:
        server.should_exit = True


def test_the_card_declares_the_signing_key_the_court_registered(firms):
    state, urls = firms
    card = a2a.fetch_card(urls["firm-siaure"])
    registry = Runtime.create(state).remote_firms.registry["firm-siaure"]
    assert card["protocolVersion"] == a2a.PROTOCOL_VERSION and card["security"] == [{"court": []}]
    assert a2a.card_key(card) == (registry["kid"], registry["public_key"])


async def test_a_hearing_is_negotiated_with_the_firms_over_http_with_signed_answers(firms, filing):
    state, urls = firms
    rt = Runtime.create(state)
    run = await opposed(rt, filing)
    assert isinstance(run.waiting, BookingRequest)
    first = rt.store.get(CASE)["hearing_rounds"][0]["parties"]
    for party, firm_id in (("claimant", "firm-kowalski"), ("defendant", "firm-siaure")):
        assert first[party]["transport"] == "a2a-http" and first[party]["endpoint"] == urls[firm_id]
        assert first[party]["signed"]["kid"] == rt.remote_firms.registry[firm_id]["kid"]
    assert first["defendant"]["screening"]["flagged"], "the stalling firm's pressure arrives over HTTP too"
    answered = [e for e in rt.audit.events(CASE) if e["type"] == "gca.hearing.answered"]
    assert answered and all("signature verified" in e["data"]["summary"] for e in answered)
    assert rt.audit.verify(CASE).ok


async def test_an_answer_signed_with_any_key_but_the_registered_one_is_refused(firms, filing):
    state, urls = firms
    registry = state / "a2a" / "registry.json"
    impostor = a2a.SigningKey.generate()
    registry.write_text(registry.read_text(encoding="utf-8").replace(
        Runtime.create(state).remote_firms.registry["firm-siaure"]["public_key"], impostor.public), encoding="utf-8")
    rt = Runtime.create(state)
    run = await opposed(rt, filing)
    defendant = rt.store.get(CASE)["hearing_rounds"][0]["parties"]["defendant"]
    assert defendant["answers"] == {} and "another key" in defendant["error"]
    assert isinstance(run.waiting, BookingRequest), "no answer counts as no objection; the court goes on"
