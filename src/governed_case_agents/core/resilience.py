"""Retries and circuit breakers for the services the agents depend on (plan §9).

Retries. The model clients use the OpenAI SDK, which makes a failed call up to three times in all, with jittered
exponential backoff and the service's Retry-After. The REST calls this package makes itself, to the decision API and
to Azure AI Translator, go through `retry`: the same policy, for failures that may pass on their own (a timeout, a
dropped connection, HTTP 408, 429 and 5xx), and none for the others.

Circuit breakers. A service that fails call after call is left alone for a while rather than asked again by every
matter: after `THRESHOLD` failures in a row its breaker opens, and calls fail at once with `CircuitOpen`; after
`COOLDOWN` seconds one trial call goes through, and its outcome closes the breaker or opens it again. Every caller
already has a safe path for a failed call (the matter goes to a court official, the explanation comes from a
template, the registrar reads the original), so an open breaker only takes that path sooner. Runtimes are built per
request, so the breakers belong to the process, one per service (`breaker`).
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
import urllib.error
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

T = TypeVar("T")

THRESHOLD = 5  # failures in a row that open a breaker
COOLDOWN = 30.0  # seconds an open breaker refuses calls before it lets a trial through
ATTEMPTS = 3  # calls in all, as the OpenAI SDK makes them
BASE_DELAY = 0.5
MAX_DELAY = 8.0
# No new attempt after this many seconds, so a service that times out is not waited on three times: a decision in the
# console waits a minute at most for its run.
BUDGET = 30.0
TRANSIENT_STATUS = frozenset({408, 429})  # and every 5xx


class CircuitOpen(RuntimeError):
    """The service failed repeatedly, and calls to it are paused until its breaker lets a trial through."""

    def __init__(self, name: str, failures: int) -> None:
        super().__init__(f"calls to {name} are paused after {failures} failures in a row")
        self.name = name
        self.failures = failures


class CircuitBreaker:
    """Closed; open after `threshold` failures in a row; half-open, for one trial call, `cooldown` seconds later."""

    def __init__(self, name: str, *, threshold: int = THRESHOLD, cooldown: float = COOLDOWN,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.name = name
        self.threshold = threshold
        self.cooldown = cooldown
        self.clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._trial = False
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state()

    def _state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.cooldown else "open"

    def _admit(self) -> bool:
        """Let a call through, or refuse it. Returns whether the call is the trial of a half-open breaker."""
        with self._lock:
            state = self._state()
            if state == "closed":
                return False
            if state == "half-open" and not self._trial:
                self._trial = True
                return True
            raise CircuitOpen(self.name, self.failures)

    def _settle(self, trial: bool, ok: bool | None) -> None:
        with self._lock:
            if trial:
                self._trial = False
            if ok is None:  # cancelled: neither a success nor a failure
                return
            if ok:
                self.failures, self.opened_at = 0, None
                return
            self.failures += 1
            if trial or self.failures >= self.threshold:
                self.opened_at = self.clock()

    async def call(self, operation: Callable[[], Awaitable[T]]) -> T:
        trial = self._admit()
        try:
            result = await operation()
        except Exception:
            self._settle(trial, False)
            raise
        except BaseException:
            self._settle(trial, None)
            raise
        self._settle(trial, True)
        return result


_BREAKERS: dict[str, CircuitBreaker] = {}
_REGISTRY = threading.Lock()


def breaker(name: str, **settings: Any) -> CircuitBreaker:
    """The process's breaker for one service, made on first use with `settings`."""
    with _REGISTRY:
        if name not in _BREAKERS:
            _BREAKERS[name] = CircuitBreaker(name, **settings)
        return _BREAKERS[name]


def reset() -> None:
    """Forget every breaker, so each starts closed again."""
    with _REGISTRY:
        _BREAKERS.clear()


def transient(exc: BaseException) -> bool:
    """A failure that may pass if the call is made again."""
    if isinstance(exc, urllib.error.HTTPError):  # an HTTPError is a URLError too: its status decides
        return exc.code in TRANSIENT_STATUS or 500 <= exc.code < 600
    return isinstance(exc, urllib.error.URLError | TimeoutError | ConnectionError)


def retry_after(exc: BaseException) -> float | None:
    """The wait the service asked for, in seconds, if it said."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    for header, scale in (("retry-after-ms", 0.001), ("Retry-After", 1.0)):
        try:
            return max(0.0, float(headers.get(header)) * scale)
        except (TypeError, ValueError):
            continue
    return None


async def retry(operation: Callable[[], Awaitable[T]], *, attempts: int = ATTEMPTS, base: float = BASE_DELAY,
                cap: float = MAX_DELAY, budget: float = BUDGET,
                sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep, jitter: Callable[[], float] = random.random,
                clock: Callable[[], float] = time.monotonic) -> T:
    """Make the call, and again after a failure that may pass, up to `attempts` in all and while `budget` seconds
    have not run out. Between calls, wait what the service asked for, or else a random time up to `base`·2ⁿ seconds
    (full jitter); never longer than `cap`."""
    started, attempt = clock(), 1
    while True:
        try:
            return await operation()
        except Exception as exc:
            if attempt >= attempts or not transient(exc):
                raise
            asked = retry_after(exc)
            wait = min(cap, asked if asked is not None else jitter() * base * 2 ** (attempt - 1))
            if clock() - started + wait >= budget:
                raise
            await sleep(wait)
            attempt += 1


async def call(name: str, operation: Callable[[], Awaitable[T]], *, retries: bool = True) -> T:
    """`operation` through the named service's breaker, and with `retries`, made again after failures that may pass.
    The breaker counts the retried call as one."""
    return await breaker(name).call((lambda: retry(operation)) if retries else operation)


def cause(exc: BaseException) -> str:
    """Why a call failed, for the record: the exception's type, since its message can name the signed-in principal,
    or an open breaker in words."""
    return "paused by the circuit breaker after repeated failures" if isinstance(exc, CircuitOpen) \
        else type(exc).__name__
