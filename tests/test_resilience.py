"""Plan §9: retries for failures that may pass, and circuit breakers that leave a failing service alone a while. Every
caller keeps its safe path: a matter goes to a court official, a decision withholds autonomy, the original text
stands."""

import asyncio
import email.message
import urllib.error

import pytest

from governed_case_agents.core import resilience
from governed_case_agents.core.decisions import DecisionUnavailable, FoundryDecisionClient
from governed_case_agents.core.translation import AzureTranslator, TranslatorUnavailable
from governed_case_agents.llm.scripted import ScriptedChatClient
from governed_case_agents.scenarios.eu_payment_order.scripted_model import scenario_script
from governed_case_agents.scenarios.eu_payment_order.workflow import start_matter


def http_error(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://service.test", code, "error", headers, None)


async def test_a_breaker_opens_after_failures_in_a_row_and_lets_one_trial_through_after_the_cooldown():
    now = [0.0]
    breaker = resilience.CircuitBreaker("service", threshold=2, cooldown=10, clock=lambda: now[0])
    calls = []

    async def down():
        calls.append("down")
        raise ConnectionError("down")

    async def up():
        calls.append("up")
        return "ok"

    for _ in range(2):
        with pytest.raises(ConnectionError):
            await breaker.call(down)
    with pytest.raises(resilience.CircuitOpen):
        await breaker.call(up)
    assert calls == ["down", "down"] and breaker.state == "open", "an open breaker makes no call"

    now[0] = 10
    release = asyncio.Event()

    async def still_down():
        await release.wait()
        raise ConnectionError("still down")

    trial = asyncio.create_task(breaker.call(still_down))
    await asyncio.sleep(0)
    with pytest.raises(resilience.CircuitOpen):
        await breaker.call(up)  # one trial at a time
    release.set()
    with pytest.raises(ConnectionError):
        await trial
    assert breaker.state == "open", "a failed trial opens the breaker again"

    now[0] = 20
    assert await breaker.call(up) == "ok"
    assert (breaker.state, breaker.failures) == ("closed", 0)


@pytest.mark.parametrize(("errors", "calls", "waits", "outcome"), [
    ([http_error(507), urllib.error.URLError("connection reset")], 3, [0.5, 1.0], "ok"),
    ([http_error(429, retry_after="2")], 2, [2.0], "ok"),
    ([http_error(429, retry_after="60")], 2, [8.0], "ok"),
    ([TimeoutError(), TimeoutError(), TimeoutError()], 3, [0.5, 1.0], TimeoutError),
    ([http_error(400)], 1, [], urllib.error.HTTPError),
])
async def test_only_failures_that_may_pass_are_retried_with_backoff_or_the_wait_the_service_asked_for(
        errors, calls, waits, outcome):
    made, slept = [], []

    async def operation():
        made.append(1)
        if len(made) <= len(errors):
            raise errors[len(made) - 1]
        return "ok"

    async def sleep(seconds):
        slept.append(seconds)

    call = resilience.retry(operation, sleep=sleep, jitter=lambda: 1.0)
    if outcome == "ok":
        assert await call == "ok"
    else:
        with pytest.raises(outcome):
            await call
    assert (len(made), slept) == (calls, waits)


async def test_a_service_that_times_out_is_not_called_again_once_the_budget_is_spent():
    now, made = [0.0], []

    async def times_out():
        made.append(1)
        now[0] += 20
        raise TimeoutError()

    async def sleep(seconds):
        now[0] += seconds

    with pytest.raises(TimeoutError):
        await resilience.retry(times_out, sleep=sleep, jitter=lambda: 1.0, clock=lambda: now[0])
    assert len(made) == 2 and now[0] < resilience.BUDGET + 20, "a third 20-second wait would pass the budget"


@pytest.mark.parametrize("service", ["decisions", "translator"])
async def test_a_rest_service_that_keeps_failing_is_left_alone_and_its_caller_takes_the_safe_path(service,
                                                                                                 monkeypatch):
    if service == "decisions":
        client, unavailable = FoundryDecisionClient("https://decide.test", "decision-1", None), DecisionUnavailable

        def use():
            return client.decide({}, {"complete": {"type": "noul"}})
    else:
        client, unavailable = AzureTranslator("https://translate.test", None), TranslatorUnavailable

        def use():
            return client.translate(["Faktura 12"], "lt")
    posts = []

    def refused(*args):
        posts.append(1)
        raise http_error(401)

    monkeypatch.setattr(client, "_post", refused)
    for _ in range(resilience.THRESHOLD):
        with pytest.raises(unavailable, match=r"\(HTTPError\)"):
            await use()
    with pytest.raises(unavailable, match="circuit breaker"):
        await use()
    assert len(posts) == resilience.THRESHOLD, "a refusal is not retried, and an open breaker makes no call"


async def test_a_model_that_keeps_failing_is_left_alone_and_each_matter_goes_to_a_court_official(make_runtime,
                                                                                                 filing):
    now, calls = [0.0], []

    def unreachable(messages):
        calls.append(1)
        raise ConnectionError("the model service cannot be reached")

    rt = make_runtime()
    rt.client = ScriptedChatClient(unreachable)
    breaker = resilience.breaker(f"model:{rt.model_id}", clock=lambda: now[0])
    details = []
    for n in range(resilience.THRESHOLD + 1):
        run = await start_matter(rt, filing("EPO-2026-0002").model_copy(update={"filing_id": f"EPO-2026-09{n:02d}"}))
        assert run.state == "NeedsAttention" and rt.store.outbox(run.case_id) == []
        details.append(run.outcome.detail)
    assert len(calls) == resilience.THRESHOLD, "the matter after the threshold did not wait on the model"
    assert all("(ConnectionError)" in detail for detail in details[:-1])
    assert "circuit breaker" in details[-1]

    now[0] += resilience.COOLDOWN
    rt.client = ScriptedChatClient(scenario_script)
    run = await start_matter(rt, filing("EPO-2026-0002"))
    assert run.gate is not None, "the model is back: the trial call went through"
    assert breaker.state == "closed"
