"""The Model Manager (F4, ADR-0014): the reviewed catalogue and safe downloads.

**Catalogue.** ``catalogue.toml`` in this package lists every file NOVA may download.
Entries are validated strictly (plan item S13): file names are ``[A-Za-z0-9._-]+`` (no
separators, no ``..``, no drive letters, no ``:``, no reserved device names, nothing
outside ASCII), URLs are https on a listed host, and the hash, size and licence are
required.

**Downloads** (:meth:`ModelManager.download`), in this order:

1. Never unattended (S19).
2. Path safety (S14, S15): the destination stays under the models folder; that folder
   and each parent up to the NOVA folder must not be a symlink, junction or other
   reparse point; nothing is followed or overwritten through a link.
3. Enough free disk space.
4. Its **own** ``network.host`` grant from the Permission Broker (S19): the scope names
   this download alone, so no earlier approval covers it. The broker writes the audit
   entry for the decision.
5. https only, with redirects followed only to hosts listed for that entry (S18).
6. The size announced must match, and the stream is cut off beyond it (S17). It is
   written to a partial file created exclusively in the destination folder.
7. The SHA-256 is verified; on a mismatch the file is deleted (S16). On success an atomic
   replace puts it in place and the ``models`` table records it.

**Resume** (S17) only from a partial file NOVA created for the same catalogue entry: its
record (entry, expected hash and size, bytes received and the SHA-256 of those bytes)
must match the partial file exactly, or the partial is deleted and the download starts
again. The whole file is verified at the end either way.

Every outcome is audited. Downloads are done here, in NOVA's main process, never by a
worker (ADR-0011).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import stat
import tomllib
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from nova.core.actions import RiskLevel
from nova.core.audit import AuditLog
from nova.core.consent import ConsentRequest, PermissionBroker
from nova.core.errors import NovaError
from nova.core.storage import Storage
from nova.platform.processes import is_link_or_reparse_point

logger = logging.getLogger(__name__)

KINDS = frozenset({"llm", "binary"})
_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{0,63}$")
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(\.{_LABEL})+$")  # a DNS name, never an IP
_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{i}" for i in range(10)}
    | {f"lpt{i}" for i in range(10)}
)
MAX_REDIRECTS = 5
CHUNK_BYTES = 1024 * 1024
RECORD_EVERY_BYTES = 8 * 1024 * 1024
DISK_MARGIN_BYTES = 512 * 1024 * 1024
TIMEOUT = httpx.Timeout(30.0, read=60.0)


class CatalogueError(NovaError):
    """The catalogue, or one of its entries, is invalid."""


class DownloadError(NovaError):
    """A download was refused or failed; nothing was installed."""


# ---------------------------------------------------------------------------- catalogue


def check_file_name(name: str) -> str:
    """Raise CatalogueError unless ``name`` is a safe file name on every OS (S13)."""
    if not name.isascii() or not _NAME.fullmatch(name):
        raise CatalogueError("A catalogue file name has characters NOVA does not allow")
    if ".." in name or name.startswith(".") or name.endswith("."):
        raise CatalogueError("A catalogue file name has dots NOVA does not allow")
    if name.split(".", 1)[0].lower() in _RESERVED:
        raise CatalogueError("A catalogue file name is a reserved Windows device name")
    return name


def _check_host(host: str) -> str:
    if not host.isascii() or not _HOST.fullmatch(host):
        raise CatalogueError(f"Invalid download host {host[:60]!r}")
    return host


def _check_url(url: str, hosts: frozenset[str]) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise CatalogueError("Catalogue downloads must use https")
    if parts.username or parts.password or parts.port not in (None, 443):
        raise CatalogueError("A catalogue URL has a user name, password or port")
    if (parts.hostname or "") not in hosts:
        raise CatalogueError("A catalogue URL's host is not in its allowed hosts")
    return url


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    """One file NOVA takes out of a downloaded zip: found by ``path`` inside the
    archive, written flat as ``name``, and kept only with exactly this size and hash."""

    name: str
    size: int
    sha256: str
    path: str = ""  # the member's path inside the zip; "" means the same as name

    @property
    def archive_path(self) -> str:
        return self.path or self.name


MAX_MEMBERS = 64


@dataclass(frozen=True, slots=True)
class CatalogueEntry:
    id: str
    kind: str
    name: str
    revision: str
    licence: str
    licence_url: str
    verified: str
    verified_by: str
    size: int
    sha256: str
    ram_mb: int
    languages: tuple[str, ...]
    url: str
    hosts: frozenset[str]
    restrictions: str = ""
    unpack: tuple[ArchiveMember, ...] = ()

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""


def _text(data: Mapping[str, Any], key: str, *, required: bool = True) -> str:
    value = data.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise CatalogueError(f"Catalogue entry field '{key}' is missing or not text")
    if any(ord(ch) < 32 for ch in value):
        raise CatalogueError(f"Catalogue entry field '{key}' has a control character")
    return value


def parse_entry(data: Mapping[str, Any]) -> CatalogueEntry:
    """Validate one ``[[file]]`` table. Unknown fields are refused."""
    known = set(CatalogueEntry.__dataclass_fields__)
    unknown = sorted(set(data) - known)
    if unknown:
        raise CatalogueError(f"Unknown catalogue fields: {', '.join(unknown)}")
    entry_id = _text(data, "id")
    if not _ID.fullmatch(entry_id):
        raise CatalogueError(f"Invalid catalogue id {entry_id[:40]!r}")
    kind = _text(data, "kind")
    if kind not in KINDS:
        raise CatalogueError(f"Unknown catalogue kind {kind[:20]!r}")
    size, ram = data.get("size"), data.get("ram_mb", 0)
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise CatalogueError("A catalogue size must be a positive number of bytes")
    if not isinstance(ram, int) or isinstance(ram, bool) or ram < 0:
        raise CatalogueError("A catalogue ram_mb must be zero or more")
    sha = _text(data, "sha256")
    if not _SHA256.fullmatch(sha):
        raise CatalogueError("A catalogue SHA-256 must be 64 lowercase hex digits")
    raw_hosts = data.get("hosts")
    if not isinstance(raw_hosts, list) or not raw_hosts:
        raise CatalogueError("A catalogue entry needs its allowed hosts")
    hosts = frozenset(_check_host(str(h)) for h in raw_hosts)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    languages = data.get("languages", [])
    if not isinstance(languages, list):
        raise CatalogueError("Catalogue languages must be a list")
    verified = _text(data, "verified")
    try:
        date.fromisoformat(verified)
    except ValueError as exc:
        raise CatalogueError("A catalogue 'verified' date must be YYYY-MM-DD") from exc
    licence_url = _text(data, "licence_url")
    if urlsplit(licence_url).scheme != "https":
        raise CatalogueError("A catalogue licence URL must use https")
    return CatalogueEntry(
        id=entry_id,
        kind=kind,
        name=check_file_name(_text(data, "name")),
        revision=_text(data, "revision"),
        licence=_text(data, "licence"),
        licence_url=licence_url,
        verified=verified,
        verified_by=_text(data, "verified_by"),
        size=size,
        sha256=sha,
        ram_mb=ram,
        languages=tuple(str(x) for x in languages),  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        url=_check_url(_text(data, "url"), hosts),
        hosts=hosts,
        restrictions=_text(data, "restrictions", required=False),
        unpack=_parse_unpack(data.get("unpack", []), kind, check_file_name(_text(data, "name"))),
    )


_ZIP_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _parse_unpack(raw: object, kind: str, name: str) -> tuple[ArchiveMember, ...]:
    if raw == []:
        return ()
    if kind != "binary" or not name.lower().endswith(".zip"):
        raise CatalogueError("Only a binary .zip entry can list files to unpack")
    if not isinstance(raw, list) or not raw or len(raw) > MAX_MEMBERS:  # pyright: ignore[reportUnknownArgumentType]
        raise CatalogueError(f"'unpack' must list 1-{MAX_MEMBERS} files")
    members: list[ArchiveMember] = []
    for item in raw:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, dict):
            raise CatalogueError("Each file to unpack must be a table")
        fields: dict[str, Any] = item  # pyright: ignore[reportUnknownVariableType]
        unknown = sorted(set(fields) - {"name", "size", "sha256", "path"})
        if unknown:
            raise CatalogueError(f"Unknown unpack fields: {', '.join(unknown)}")
        size = fields.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise CatalogueError("An unpacked file needs a positive size")
        sha = _text(fields, "sha256")
        if not _SHA256.fullmatch(sha):
            raise CatalogueError("An unpacked file's SHA-256 must be 64 lowercase hex digits")
        path = _text(fields, "path", required=False)
        if path and not all(
            _ZIP_SEGMENT.fullmatch(p) and p not in (".", "..") for p in path.split("/")
        ):
            raise CatalogueError("An archive path must be plain names joined by '/'")
        members.append(ArchiveMember(check_file_name(_text(fields, "name")), size, sha, path))
    names = [m.name.lower() for m in members]
    paths = [m.archive_path for m in members]
    if len(set(names)) != len(names) or len(set(paths)) != len(paths):
        raise CatalogueError("An archive lists the same file twice")
    return tuple(members)


def parse_catalogue(text: str) -> dict[str, CatalogueEntry]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CatalogueError("The catalogue is not valid TOML") from exc
    if data.get("schema") != 1:
        raise CatalogueError("Unknown catalogue schema")
    files = data.get("file", [])
    if not isinstance(files, list):
        raise CatalogueError("The catalogue's 'file' entries must be a list")
    entries: dict[str, CatalogueEntry] = {}
    names: set[tuple[str, str]] = set()
    for item in files:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(item, dict):
            raise CatalogueError("A catalogue entry must be a table")
        entry = parse_entry(item)  # pyright: ignore[reportUnknownArgumentType]
        key = (entry.kind, entry.name.lower())
        if entry.id in entries or key in names:
            raise CatalogueError(f"Duplicate catalogue entry {entry.id!r}")
        entries[entry.id] = entry
        names.add(key)
    return entries


def load_catalogue() -> dict[str, CatalogueEntry]:
    """The catalogue shipped with NOVA."""
    text = Path(__file__).with_name("catalogue.toml").read_text(encoding="utf-8")
    return parse_catalogue(text)


# ---------------------------------------------------------------------------- paths


def check_folder_chain(folder: Path, root: Path) -> None:
    """``folder`` must be ``root`` or under it, and neither it nor any folder between it
    and ``root`` (both included) may be a link or reparse point (S14)."""
    folder, root = Path(os.path.abspath(folder)), Path(os.path.abspath(root))
    if folder != root and root not in folder.parents:
        raise DownloadError("The models folder is not inside NOVA's folder")
    current = folder
    while True:
        if is_link_or_reparse_point(current):
            raise DownloadError(
                "A folder on the way to the models folder is a link or junction; "
                "the download was refused",
                detail=current.name,
            )
        if current == root:
            return
        current = current.parent


def _ensure_folder(folder: Path, root: Path) -> None:
    check_folder_chain(folder, root)
    missing: list[Path] = []
    current = folder
    while not current.exists() and current != root:
        missing.append(current)
        current = current.parent
    for path in reversed(missing):
        path.mkdir(exist_ok=True)
        check_folder_chain(path, root)
    check_folder_chain(folder, root)


def _regular_or_absent(path: Path) -> bool:
    """True if nothing is there or a plain file; False for a link, junction or folder."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    return stat.S_ISREG(info.st_mode) and not is_link_or_reparse_point(path)


