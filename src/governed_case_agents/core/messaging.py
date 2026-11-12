"""Azure Service Bus for time limits and outgoing notices (WP-10; ADR-001).

Time limits. When a run commits and its matter waits with a deadline (the claimant's reply, an opposition, the
parties' answers to a hearing offer), a message is scheduled on the queue `time-limits` for the moment the deadline
falls. Its receiver delivers the time limit to the matter if the matter still waits for that request; otherwise the
message is spent. Nothing polls, and no process has to be running when the deadline falls: Service Bus holds the
message until then. Demonstrations still move court time forward with the court clock (`gca clock`), whose sweep
expires the matters that are due; a scheduled message falls at the deadline in real time, never earlier than that.

Notices. Every message a committed run sends to a party (Form B, an order, a hearing notice) is published to the
queue `notices`, the stand-in for e-delivery and e-CODEX, after the commit and never before it. The case's outbox
stays the record; the queue is the delivery.

The Basic tier has queues and scheduled messages but no duplicate detection, so both directions are idempotent: a
notice carries its idempotency key as its message ID, for the receiving side to drop repeats, and a time limit is
delivered only to a matter that still waits for that request. Publishing follows the commit and never blocks it: when
Service Bus cannot be reached, the message is kept in the state directory and sent later (`retry`, `gca bus retry`).

Dead letters. A message whose handling fails is delivered again; after `MAX_DELIVERIES` deliveries (the queues'
maxDeliveryCount in infra/resources.bicep) Service Bus moves it to the queue's dead-letter subqueue. Nothing acts on a
dead letter by itself: `gca bus` lists them with their reason, for a court official to look at the matter. Handing
them to *needs attention* automatically is designed, not built.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import statefs

TIME_LIMITS = "time-limits"
NOTICES = "notices"
MAX_DELIVERIES = 10  # the queues' maxDeliveryCount in infra/resources.bicep
PENDING = Path("bus") / "pending.jsonl"
log = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], Awaitable[bool]]  # True: the message is dealt with; False: try it again later


class Bus(Protocol):
    def send(self, queue: str, body: dict[str, Any], *, message_id: str, at: datetime | None = None,
             properties: dict[str, Any] | None = None) -> None:
        """Send now, or schedule for `at` (UTC, real time)."""

    async def drain(self, queue: str, handler: Handler, *, max_messages: int = 20, wait: float = 5.0) -> int:
        """Hand each message that is due to `handler`, and settle it. Returns how many were dealt with."""

    def peek(self, queue: str, *, max_messages: int = 100) -> list[dict[str, Any]]:
        """Messages waiting, scheduled ones included, without receiving them."""

    def dead_letters(self, queue: str, *, max_messages: int = 100) -> list[dict[str, Any]]:
        """Messages given up on after `MAX_DELIVERIES` deliveries, with the reason, without receiving them."""


@dataclass
class MemoryBus:
    """Service Bus in memory, for tests. A scheduled message is due once `now()` reaches its time."""

    queues: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    fail: int = 0
    dead: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def send(self, queue: str, body: dict[str, Any], *, message_id: str, at: datetime | None = None,
             properties: dict[str, Any] | None = None) -> None:
        if self.fail:
            self.fail -= 1
            raise ConnectionError("Service Bus cannot be reached")
        self.queues.setdefault(queue, []).append({"body": json.loads(json.dumps(body)), "message_id": message_id,
                                                  "at": at, "properties": dict(properties or {})})

    async def drain(self, queue: str, handler: Handler, *, max_messages: int = 20, wait: float = 5.0) -> int:
        waiting = self.queues.get(queue, [])
        due = [message for message in waiting if message["at"] is None or message["at"] <= self.now()][:max_messages]
        dealt = 0
        for message in due:
            try:
                done = await handler(message["body"])
            except Exception:
                log.exception("A message on %s could not be dealt with; it will be delivered again", queue)
                done = False
            if done:
                waiting.remove(message)
                dealt += 1
                continue
            message["deliveries"] = message.get("deliveries", 0) + 1
            if message["deliveries"] >= MAX_DELIVERIES:
                waiting.remove(message)
                self.dead.setdefault(queue, []).append({**message, "reason": "MaxDeliveryCountExceeded"})
        return dealt

    def peek(self, queue: str, *, max_messages: int = 100) -> list[dict[str, Any]]:
        return [dict(message) for message in self.queues.get(queue, [])[:max_messages]]

    def dead_letters(self, queue: str, *, max_messages: int = 100) -> list[dict[str, Any]]:
        return [dict(message) for message in self.dead.get(queue, [])[:max_messages]]


def _body(message: Any) -> dict[str, Any]:
    try:
        body = json.loads(str(message))
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {"unreadable": str(message)[:200]}


class ServiceBusBus:
    """Azure Service Bus, reached with Microsoft Entra ID: the namespace allows no keys. Needs the "azure" extra."""

    def __init__(self, namespace: str, *, credential: Any = None) -> None:
        from azure.identity import DefaultAzureCredential
        from azure.servicebus import ServiceBusClient

        self.client = ServiceBusClient(namespace, credential=credential or DefaultAzureCredential())

    def send(self, queue: str, body: dict[str, Any], *, message_id: str, at: datetime | None = None,
             properties: dict[str, Any] | None = None) -> None:
        from azure.servicebus import ServiceBusMessage

        message = ServiceBusMessage(json.dumps(body, ensure_ascii=False, default=str), message_id=message_id,
                                    content_type="application/json", application_properties=properties or None)
        with self.client.get_queue_sender(queue) as sender:
            if at is not None and at > datetime.now(UTC):
                sender.schedule_messages(message, at)
            else:
                sender.send_messages(message)

    async def drain(self, queue: str, handler: Handler, *, max_messages: int = 20, wait: float = 5.0) -> int:
        dealt = 0
        receiver = self.client.get_queue_receiver(queue)
        with receiver:
            messages = await asyncio.to_thread(receiver.receive_messages, max_message_count=max_messages,
                                               max_wait_time=wait)
            for message in messages:
                try:
                    done = await handler(json.loads(str(message)))
                except Exception:
                    log.exception("A message on %s could not be dealt with; it will be delivered again", queue)
                    done = False
                settle = receiver.complete_message if done else receiver.abandon_message
                await asyncio.to_thread(settle, message)
                dealt += int(done)
        return dealt

    def peek(self, queue: str, *, max_messages: int = 100) -> list[dict[str, Any]]:
        with self.client.get_queue_receiver(queue) as receiver:
            found = receiver.peek_messages(max_message_count=max_messages)
        return [{"body": json.loads(str(message)), "message_id": message.message_id,
                 "at": message.scheduled_enqueue_time_utc, "state": str(getattr(message, "state", "")),
                 "properties": {str(key, "utf-8") if isinstance(key, bytes) else key: value
                                for key, value in (message.application_properties or {}).items()}}
                for message in found]

    def dead_letters(self, queue: str, *, max_messages: int = 100) -> list[dict[str, Any]]:
        from azure.servicebus import ServiceBusSubQueue

        with self.client.get_queue_receiver(queue, sub_queue=ServiceBusSubQueue.DEAD_LETTER) as receiver:
            found = receiver.peek_messages(max_message_count=max_messages)
        return [{"body": _body(message), "message_id": message.message_id, "reason": message.dead_letter_reason,
                 "description": message.dead_letter_error_description, "deliveries": message.delivery_count}
                for message in found]


class Messaging:
    """What a committed run publishes, and what to do when Service Bus cannot be reached."""

    def __init__(self, state_dir: Path, bus: Bus | None) -> None:
        self.pending_path = Path(state_dir) / PENDING
        self.bus = bus
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.bus is not None

    def _send(self, queue: str, body: dict[str, Any], *, message_id: str, at: datetime | None = None,
              properties: dict[str, Any] | None = None) -> None:
        if self.bus is None:
            return
        try:
            self.bus.send(queue, body, message_id=message_id, at=at, properties=properties)
        except Exception as exc:  # the commit stands; the message is kept for later
            log.warning("Message to %s not sent (%s); kept to retry", queue, type(exc).__name__)
            item = {"queue": queue, "body": body, "message_id": message_id,
                    "at": at.isoformat() if at else None, "properties": properties}
            with self._lock:
                statefs.append_text(self.pending_path, json.dumps(item, ensure_ascii=False, default=str) + "\n")

    def notices(self, case_id: str, messages: list[dict[str, Any]]) -> None:
        """Publish a committed run's messages to the parties, each once, with its idempotency key as message ID."""
        for message in messages:
            key = message.get("idempotency_key") or f"{case_id}:{message.get('kind')}:{message.get('seq')}"
            self._send(NOTICES, {"case_id": case_id, **message}, message_id=key,
                       properties={"case_id": case_id, "kind": message.get("kind", "")})

    def time_limit(self, case_id: str, request_id: str, gate: str, deadline: datetime, at: datetime) -> None:
        """Schedule a time limit: `deadline` on the court clock, which falls at `at` in real time."""
        self._send(TIME_LIMITS, {"case_id": case_id, "request_id": request_id, "gate": gate,
                                 "deadline": deadline.isoformat()},
                   message_id=f"{case_id}:{request_id}", at=at, properties={"case_id": case_id, "gate": gate})

    def pending(self) -> list[dict[str, Any]]:
        try:
            text = statefs.read_text(self.pending_path)
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def retry(self) -> tuple[int, int]:
        """Send the messages kept while Service Bus could not be reached. Returns (sent, still kept)."""
        if self.bus is None:
            return 0, len(self.pending())
        with self._lock:
            waiting, kept = self.pending(), []
            for item in waiting:
                at = datetime.fromisoformat(item["at"]) if item.get("at") else None
                try:
                    self.bus.send(item["queue"], item["body"], message_id=item["message_id"], at=at,
                                  properties=item.get("properties"))
                except Exception:
                    kept.append(item)
            statefs.write_text(self.pending_path, "".join(json.dumps(item, ensure_ascii=False) + "\n"
                                                          for item in kept))
        return len(waiting) - len(kept), len(kept)


_CLIENTS: dict[str, ServiceBusBus] = {}


def from_environment() -> Bus | None:
    """Service Bus when GCA_SERVICE_BUS_NAMESPACE is set, as in Azure; otherwise none. One client per process."""
    namespace = os.environ.get("GCA_SERVICE_BUS_NAMESPACE")
    if not namespace:
        return None
    if namespace not in _CLIENTS:
        _CLIENTS[namespace] = ServiceBusBus(namespace)
    return _CLIENTS[namespace]
