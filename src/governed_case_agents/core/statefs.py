"""Where the state directory lives: local files, Azure Blob Storage, or Cosmos DB with Blob Storage (WP-10).

Every store reads and writes its files through these functions, with ordinary paths under the state directory. A
directory mounted on a backend (`mount`) maps each path to a name there. In Azure, the append-only files (the case
audit trails, the governance trail and the ledger) are append blobs in a container with a time-based immutability
policy that allows only appends, so nothing written there can be changed or deleted. Every other file is a block blob
in a second container (`BlobBackend`), or an item in a Cosmos DB container (`CosmosBackend`, behind `SplitBackend`). A
path outside any mounted directory is a local file, as before.
"""

from __future__ import annotations

import contextlib
import fnmatch
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

_MOUNTS: dict[Path, Backend] = {}
APPEND_ONLY = ("audit/", "ledger/", "governance/audit/")  # files that only ever grow


class Backend(Protocol):
    def read(self, name: str) -> str | None: ...

    def write(self, name: str, text: str) -> None: ...

    def append(self, name: str, text: str) -> None: ...

    def delete(self, name: str) -> None: ...

    def exists(self, name: str) -> bool: ...

    def names(self, prefix: str) -> list[str]: ...


def mount(root: Path, backend: Backend) -> None:
    _MOUNTS[Path(root).resolve()] = backend


def mount_from_environment(root: Path) -> bool:
    """Mount `root` as configured, as in Azure. True if `root` is mounted.

    GCA_STATE_BLOB_URL puts the state directory in Blob Storage. GCA_STATE_COSMOS_URL as well puts every file that is
    not append-only in Cosmos DB instead (database GCA_STATE_COSMOS_DATABASE, container GCA_STATE_COSMOS_CONTAINER),
    and the append-only files stay in Blob Storage. GCA_STATE_BLOB_PREFIX keeps several deployments apart in one
    account. Mount before anything reads or writes the state directory, or what was written first lands on the local
    disk, where no other process sees it.
    """
    blob, cosmos = os.environ.get("GCA_STATE_BLOB_URL"), os.environ.get("GCA_STATE_COSMOS_URL")
    if is_mounted(root) or not (blob or cosmos):
        return is_mounted(root)
    if not blob:
        raise RuntimeError("GCA_STATE_COSMOS_URL needs GCA_STATE_BLOB_URL as well: the audit trails and the ledger "
                           "stay in append-only Blob Storage")
    prefix = os.environ.get("GCA_STATE_BLOB_PREFIX", "")
    backend: Backend = BlobBackend(blob, prefix=prefix)
    if cosmos:
        backend = SplitBackend(log=backend, state=CosmosBackend.connect(
            cosmos, database=os.environ.get("GCA_STATE_COSMOS_DATABASE", "gca"),
            container=os.environ.get("GCA_STATE_COSMOS_CONTAINER", "state"), prefix=prefix))
    mount(root, backend)
    return True


def is_mounted(root: Path) -> bool:
    return Path(root).resolve() in _MOUNTS


def session() -> str:
    """The demonstration session: the prefix on every name in the state storage (GCA_STATE_BLOB_PREFIX), without its
    slash; empty for the default session. Records kept outside the state storage that are named by case, such as a
    case's trace ID and its anchor collection, carry it too, so two sessions never share them."""
    return os.environ.get("GCA_STATE_BLOB_PREFIX", "").strip().strip("/")


def unmount(root: Path) -> None:
    _MOUNTS.pop(Path(root).resolve(), None)


def _mounted(path: Path) -> tuple[Backend, str] | None:
    if not _MOUNTS:
        return None
    resolved = Path(path).resolve()
    for root, backend in _MOUNTS.items():
        if resolved.is_relative_to(root):
            return backend, resolved.relative_to(root).as_posix()
    return None


def read_text(path: Path) -> str:
    """The file's text; FileNotFoundError if there is none, as with a local file."""
    mounted = _mounted(path)
    if mounted is None:
        return Path(path).read_text(encoding="utf-8")
    text = mounted[0].read(mounted[1])
    if text is None:
        raise FileNotFoundError(str(path))
    return text


def exists(path: Path) -> bool:
    mounted = _mounted(path)
    if mounted is None:
        return Path(path).exists()
    return mounted[0].exists(mounted[1])


