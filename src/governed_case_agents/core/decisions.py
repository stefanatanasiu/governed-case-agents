"""Calibrated decisions (ADR-013): typed questions about a state, answered with probabilities and no prose.

`FoundryDecisionClient` calls the decision API of Microsoft-Decision-1 in Microsoft Foundry, signed in with Microsoft
Entra ID. `ScriptedDecisionClient` stands in offline. A decision only ever withholds autonomy or sends work to a
person: callers set the thresholds, record every decision, and take the safe path when `DecisionUnavailable` is
raised, whatever its cause.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from . import resilience
from .entra import BearerToken

Questions = Mapping[str, Mapping[str, Any]]


class DecisionUnavailable(RuntimeError):
    """No usable decision: the service failed, timed out, or answered in a shape the caller can't use."""


@dataclass(frozen=True)
class Decisions:
    answers: dict[str, dict[str, Any]]
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    seconds: float = 0.0

    def noul(self, name: str) -> float:
        """The probability that a yes-or-no (`noul`) question is true."""
        answer = self.answers.get(name) or {}
        value = answer.get("noul")
        if answer.get("type") != "noul" or isinstance(value, bool) or not isinstance(value, int | float):
            raise DecisionUnavailable(f"no usable answer to '{name}'")
        if not 0 <= value <= 1:
            raise DecisionUnavailable(f"the answer to '{name}' is not a probability")
        return float(value)


class DecisionClient(Protocol):
    name: str

    async def decide(self, state: Any, questions: Questions) -> Decisions: ...


class FoundryDecisionClient:
    """The decision API: POST <resource>/providers/microsoft/v1/systemone, with the deployment as the model.
    Failures that may pass are retried, and a service that keeps failing is left alone a while (core/resilience.py)."""

    def __init__(self, url: str, deployment: str, credential: Any, *, timeout: float = 20.0) -> None:
        self.url = url
        self.deployment = deployment
        self.name = f"decision:{deployment}"
        self.token = BearerToken(credential)
        self.timeout = timeout

    def _post(self, body: bytes) -> dict[str, Any]:
        request = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Authorization": self.token.header(), "Content-Type": "application/json", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.load(response)

    async def decide(self, state: Any, questions: Questions) -> Decisions:
        body = json.dumps({"model": self.deployment, "state": state, "questions": questions},
                          ensure_ascii=False, default=str).encode("utf-8")
        started = time.perf_counter()
        try:
            payload = await resilience.call(self.name, lambda: asyncio.to_thread(self._post, body))
        except Exception as exc:
            raise DecisionUnavailable(f"the decision service failed ({resilience.cause(exc)})") from exc
        return read_decisions(payload, questions, time.perf_counter() - started)


def read_decisions(payload: Any, questions: Questions, seconds: float = 0.0) -> Decisions:
    if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
        raise DecisionUnavailable("the decision service returned no answers")
    missing = sorted(set(questions) - set(payload["answers"]))
    if missing:
        raise DecisionUnavailable(f"the decision service did not answer {', '.join(missing)}")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return Decisions({name: dict(answer) for name, answer in payload["answers"].items()},
                     str(payload.get("model") or "unknown"), usage.get("input_tokens"), usage.get("output_tokens"),
                     round(seconds, 3))


class ScriptedDecisionClient:
    """A deterministic stand-in: a script returns the raw answers, in the decision API's shape."""

    def __init__(self, script: Callable[[Any, Questions], dict[str, dict[str, Any]]], *,
                 model_id: str = "scripted-decision-0.1") -> None:
        self.script = script
        self.name = model_id

    async def decide(self, state: Any, questions: Questions) -> Decisions:
        try:
            answers = self.script(state, questions)
        except Exception as exc:
            raise DecisionUnavailable(f"the decision service failed ({type(exc).__name__})") from exc
        return read_decisions({"answers": answers, "model": self.name}, questions)


class UnavailableDecisionClient:
    """Used when no decision model is configured: every decision takes the safe path, and says why."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.name = "decision:none"

    async def decide(self, state: Any, questions: Questions) -> Decisions:
        raise DecisionUnavailable(self.reason)
