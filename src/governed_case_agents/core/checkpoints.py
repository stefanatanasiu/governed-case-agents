"""Workflow checkpoints in the state directory, wherever it lives (core/statefs.py; ADR-001, WP-10).

Checkpoints are plain JSON, written without pickle (threat T-05, gap G-19). Agent Framework's own encoding pickles
every value that is not JSON, so whoever can write the checkpoint storage could make the loader build objects; its
restricted unpickler narrows that, but the stored data is still pickle. Here every value is JSON, a registered pydantic
model or enum (`register`), one of a few standard types, or one of the two framework objects a checkpoint holds (a
message between executors and a pending request), each tagged with its type. Loading builds only registered types,
and a value with no registered encoding is refused at save, so what is saved can always be loaded.

Checkpoints in Agent Framework's encoding, from sessions written before this format, still load through its
restricted unpickler with the same registered types. GCA_CHECKPOINT_PICKLE=refuse turns that off, as in Azure, whose
storage has only ever held this format.

Each save also adds the checkpoint's ID to an index per workflow, so listing one matter's checkpoints reads only that
matter's, which matters once the directory is in Blob Storage or Cosmos DB. A workflow saved before the index existed
is found by reading every checkpoint, as before.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

from agent_framework import WorkflowCheckpoint, WorkflowCheckpointException
from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value
from agent_framework._workflows._events import WorkflowEvent
from agent_framework._workflows._runner_context import WorkflowMessage
from pydantic import BaseModel

from . import statefs

FORMAT = "gca-checkpoint/1"
TAG = "__gca__"
_RESERVED = {TAG, "__pickled__", "__type__"}  # keys a plain dict may not use: this format's and Agent Framework's
_PLAIN = (str, int, float, bool)  # exact types only: a str-valued enum is an enum first
_TYPES: dict[str, type] = {}


class CheckpointEncodingError(WorkflowCheckpointException):
    """A value has no registered encoding, or a stored checkpoint names a type that is not registered."""


def type_key(cls: type) -> str:
    """A type's name in a checkpoint, as Agent Framework writes request and response types."""
    return f"{cls.__module__}.{cls.__qualname__}"


def register(*types: type) -> None:
    """Allow these pydantic models and enums in checkpoints. Nothing else is ever built from stored data."""
    for cls in types:
        if not (isinstance(cls, type) and issubclass(cls, BaseModel | Enum)):
            raise TypeError(f"Only pydantic models and enums are registered for checkpoints, not {cls!r}")
        _TYPES[type_key(cls)] = cls


def _registered_key(value: Any) -> str:
    key = type_key(type(value))
    if key not in _TYPES:
        raise CheckpointEncodingError(f"{key} is not registered for checkpoints (core/checkpoints.register)")
    return key


def _registered(key: str, base: type) -> Any:
    cls = _TYPES.get(key)
    if cls is None or not issubclass(cls, base):
        raise CheckpointEncodingError(f"The checkpoint names {key}, which is not registered; refusing to load it")
    return cls


def encode(value: Any) -> Any:
    """A JSON value that `decode` turns back into `value`. Refuses any type it cannot rebuild safely."""
    if isinstance(value, Enum):
        return {TAG: "enum", "type": _registered_key(value), "value": value.value}
    if value is None or type(value) in _PLAIN:
        return value
    if isinstance(value, list):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        if all(type(key) is str for key in value) and not _RESERVED & value.keys():
            return {key: encode(item) for key, item in value.items()}
        return {TAG: "dict", "items": [[encode(key), encode(item)] for key, item in value.items()]}
    if isinstance(value, tuple | set | frozenset):
        return {TAG: type(value).__name__, "items": [encode(item) for item in value]}
    if isinstance(value, Decimal):
        return {TAG: "decimal", "value": str(value)}
    if isinstance(value, datetime):  # before date: a datetime is a date
        return {TAG: "datetime", "value": value.isoformat()}
    if isinstance(value, date):
        return {TAG: "date", "value": value.isoformat()}
    if isinstance(value, WorkflowMessage):
        return {TAG: "message", "value": encode(value.to_dict())}
    if isinstance(value, WorkflowEvent):
        try:
            fields = value.to_dict()  # only a pending request has a stored form
        except ValueError as exc:
            raise CheckpointEncodingError(str(exc)) from exc
        return {TAG: "request", "value": encode(fields)}
    if isinstance(value, BaseModel):
        return {TAG: "model", "type": _registered_key(value), "value": value.model_dump(mode="json")}
    raise CheckpointEncodingError(f"A checkpoint cannot hold a {type_key(type(value))}: it has no safe encoding")


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    tag = value.get(TAG)
    if tag is None:
        return {key: decode(item) for key, item in value.items()}
    if tag == "dict":
        return {decode(key): decode(item) for key, item in value["items"]}
    builders: dict[str, Any] = {"tuple": tuple, "set": set, "frozenset": frozenset}
    if tag in builders:
        return builders[tag](decode(item) for item in value["items"])
    if tag == "decimal":
        return Decimal(value["value"])
    if tag == "datetime":
        return datetime.fromisoformat(value["value"])
    if tag == "date":
        return date.fromisoformat(value["value"])
    if tag == "message":
        return WorkflowMessage.from_dict(decode(value["value"]))
    if tag == "request":
        return WorkflowEvent.from_dict(decode(value["value"]), allowed_types=_TYPES)
    if tag == "model":
        return _registered(value["type"], BaseModel).model_validate(value["value"])
    if tag == "enum":
        return _registered(value["type"], Enum)(value["value"])
    raise CheckpointEncodingError(f"Unknown value in a checkpoint: {tag!r}")