def _sha256_of(path: Path, limit: int | None = None) -> Any:
    digest = hashlib.sha256()
    remaining = limit
    with path.open("rb") as handle:
        while True:
            size = CHUNK_BYTES if remaining is None else min(CHUNK_BYTES, remaining)
            if size == 0:
                break
            chunk = handle.read(size)
            if not chunk:
                break
            digest.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return digest


# ---------------------------------------------------------------------------- manager


@dataclass(frozen=True, slots=True)
class InstalledFile:
    entry: CatalogueEntry
    path: Path


@dataclass(frozen=True, slots=True)
class DownloadPreview:
    """What the approval dialog shows (ADR-0014 section 2)."""

    name: str
    licence: str
    licence_url: str
    host: str
    size: int
    free_bytes: int
    sha256: str
    restrictions: str

    def text(self) -> str:
        return (
            f"{self.name} ({self.size / 1024**3:.2f} GB) from {self.host}; licence "
            f"{self.licence}; {self.free_bytes / 1024**3:.1f} GB free; SHA-256 {self.sha256}"
            + (f"; restrictions: {self.restrictions}" if self.restrictions else "")
        )


Progress = Callable[[int, int], None]
Clock = Callable[[], str]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ModelManager:
    def __init__(
        self,
        *,
        home: Path,
        storage: Storage,
        audit: AuditLog,
        consent: PermissionBroker,
        catalogue: Mapping[str, CatalogueEntry] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock = _now,
    ) -> None:
        self._home = home
        self._folder = home / "models"
        self._storage = storage
        self._audit = audit
        self._consent = consent
        self._catalogue = dict(load_catalogue() if catalogue is None else catalogue)
        self._transport = transport
        self._clock = clock

    @property
    def folder(self) -> Path:
        return self._folder

    def entries(self) -> list[CatalogueEntry]:
        return sorted(self._catalogue.values(), key=lambda e: e.id)

    def entry(self, entry_id: str) -> CatalogueEntry:
        entry = self._catalogue.get(entry_id)
        if entry is None:
            raise DownloadError("NOVA downloads only files in its reviewed catalogue")
        return entry

    def destination(self, entry: CatalogueEntry) -> Path:
        folder = self._folder / entry.kind
        path = folder / check_file_name(entry.name)
        resolved = Path(os.path.abspath(path))
        if resolved.parent != Path(os.path.abspath(folder)):
            raise DownloadError("A download would leave the models folder")
        return path

    def unpack_folder(self, entry: CatalogueEntry) -> Path:
        """Where an archive's pinned files go: ``models/<kind>/<entry id>/``."""
        folder = self._folder / entry.kind / entry.id
        if Path(os.path.abspath(folder)).parent != Path(os.path.abspath(self._folder / entry.kind)):
            raise DownloadError("An unpack folder would leave the models folder")
        return folder

    def unpacked_files(self, entry_id: str) -> tuple[tuple[Path, str], ...]:
        """The installed files of an archive entry as ``(path, sha256)`` pins.

        Each must be a plain file (no link) under a safe folder; the hashes themselves are
        checked by the Process Supervisor right before a worker starts (S16)."""
        entry = self.entry(entry_id)
        if not entry.unpack:
            raise DownloadError("This catalogue entry is not an archive")
        if not any(i.entry.id == entry.id for i in self.installed()):
            raise DownloadError("This file is not installed")
        folder = self.unpack_folder(entry)
        check_folder_chain(folder, self._home)
        pins: list[tuple[Path, str]] = []
        for member in entry.unpack:
            path = folder / member.name
            if not path.exists() or not _regular_or_absent(path):
                raise DownloadError("An unpacked file is missing or is not a plain file")
            pins.append((path, member.sha256))
        return tuple(pins)

    def preview(self, entry_id: str) -> DownloadPreview:
        entry = self.entry(entry_id)
        free = shutil.disk_usage(self._existing_ancestor(self._folder)).free
        return DownloadPreview(
            entry.name,
            entry.licence,
            entry.licence_url,
            entry.host,
            entry.size,
            free,
            entry.sha256,
            entry.restrictions,
        )

    def installed(self) -> list[InstalledFile]:
        """Recorded files whose entry still exists (not re-hashed: see :meth:`verified_path`)."""
        found: list[InstalledFile] = []
        for row in self._storage.model_rows():
            entry = self._catalogue.get(row.model_id)
            if entry is not None and row.sha256 == entry.sha256:
                found.append(InstalledFile(entry, self.destination(entry)))
        return found

    def verified_path(self, entry_id: str) -> Path:
        """The installed file, re-checked now: a plain file (no link) under a safe folder
        with the catalogue's size and SHA-256. Use right before loading it (S16)."""
        entry = self.entry(entry_id)
        path = self.destination(entry)
        check_folder_chain(path.parent, self._home)
        if not path.exists() or not _regular_or_absent(path):
            raise DownloadError("The file is not installed (or is not a plain file)")
        if path.stat().st_size != entry.size or not hmac.compare_digest(
            _sha256_of(path).hexdigest(), entry.sha256
        ):
            self._record("model.check", entry.id, "denied", "hash_mismatch")
            raise DownloadError("The installed file has changed; it will not be loaded")
        return path

    # ------------------------------------------------------------------ download

    async def download(
        self,
        entry_id: str,
        *,
        unattended: bool = False,
        progress: Progress | None = None,
    ) -> InstalledFile:
        entry = self.entry(entry_id)
        if unattended:
            self._record("download.refused", entry.id, "denied", "unattended")
            raise DownloadError("Downloads never run unattended; start it from Settings")
        dest = self.destination(entry)
        try:
            _ensure_folder(dest.parent, self._home)
        except DownloadError:
            self._record("download.refused", entry.id, "denied", "reparse_point")
            raise
        if not _regular_or_absent(dest):
            self._record("download.refused", entry.id, "denied", "link_at_destination")
            raise DownloadError(
                "Something other than a plain file is where the download would go; "
                "NOVA will not follow or replace it",
                detail=dest.name,
            )
        preview = self.preview(entry.id)
        if preview.free_bytes < entry.size + DISK_MARGIN_BYTES:
            self._record("download.refused", entry.id, "denied", "disk_full")
            raise DownloadError("Not enough free disk space for this download")

        decision = await self._consent.request(
            ConsentRequest(
                permission="network.host",
                # A fresh scope for every download: no earlier approval covers this one.
                scope=f"{entry.host} download {entry.id} {uuid.uuid4().hex[:12]}",
                reason=f"Download {entry.name} for local AI",
                requester="models",
                risk=RiskLevel.SENSITIVE,
                preview=preview.text(),
            )
        )
        if not decision.allowed:
            raise DownloadError(f"The download was not approved ({decision.message})")

        self._record("download.start", entry.id, "approved", "started")
        try:
            await self._fetch(entry, dest, progress)
        except DownloadError as exc:
            self._record("download.failed", entry.id, "approved", exc.detail or "failed")
            raise
        except OSError as exc:
            self._record("download.failed", entry.id, "approved", "io_error")
            raise DownloadError(
                "The file could not be written; nothing was installed", detail="io_error"
            ) from exc
        if entry.unpack:
            try:
                await asyncio.to_thread(self._unpack, entry, dest)
            except DownloadError as exc:
                self._record("download.failed", entry.id, "approved", exc.detail or "unpack")
                raise
            except (OSError, zipfile.BadZipFile) as exc:
                self._record("download.failed", entry.id, "approved", "unpack_error")
                raise DownloadError(
                    "The downloaded archive could not be unpacked; nothing was installed",
                    detail="unpack_error",
                ) from exc
        self._storage.record_model(entry.id, entry.kind, entry.name, entry.sha256, self._clock())
        self._record("download.done", entry.id, "approved", "installed")
        logger.info("Installed %s (%d bytes, SHA-256 verified)", entry.name, entry.size)
        return InstalledFile(entry, dest)

    async def _fetch(self, entry: CatalogueEntry, dest: Path, progress: Progress | None) -> None:
        partial = dest.with_name(f".{dest.name}.partial")
        record = dest.with_name(f".{dest.name}.partial.json")
        offset, digest = self._resumable(entry, partial, record)
        async with httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=False,  # each hop is checked against the entry's hosts
            trust_env=False,
            timeout=TIMEOUT,
        ) as client:
            response = await self._open(client, entry, offset)
            try:
                if offset and response.status_code == 200:
                    offset, digest = 0, hashlib.sha256()  # the server ignored the range
                    self._discard(partial, record)
                elif offset and not _range_matches(response, offset, entry.size):
                    raise DownloadError(
                        "The server sent the wrong part of the file", detail="range"
                    )
                expected = entry.size - offset
                announced = response.headers.get("content-length")
                if announced is not None and announced.strip() != str(expected):
                    raise DownloadError(
                        "The server's file size does not match the catalogue", detail="size"
                    )
                await self._stream(response, entry, partial, record, offset, digest, progress)
            finally:
                await response.aclose()
        received = partial.stat().st_size
        if received != entry.size:
            raise DownloadError("The download ended early; it can be resumed", detail="truncated")
        if not hmac.compare_digest(digest.hexdigest(), entry.sha256):
            self._discard(partial, record)
            raise DownloadError(
                "The downloaded file's SHA-256 does not match the catalogue; it was deleted",
                detail="hash_mismatch",
            )
        if not _regular_or_absent(dest):
            self._discard(partial, record)
            raise DownloadError("A link appeared at the destination", detail="link_at_destination")
        os.replace(partial, dest)
        record.unlink(missing_ok=True)

    async def _open(
        self, client: httpx.AsyncClient, entry: CatalogueEntry, offset: int
    ) -> httpx.Response:
        url = entry.url
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        for _ in range(MAX_REDIRECTS + 1):
            request = client.build_request("GET", url, headers=headers)
            response = await client.send(request, stream=True)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location", "")
                await response.aclose()
                url = urljoin(url, location)
                parts = urlsplit(url)
                if parts.scheme != "https" or (parts.hostname or "") not in entry.hosts:
                    self._record("download.refused", entry.id, "denied", "redirect_host")
                    raise DownloadError(
                        "The download was redirected to a host not listed for this file",
                        detail="redirect_host",
                    )
                continue
            if response.status_code not in (200, 206):
                await response.aclose()
                raise DownloadError(
                    f"The server answered {response.status_code}", detail="http_status"
                )
            return response
        raise DownloadError("Too many redirects", detail="redirects")

    async def _stream(
        self,
        response: httpx.Response,
        entry: CatalogueEntry,
        partial: Path,
        record: Path,
        offset: int,
        digest: Any,
        progress: Progress | None,
    ) -> None:
        received = offset
        since_record = 0
        handle = (
            partial.open("r+b") if offset else partial.open("xb")  # exclusive: never reuse
        )
        with handle:
            handle.seek(offset)
            handle.truncate()
            try:
                async for chunk in response.aiter_bytes():  # as received: none held back
                    if received + len(chunk) > entry.size:
                        raise DownloadError(
                            "The server sent more than the catalogue size; stopped",
                            detail="oversize",
                        )
                    handle.write(chunk)
                    digest.update(chunk)
                    received += len(chunk)
                    since_record += len(chunk)
                    if since_record >= RECORD_EVERY_BYTES:
                        handle.flush()
                        self._write_record(record, entry, received, digest)
                        since_record = 0
                    if progress is not None:
                        progress(received, entry.size)
            except DownloadError:
                handle.close()
                self._discard(partial, record)
                raise
            except (httpx.HTTPError, OSError) as exc:
                handle.flush()
                self._write_record(record, entry, received, digest)
                raise DownloadError(
                    "The download was interrupted; it can be resumed", detail="interrupted"
                ) from exc
            finally:
                if not handle.closed:
                    handle.flush()
                    os.fsync(handle.fileno())
        if received < entry.size:
            self._write_record(record, entry, received, digest)

    # ------------------------------------------------------------------ resume

    def _resumable(self, entry: CatalogueEntry, partial: Path, record: Path) -> tuple[int, Any]:
        """``(offset, hasher)`` to continue from a verified partial, else ``(0, new)``
        with any other partial deleted."""
        fresh: tuple[int, Any] = (0, hashlib.sha256())
        if not partial.exists() and not record.exists() and not partial.is_symlink():
            return fresh
        try:
            if not (_regular_or_absent(partial) and _regular_or_absent(record)):
                raise ValueError("link")
            data = json.loads(record.read_text(encoding="utf-8"))
            received = int(data["received"])
            ok = (
                data.get("id") == entry.id
                and data.get("sha256") == entry.sha256
                and int(data.get("size", -1)) == entry.size
                and 0 < received < entry.size
                and partial.stat().st_size == received
            )
            if not ok:
                raise ValueError("record")
            digest = _sha256_of(partial, received)
            if not hmac.compare_digest(digest.hexdigest(), str(data.get("prefix_sha256"))):
                raise ValueError("prefix")
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            self._discard(partial, record)
            return fresh
        logger.info("Resuming %s from %d of %d bytes", entry.name, received, entry.size)
        return received, digest

    @staticmethod
    def _write_record(record: Path, entry: CatalogueEntry, received: int, digest: Any) -> None:
        data = {
            "id": entry.id,
            "sha256": entry.sha256,
            "size": entry.size,
            "received": received,
            "prefix_sha256": digest.copy().hexdigest(),
        }
        temporary = record.with_name(record.name + ".tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temporary, record)

    # ------------------------------------------------------------------ unpacking

    def _unpack(self, entry: CatalogueEntry, archive: Path) -> None:
        """Write each pinned member of a verified zip, and nothing else (blocking)."""
        folder = self.unpack_folder(entry)
        try:
            _ensure_folder(folder, self._home)
        except DownloadError as exc:
            raise DownloadError(exc.message, detail="reparse_point") from exc
        written: list[Path] = []
        try:
            with zipfile.ZipFile(archive) as zipped:
                by_path: dict[str, list[zipfile.ZipInfo]] = {}
                for info in zipped.infolist():
                    by_path.setdefault(info.filename, []).append(info)
                for member in entry.unpack:
                    written.append(self._unpack_member(zipped, by_path, member, folder))
        except BaseException:
            self._discard(*written)
            raise

    def _unpack_member(
        self,
        zipped: zipfile.ZipFile,
        by_path: Mapping[str, Sequence[zipfile.ZipInfo]],
        member: ArchiveMember,
        folder: Path,
    ) -> Path:
        found = by_path.get(member.archive_path, [])
        if len(found) != 1:
            raise DownloadError(
                "The archive does not hold exactly one copy of a pinned file",
                detail="unpack_member_missing",
            )
        info = found[0]
        file_type = (info.external_attr >> 16) & 0o170000
        if info.is_dir() or file_type not in (0, stat.S_IFREG) or info.flag_bits & 0x1:
            raise DownloadError(
                "A pinned file in the archive is a link, a folder or encrypted",
                detail="unpack_not_a_file",
            )
        if info.file_size != member.size:
            raise DownloadError(
                "A pinned file in the archive has the wrong size", detail="unpack_size"
            )
        target = folder / member.name
        if not _regular_or_absent(target):
            raise DownloadError(
                "Something other than a plain file is where an unpacked file would go",
                detail="unpack_link",
            )
        temporary = folder / f".{member.name}.unpacking"
        self._discard(temporary)
        digest = hashlib.sha256()
        count = 0
        try:
            with zipped.open(info) as source, temporary.open("xb") as out:
                while chunk := source.read(CHUNK_BYTES):
                    count += len(chunk)
                    if count > member.size:
                        raise DownloadError(
                            "A pinned file in the archive is larger than it claims",
                            detail="unpack_size",
                        )
                    digest.update(chunk)
                    out.write(chunk)
            if count != member.size or not hmac.compare_digest(digest.hexdigest(), member.sha256):
                raise DownloadError(
                    "A file in the archive does not match its pinned SHA-256",
                    detail="unpack_hash",
                )
            os.replace(temporary, target)
        except BaseException:
            self._discard(temporary)
            raise
        return target

    @staticmethod
    def _discard(*paths: Path) -> None:
        for path in paths:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()  # unlinks a link itself, never its target

    # ------------------------------------------------------------------ helpers

    def _existing_ancestor(self, path: Path) -> Path:
        while not path.exists() and path != path.parent:
            path = path.parent
        return path

    def _record(self, action: str, target: str, decision: str, outcome: str) -> None:
        try:
            self._audit.record(
                actor="system", action=action, target=target, decision=decision, outcome=outcome
            )
        except NovaError as exc:
            logger.error("Audit entry %s for %s was not written: %s", action, target, exc.message)


def _range_matches(response: httpx.Response, offset: int, size: int) -> bool:
    if response.status_code != 206:
        return False
    return response.headers.get("content-range", "").strip() == f"bytes {offset}-{size - 1}/{size}"
