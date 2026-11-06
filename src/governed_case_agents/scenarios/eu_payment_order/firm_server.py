"""A law firm's agent as its own A2A server (ADR-005): `gca firm-serve` runs one, reached over HTTP like a real firm.

The firm publishes its agent card, accepts only requests carrying the court's bearer token for this firm and this
body, runs its agent on the offer, and signs its answer with its own key. It does not check its own answer: the court
validates every answer it receives, whoever sends it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ...core import a2a
from . import default_pack_dir
from .counterparties import A2A_DIR, OFFER_FIELDS, run_firm_agent
from .scheduling import Calendars


def firm_keys(state_dir: Path, firm_id: str) -> tuple[a2a.SigningKey, str]:
    """The firm's signing key and the court's public key: from the environment (a vault in Azure), or from the
    files onboarding wrote."""
    root = Path(state_dir) / A2A_DIR / "firms" / firm_id
    key, court = os.environ.get("GCA_FIRM_KEY"), os.environ.get("GCA_COURT_PUBLIC_KEY")
    firm = a2a.SigningKey.from_text(key) if key else a2a.SigningKey.load(root / "firm.key")
    return firm, (court or (root / "court.pub").read_text(encoding="utf-8")).strip()


def create_firm_app(firm_id: str, *, url: str, state_dir: Path, client: Any, pack_dir: Path | None = None) -> FastAPI:
    pack = Path(pack_dir or default_pack_dir())
    manifest = yaml.safe_load((pack / "scenario.yaml").read_text(encoding="utf-8"))
    calendars = Calendars.from_json(pack / manifest["data"]["calendars"])
    firm = calendars.firms[firm_id]
    key, court_public = firm_keys(state_dir, firm_id)
    check = a2a.TokenCheck(court_public, url)
    skills = [{**skill, "description": skill.get("description", skill["name"]), "tags": ["court", "scheduling"]}
              for skill in firm["agent_card"]["skills"]]
    card = a2a.card(name=firm["agent_card"]["name"], description=firm["agent_card"]["description"], url=url,
                    skills=skills, key=key)
    app = FastAPI(title=f"{firm['name']}: A2A agent", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get(a2a.CARD_PATH)
    def agent_card() -> dict[str, Any]:
        return card

    @app.post("/")
    async def rpc(request: Request) -> JSONResponse:
        body = await request.body()
        if len(body) > a2a.MAX_RESPONSE_BYTES:
            return JSONResponse(a2a.error_reply(None, -32600, "the request is too large"), status_code=413)
        try:
            check(request.headers.get("authorization"), body)
        except a2a.A2AError as exc:
            return JSONResponse(a2a.error_reply(None, -32001, str(exc)), status_code=401)
        try:
            call = json.loads(body)
        except json.JSONDecodeError:
            return JSONResponse(a2a.error_reply(None, -32700, "the request is not JSON"), status_code=400)
        if call.get("method") != "message/send":
            return JSONResponse(a2a.error_reply(call.get("id"), -32601, "only message/send is supported"))
        message = (call.get("params") or {}).get("message") or {}
        parts = [part for part in message.get("parts") or [] if part.get("kind") == "data"]
        if len(parts) != 1 or not isinstance(parts[0].get("data"), dict) or set(parts[0]["data"]) - set(OFFER_FIELDS):
            return JSONResponse(a2a.error_reply(call.get("id"), -32602, "expected one hearing offer"))
        try:
            answer, _ = await run_firm_agent(client, firm_id, firm, calendars, call)
        except Exception as exc:  # the court treats an error as no answer
            return JSONResponse(a2a.error_reply(call.get("id"), -32603,
                                                f"the firm's agent failed ({type(exc).__name__})"))
        return JSONResponse(a2a.signed_reply(call["id"], answer, key))

    return app
