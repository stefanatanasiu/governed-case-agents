"""Where the state directory lives: local files, or Azure Blob Storage (WP-10).

Every store reads and writes its files through these functions, with ordinary paths under the state directory. A
directory mounted on Blob Storage (`mount`) maps each path to a blob. Append-only files (the case audit trails, the
governance trail and the ledger) become append blobs in a container with a time-based immutability policy that allows
only appends, so nothing written there can be changed or deleted. Every other file becomes a block blob in a second
container. A path outside any mounted directory is a local file, as before.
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

_MOUNTS: dict[Path, Backend] = {}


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
    """Mount `root` on Blob Storage when GCA_STATE_BLOB_URL is set, as in Azure. True if `root` is mounted.

    GCA_STATE_BLOB_PREFIX keeps several deployments apart in one account. Mount before anything reads or writes the
    state directory, or what was written first lands on the local disk, where no other process sees it.
    """
    url = os.environ.get("GCA_STATE_BLOB_URL")
    if url and not is_mounted(root):
        mount(root, BlobBackend(url, prefix=os.environ.get("GCA_STATE_BLOB_PREFIX", "")))
    return is_mounted(root)


def is_mounted(root: Path) -> bool:
    return Path(root).resolve() in _MOUNTS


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

    APPEND_ONLY = ("audit/", "ledger/", "governance/audit/")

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
