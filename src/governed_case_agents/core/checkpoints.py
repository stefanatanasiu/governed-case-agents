"""Workflow checkpoints in the state directory, wherever it lives (core/statefs.py; ADR-001, WP-10).

The same files as Agent Framework's FileCheckpointStorage, with its encoding and the same allow-list of types, so a
local session written by either can be resumed by the other. Each save also adds the checkpoint's ID to an index per
workflow, so listing one matter's checkpoints reads only that matter's, which matters once the directory is Blob
Storage. A workflow saved before the index existed is found by reading every checkpoint, as before.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

from agent_framework import WorkflowCheckpoint, WorkflowCheckpointException
from agent_framework._workflows._checkpoint_encoding import decode_checkpoint_value, encode_checkpoint_value

from . import statefs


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
        return WorkflowCheckpoint.from_dict(decode_checkpoint_value(json.loads(text), allowed_types=self._allowed))

    async def save(self, checkpoint: WorkflowCheckpoint) -> str:
        try:
            encoded = encode_checkpoint_value(checkpoint.to_dict())
            decode_checkpoint_value(encoded, allowed_types=self._allowed)  # refuse at save what could not be loaded
        except WorkflowCheckpointException:
            raise
        except Exception as exc:
            raise WorkflowCheckpointException(f"Checkpoint {checkpoint.checkpoint_id} cannot be encoded or restored "
                                              "under this storage's allowed types; refusing to save.") from exc
        text = json.dumps(encoded, indent=2, ensure_ascii=False)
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