def _safe(value: str) -> str:
    if not value or value in (".", "..") or any(sign in value for sign in "/\\:"):
        raise WorkflowCheckpointException(f"Invalid checkpoint or workflow name: {value!r}")
    return value


class StateCheckpointStorage:
    def __init__(self, root: Path, *, allowed_checkpoint_types: list[str] | None = None) -> None:
        self.root = Path(root)
        statefs.mkdir(self.root)
        self._allowed = frozenset(allowed_checkpoint_types or [])

    def _file(self, checkpoint_id: str) -> Path:
        return self.root / f"{_safe(checkpoint_id)}.json"

    def _index(self, workflow_name: str) -> Path:
        return self.root / "index" / f"{_safe(workflow_name)}.txt"

    def _decode(self, text: str) -> WorkflowCheckpoint:
        data = json.loads(text)
        if isinstance(data, dict) and data.get("format") == FORMAT:
            return WorkflowCheckpoint.from_dict(decode(data["checkpoint"]))
        if os.environ.get("GCA_CHECKPOINT_PICKLE", "").lower() == "refuse":
            raise CheckpointEncodingError("This checkpoint is in Agent Framework's pickle-based encoding, which "
                                          "GCA_CHECKPOINT_PICKLE=refuse does not load")
        return WorkflowCheckpoint.from_dict(decode_checkpoint_value(data, allowed_types=self._allowed))

    async def save(self, checkpoint: WorkflowCheckpoint) -> str:
        try:
            text = json.dumps({"format": FORMAT, "checkpoint": encode(checkpoint.to_dict())}, indent=2,
                              ensure_ascii=False)
            self._decode(text)  # refuse at save what could not be loaded
        except WorkflowCheckpointException:
            raise
        except Exception as exc:
            raise WorkflowCheckpointException(f"Checkpoint {checkpoint.checkpoint_id} cannot be encoded or restored "
                                              "with the registered types; refusing to save.") from exc
        await asyncio.to_thread(statefs.write_text, self._file(checkpoint.checkpoint_id), text)
        await asyncio.to_thread(statefs.append_text, self._index(checkpoint.workflow_name),
                                f"{checkpoint.checkpoint_id}\n")
        return checkpoint.checkpoint_id

    async def load(self, checkpoint_id: str) -> WorkflowCheckpoint:
        try:
            text = await asyncio.to_thread(statefs.read_text, self._file(checkpoint_id))
        except FileNotFoundError:
            raise WorkflowCheckpointException(f"No checkpoint found with ID {checkpoint_id}") from None
        try:
            return self._decode(text)
        except json.JSONDecodeError as exc:
            raise WorkflowCheckpointException(f"Checkpoint {checkpoint_id} is not valid JSON") from exc

    async def list_checkpoints(self, *, workflow_name: str) -> list[WorkflowCheckpoint]:
        def listed() -> list[WorkflowCheckpoint]:
            try:
                ids = dict.fromkeys(statefs.read_text(self._index(workflow_name)).split())
                files = [self._file(checkpoint_id) for checkpoint_id in ids]
            except FileNotFoundError:
                files = statefs.glob(self.root, "*.json")  # saved before the index existed
            found = []
            for path in files:
                try:
                    checkpoint = self._decode(statefs.read_text(path))
                except FileNotFoundError:
                    continue  # deleted since it was indexed
                if checkpoint.workflow_name == workflow_name:
                    found.append(checkpoint)
            return found

        return await asyncio.to_thread(listed)

    async def list_checkpoint_ids(self, *, workflow_name: str) -> list[str]:
        return [checkpoint.checkpoint_id for checkpoint in await self.list_checkpoints(workflow_name=workflow_name)]

    async def delete(self, checkpoint_id: str) -> bool:
        path = self._file(checkpoint_id)
        if not await asyncio.to_thread(statefs.exists, path):
            return False
        await asyncio.to_thread(statefs.unlink, path)
        return True

    async def get_latest(self, *, workflow_name: str) -> WorkflowCheckpoint | None:
        checkpoints = await self.list_checkpoints(workflow_name=workflow_name)
        return max(checkpoints, key=lambda checkpoint: datetime.fromisoformat(checkpoint.timestamp), default=None)