def write_text(path: Path, text: str) -> None:
    """Replace the file in one step, so neither a reader nor a crash ever meets half of it."""
    mounted = _mounted(path)
    if mounted is not None:
        mounted[0].write(mounted[1], text)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(text, encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:  # Windows refuses while a reader has the file open; that lasts a moment
            if attempt == 4:
                raise
            time.sleep(0.01 * (attempt + 1))


def append_text(path: Path, text: str) -> None:
    mounted = _mounted(path)
    if mounted is not None:
        mounted[0].append(mounted[1], text)
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with Path(path).open("a", encoding="utf-8") as fh:
        fh.write(text)


def unlink(path: Path) -> None:
    mounted = _mounted(path)
    if mounted is not None:
        mounted[0].delete(mounted[1])
        return
    Path(path).unlink(missing_ok=True)


def glob(directory: Path, pattern: str) -> list[Path]:
    """The files directly in `directory` whose names match `pattern`, sorted."""
    mounted = _mounted(directory)
    if mounted is None:
        return sorted(Path(directory).glob(pattern)) if Path(directory).exists() else []
    backend, prefix = mounted
    prefix = "" if prefix == "." else f"{prefix}/"
    found = []
    for name in backend.names(prefix):
        rest = name[len(prefix):]
        if "/" not in rest and fnmatch.fnmatch(rest, pattern):
            found.append(Path(directory) / rest)
    return sorted(found)


def mkdir(path: Path) -> None:
    """Create a local directory; a mounted one needs none."""
    if _mounted(path) is None:
        Path(path).mkdir(parents=True, exist_ok=True)


class MemoryBackend:
    """A backend in memory: for tests, which can then check that nothing reached the local disk."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.appended: set[str] = set()  # names only ever appended to
        self.replaced: set[str] = set()

    def read(self, name: str) -> str | None:
        return self.files.get(name)

    def write(self, name: str, text: str) -> None:
        self.files[name] = text
        self.replaced.add(name)

    def append(self, name: str, text: str) -> None:
        self.files[name] = self.files.get(name, "") + text
        self.appended.add(name)

    def delete(self, name: str) -> None:
        self.files.pop(name, None)

    def exists(self, name: str) -> bool:
        return name in self.files

    def names(self, prefix: str) -> list[str]:
        return sorted(name for name in self.files if name.startswith(prefix))


class BlobBackend:
    """A state directory in Azure Blob Storage, reached with Microsoft Entra ID: the account allows no keys.

    Names under `append_only` go to append blobs in the log container, whose immutability policy lets blocks be
    added and nothing changed or deleted. Everything else is a block blob in the state container; appending to one
    replaces it, under a lock, since only one replica writes (the Container App runs one).
    """

    APPEND_ONLY = APPEND_ONLY

    def __init__(self, account_url: str, *, state_container: str = "state", log_container: str = "audit-log",
                 prefix: str = "", credential: Any = None) -> None:
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient

        self.service = BlobServiceClient(account_url, credential=credential or DefaultAzureCredential())
        self.state = self.service.get_container_client(state_container)
        self.log = self.service.get_container_client(log_container)
        self.prefix = prefix
        self._lock = threading.RLock()

    def _append_only(self, name: str) -> bool:
        return name.startswith(self.APPEND_ONLY)

    def _blob(self, name: str) -> Any:
        return (self.log if self._append_only(name) else self.state).get_blob_client(self.prefix + name)

    def read(self, name: str) -> str | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            return self._blob(name).download_blob().readall().decode("utf-8")
        except ResourceNotFoundError:
            return None

    def write(self, name: str, text: str) -> None:
        if self._append_only(name):
            raise PermissionError(f"{name} is append-only")
        self._blob(name).upload_blob(text.encode("utf-8"), overwrite=True)

    def append(self, name: str, text: str) -> None:
        from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError

        if not self._append_only(name):
            with self._lock:
                self.write(name, (self.read(name) or "") + text)
            return
        blob, data = self._blob(name), text.encode("utf-8")
        try:
            blob.append_block(data)
        except ResourceNotFoundError:
            with contextlib.suppress(ResourceExistsError):  # another writer created it first
                blob.create_append_blob(if_none_match="*")
            blob.append_block(data)

    def delete(self, name: str) -> None:
        from azure.core.exceptions import ResourceNotFoundError

        if self._append_only(name):
            raise PermissionError(f"{name} is append-only")
        with contextlib.suppress(ResourceNotFoundError):
            self._blob(name).delete_blob()

    def exists(self, name: str) -> bool:
        return bool(self._blob(name).exists())

    def names(self, prefix: str) -> list[str]:
        found = []
        for container in (self.state, self.log):
            found += [blob.name[len(self.prefix):] for blob in
                      container.list_blobs(name_starts_with=self.prefix + prefix)]
        return sorted(found)


class CosmosBackend:
    """A state directory's files as items in an Azure Cosmos DB container, reached with Microsoft Entra ID (WP-10).

    Each file is one item: its name, its text, and a partition key, the name's first directory, so that records,
    runs and checkpoints each sit with their own kind. Writing an item is atomic. Appending reads the item and
    replaces it only if nothing changed it in between (its ETag), so two writers cannot lose each other's lines. An
    item holds at most 2 MB. Cosmos DB has no append-only items, so the append-only files go to Blob Storage
    (`SplitBackend`).
    """

    def __init__(self, container: Any, *, prefix: str = "") -> None:
        self.container = container  # an azure.cosmos ContainerProxy
        self.prefix = prefix

    @classmethod
    def connect(cls, endpoint: str, *, database: str = "gca", container: str = "state", prefix: str = "",
                credential: Any = None) -> CosmosBackend:
        from azure.cosmos import CosmosClient
        from azure.identity import DefaultAzureCredential

        client = CosmosClient(endpoint, credential=credential or DefaultAzureCredential())
        return cls(client.get_database_client(database).get_container_client(container), prefix=prefix)

    def _item(self, name: str) -> tuple[str, str]:
        """The item's ID (a name may hold '/', which an ID may not) and its partition key."""
        return quote(self.prefix + name, safe=""), self.prefix + name.split("/", 1)[0]

    def _body(self, name: str, text: str) -> dict[str, Any]:
        item_id, partition = self._item(name)
        return {"id": item_id, "pk": partition, "name": self.prefix + name, "text": text}

    def read(self, name: str) -> str | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        item_id, partition = self._item(name)
        try:
            return self.container.read_item(item_id, partition_key=partition)["text"]
        except CosmosResourceNotFoundError:
            return None

    def write(self, name: str, text: str) -> None:
        self.container.upsert_item(self._body(name, text))

    def append(self, name: str, text: str) -> None:
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import (
            CosmosAccessConditionFailedError,
            CosmosResourceExistsError,
            CosmosResourceNotFoundError,
        )

        item_id, partition = self._item(name)
        for _ in range(50):
            try:
                item = self.container.read_item(item_id, partition_key=partition)
            except CosmosResourceNotFoundError:
                try:
                    self.container.create_item(self._body(name, text))
                    return
                except CosmosResourceExistsError:
                    continue  # another writer created it first: append to theirs
            item["text"] += text
            try:
                self.container.replace_item(item_id, item, etag=item["_etag"],
                                            match_condition=MatchConditions.IfNotModified)
                return
            except CosmosAccessConditionFailedError:
                continue  # changed since it was read: read it again
        raise RuntimeError(f"Could not append to {name}: other writers kept changing it")

    def delete(self, name: str) -> None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        item_id, partition = self._item(name)
        with contextlib.suppress(CosmosResourceNotFoundError):
            self.container.delete_item(item_id, partition_key=partition)

    def exists(self, name: str) -> bool:
        return self.read(name) is not None

    def names(self, prefix: str) -> list[str]:
        found = self.container.query_items("SELECT VALUE c.name FROM c WHERE STARTSWITH(c.name, @prefix)",
                                           parameters=[{"name": "@prefix", "value": self.prefix + prefix}],
                                           enable_cross_partition_query=True)
        return sorted(name[len(self.prefix):] for name in found)


class SplitBackend:
    """The append-only files on one backend and every other file on another.

    In Azure the audit trails, the governance trail and the ledger stay append blobs under the immutability policy,
    and the case records, runs, journals and checkpoints are Cosmos DB items. Each side lists only its own kind of
    file, so files a backend held before the split are not mistaken for current ones.
    """

    def __init__(self, *, log: Backend, state: Backend, append_only: tuple[str, ...] = APPEND_ONLY) -> None:
        self.log = log
        self.state = state
        self.append_only = append_only

    def _for(self, name: str) -> Backend:
        return self.log if name.startswith(self.append_only) else self.state

    def read(self, name: str) -> str | None:
        return self._for(name).read(name)

    def write(self, name: str, text: str) -> None:
        self._for(name).write(name, text)

    def append(self, name: str, text: str) -> None:
        self._for(name).append(name, text)

    def delete(self, name: str) -> None:
        self._for(name).delete(name)

    def exists(self, name: str) -> bool:
        return self._for(name).exists(name)

    def names(self, prefix: str) -> list[str]:
        logs = {name for name in self.log.names(prefix) if name.startswith(self.append_only)}
        others = {name for name in self.state.names(prefix) if not name.startswith(self.append_only)}
        return sorted(logs | others)
