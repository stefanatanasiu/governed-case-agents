"""Runs matters for the console on a background event loop, away from the web server's loop.

The live model clients authenticate with a synchronous Azure CLI credential, and Agent Framework calls the token
provider inside an async wrapper, so fetching a token blocks whichever event loop makes the call. The console
therefore runs every matter on one dedicated loop in its own thread, and every run shares one model client: the
token is fetched once and refreshed by the client, not fetched again for every run.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_framework import Content, Message

from ..core.decisions import DecisionUnavailable, ScriptedDecisionClient, UnavailableDecisionClient
from ..llm.factory import live_model_id, make_critic_client, make_decider, make_live_client, make_translator
from ..llm.scripted import ScriptedChatClient
from ..scenarios.eu_payment_order.runtime import Runtime
from ..scenarios.eu_payment_order.scripted_model import decision_script, scenario_script

log = logging.getLogger(__name__)

# Runs at the same time. Two keep "lodge all seed filings" within typical model rate limits.
MAX_CONCURRENT_RUNS = 2
ERROR_TEXT_LIMIT = 300

Work = Callable[[Runtime], Awaitable[Any]]


def describe_error(exc: BaseException) -> str:
    """Error type and HTTP status only, for display: model-service messages can contain identities."""
    status, seen = None, exc
    while seen is not None and status is None:
        status = getattr(seen, "status_code", None)
        seen = seen.__cause__ or seen.__context__
    return type(exc).__name__ + (f" (HTTP {status})" if status else "")


@dataclass
class Job:
    case_id: str
    kind: str
    started: float = field(default_factory=time.time)
    finished: float | None = None
    error: str | None = None
    future: Future[None] | None = None

    @property
    def running(self) -> bool:
        return self.finished is None


@dataclass(frozen=True)
class ModelStatus:
    state: str  # offline, checking, ready or unavailable
    detail: str = ""


class MatterWorker:
    def __init__(self, state_dir: Path, *, provider: str = "scripted", pack_dir: Path | None = None,
                 client: Any = None, decider: Any = None) -> None:
        self.state_dir = Path(state_dir)
        self.provider = provider
        self.pack_dir = pack_dir
        # The scripted model is always available, so a run can show the controls holding against a model that
        # follows injected instructions, even when the console's model is a live one.
        self._scripted = client if client is not None and not self.live else ScriptedChatClient(scenario_script)
        self._client = client if self.live else self._scripted  # a live client is created on the worker loop
        self._critic: tuple[Any, str] | None = None
        self._translator: Any = None
        self._decider: Any = decider
        self.scripted_model_id = self._scripted.model_id
        self.model_id = live_model_id(provider) if self.live else self.scripted_model_id
        self.model_status = ModelStatus("checking") if self.live else ModelStatus("offline", "scripted model")
        self._jobs: dict[str, Job] = {}
        self._mutex = threading.Lock()
        self._slots: asyncio.Semaphore | None = None
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="gca-matters", daemon=True)
        self._thread.start()

    @property
    def live(self) -> bool:
        return self.provider != "scripted"

    def _shared_client(self) -> Any:
        if self._client is None:
            self._client = make_live_client(self.provider)
        return self._client

    def _shared_critic(self) -> tuple[Any, str]:
        """One critic client for every run, like the main client: GCA_CRITIC_MODEL, or else the main model."""
        if self._critic is None:
            self._critic = make_critic_client(self.provider) or (self._shared_client(), self.model_id)
        return self._critic

    def _shared_translator(self) -> Any:
        """One Azure AI Translator client, so its token is fetched once; None means the recorded translations."""
        if self._translator is None:
            self._translator = make_translator(self.provider) or False
        return self._translator or None

    def shared_decider(self) -> Any:
        """The injection gate's decision model for every run, including runs on the scripted stand-in."""
        if self._decider is None:
            if self.live:
                self._decider = make_decider(self.provider) or UnavailableDecisionClient(
                    "no decision model is configured (GCA_DECISION_MODEL)")
            else:
                self._decider = ScriptedDecisionClient(decision_script)
        return self._decider

    @property
    def critic_model_id(self) -> str:
        if not self.live:
            return self.scripted_model_id
        model = os.environ.get("GCA_CRITIC_MODEL")
        return f"{self.provider}:{model}" if model and self.provider == "azure_openai" else self.model_id

    def runtime(self, mode: str | None = None, *, scripted: bool = False) -> Runtime:
        """A runtime for one operation. Call it on the worker loop, which owns the shared clients.

        A run on the scripted stand-in still uses the console's decision model: the stand-in replaces the agents'
        model, to show the controls holding against a manipulated one, not the gate in front of it.
        """
        if scripted or not self.live:
            return Runtime.create(self.state_dir, pack_dir=self.pack_dir, mode=mode, client=self._scripted,
                                  decider=self.shared_decider())
        return Runtime.create(self.state_dir, pack_dir=self.pack_dir, provider=self.provider, mode=mode,
                              client=self._shared_client(), critic=self._shared_critic(),
                              translator=self._shared_translator(), decider=self.shared_decider())

    def job(self, case_id: str) -> Job | None:
        with self._mutex:
            return self._jobs.get(case_id)

    def running(self) -> list[Job]:
        with self._mutex:
            return [job for job in self._jobs.values() if job.running]

    def submit(self, case_id: str, kind: str, work: Work, *, mode: str | None = None,
               scripted: bool = False) -> Job | None:
        """Start `work` on the worker loop. Returns None, and starts nothing, while the case has a job running."""
        with self._mutex:
            current = self._jobs.get(case_id)
            if current is not None and current.running:
                return None
            job = self._jobs[case_id] = Job(case_id, kind)
        job.future = asyncio.run_coroutine_threadsafe(self._execute(job, work, mode, scripted), self._loop)
        return job

    async def _execute(self, job: Job, work: Work, mode: str | None, scripted: bool) -> None:
        try:
            if job.kind in ("run", "drafting"):
                if self._slots is None:
                    self._slots = asyncio.Semaphore(MAX_CONCURRENT_RUNS)
                async with self._slots:
                    await work(self.runtime(mode, scripted=scripted))
            else:
                await work(self.runtime(mode, scripted=scripted))
        except Exception as exc:
            # Shown on the case page. The matter stays wherever the workflow left it.
            log.exception("The %s for %s failed", job.kind, job.case_id)
            job.error = f"{type(exc).__name__}: {exc}"[:ERROR_TEXT_LIMIT]
        finally:
            job.finished = time.time()

    def wait(self, case_id: str, timeout: float = 60.0) -> Job | None:
        job = self.job(case_id)
        if job is not None and job.future is not None:
            job.future.result(timeout=timeout)
        return job

    def warm_up(self) -> None:
        """Check once that the live model answers. This also fetches the token that later runs reuse."""
        if not self.live:
            return

        async def ping() -> None:
            started = time.perf_counter()
            try:
                await self._shared_client().get_response(
                    [Message("user", [Content.from_text("Reply with the single word OK.")])])
            except Exception as exc:
                log.warning("The model check failed: %s", exc)
                self.model_status = ModelStatus("unavailable", describe_error(exc))
            else:
                detail = f"answered in {time.perf_counter() - started:.1f} s"
                log.info("Model %s is ready: %s", self.model_id, detail)
                self.model_status = ModelStatus("ready", detail)
            critic, critic_id = self._shared_critic()
            if critic is not self._shared_client():
                try:
                    await critic.get_response([Message("user", [Content.from_text("Reply with the single word OK.")])])
                    log.info("Critic %s is ready", critic_id)
                except Exception as exc:
                    log.warning("The critic %s did not answer: %s", critic_id, describe_error(exc))
            decider = self.shared_decider()
            try:
                await decider.decide({"text": "A test of the decision service."},
                                     {"ping": {"type": "noul", "instructions": "Is this a test message?"}})
                log.info("Decision model %s is ready", decider.name)
            except DecisionUnavailable as exc:
                log.warning("The injection gate will take the safe path for every filing: %s", exc)

        asyncio.run_coroutine_threadsafe(ping(), self._loop)

    def close(self, timeout: float = 10.0) -> None:
        """Stop the worker loop. A run still in progress is cancelled, and its matter stays where it stopped."""

        async def cancel_all() -> None:
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.get_running_loop().shutdown_asyncgens()

        try:
            asyncio.run_coroutine_threadsafe(cancel_all(), self._loop).result(timeout=timeout)
        except Exception:
            log.warning("Some runs did not stop cleanly")
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=timeout)
            if not self._thread.is_alive():
                self._loop.close()
