"""The Model Manager (M8.4, ADR-0014): catalogue validation and safe downloads, plan items
S13-S19. The server is a scripted fake (httpx.MockTransport): no socket is opened and
nothing is downloaded from anywhere."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from nova.core.audit import AuditLog
from nova.core.consent import ConsentRequest, Duration, PermissionBroker, PromptAnswer
from nova.core.secret_store import UnavailableSecretStore
from nova.core.storage import Storage
from nova.platform import models
from nova.platform.models import (
    CatalogueError,
    DownloadError,
    ModelManager,
    check_file_name,
    load_catalogue,
    parse_catalogue,
    parse_entry,
)

WINDOWS = sys.platform == "win32"
DATA = bytes(range(256)) * 4096 + b"tail"  # ~1 MB, not a multiple of the chunk size
URL = "https://models.example/files/test-model.gguf"


def entry_fields(**overrides: object) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "id": "test-model-q4",
        "kind": "llm",
        "name": "test-model-Q4_K_M.gguf",
        "revision": "abc1234",
        "licence": "Apache-2.0",
        "licence_url": "https://models.example/LICENSE",
        "verified": "2026-12-19",
        "verified_by": "owner",
        "size": len(DATA),
        "sha256": hashlib.sha256(DATA).hexdigest(),
        "ram_mb": 1024,
        "languages": ["en"],
        "url": URL,
        "hosts": ["models.example", "cdn.example"],
    }
    fields.update(overrides)
    return fields


ENTRY = parse_entry(entry_fields())


# ---------------------------------------------------------------------------- S13


class TestFileNames:
    @pytest.mark.parametrize(
        "name",
        [
            "../evil.gguf",
            "..",
            "a/b.gguf",
            "a\\b.gguf",
            "C:evil.gguf",
            "model.gguf:stream",
            "CON",
            "con.gguf",
            "NUL.txt",
            "COM1.gguf",
            "LPT9",
            "conin$",
            "\uff4dodel.gguf",  # fullwidth m
            "m\u043edel.gguf",  # Cyrillic o
            "model\u200b.gguf",  # zero-width space
            ".hidden.gguf",
            "trailing.",
            "a..b.gguf",
            "",
            "a" * 129,
            "two words.gguf",
            "tab\t.gguf",
        ],
    )
    def test_unsafe_names_are_refused(self, name: str) -> None:
        with pytest.raises(CatalogueError):
            check_file_name(name)

    @pytest.mark.parametrize(
        "name", ["Qwen3-1.7B-Q4_K_M.gguf", "llama-server.exe", "ggml_base.dll", "a"]
    )
    def test_ordinary_names_pass(self, name: str) -> None:
        assert check_file_name(name) == name


class TestCatalogueEntries:
    def test_a_complete_entry_parses(self) -> None:
        assert ENTRY.host == "models.example"
        assert ENTRY.hosts == frozenset({"models.example", "cdn.example"})

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("url", "http://models.example/x.gguf", "https"),
            ("url", "https://other.example/x.gguf", "allowed hosts"),
            ("url", "https://user:pw@models.example/x", "user name"),
            ("url", "https://models.example:8443/x", "port"),
            ("hosts", ["192.0.2.1"], "host"),
            ("hosts", [], "allowed hosts"),
            ("hosts", ["Models.Example"], "host"),
            ("sha256", "ABC", "SHA-256"),
            ("sha256", "0" * 63, "SHA-256"),
            ("size", 0, "positive"),
            ("size", True, "positive"),
            ("kind", "plugin", "kind"),
            ("id", "Bad Id", "id"),
            ("verified", "19/12/2026", "YYYY-MM-DD"),
            ("licence", "", "licence"),
            ("licence_url", "http://x.example/l", "licence URL"),
            ("name", "../x.gguf", "file name"),
            ("revision", "a\nb", "control"),
        ],
    )
    def test_invalid_fields_are_refused(self, field: str, value: object, message: str) -> None:
        with pytest.raises(CatalogueError, match=message):
            parse_entry(entry_fields(**{field: value}))

    def test_unknown_fields_are_refused(self) -> None:
        with pytest.raises(CatalogueError, match="Unknown catalogue fields: auto_update"):
            parse_entry(entry_fields(auto_update=True))

    def test_duplicates_are_refused(self) -> None:
        one = 'schema = 1\n[[file]]\nid = "a"\n'
        with pytest.raises(CatalogueError):
            parse_catalogue(one + one)

    def test_the_shipped_catalogue_is_valid_and_empty_until_m8_5(self) -> None:
        assert load_catalogue() == {}

    def test_an_unknown_schema_is_refused(self) -> None:
        with pytest.raises(CatalogueError, match="schema"):
            parse_catalogue("schema = 2\nfile = []\n")


# ---------------------------------------------------------------------------- fixtures


class FakeServer:
    """Serves ``DATA`` at URL, with optional redirects, Range support and faults."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {URL: DATA}
        self.redirects: dict[str, str] = {}
        self.honour_range = True
        self.length_override: str | None = None
        self.extra = b""
        self.fail_after: int | None = None
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url in self.redirects:
            return httpx.Response(302, headers={"location": self.redirects[url]})
        body = self.files.get(url)
        if body is None:
            return httpx.Response(404)
        body = body + self.extra
        status, start = 200, 0
        headers: dict[str, str] = {}
        wanted = request.headers.get("range")
        if wanted and self.honour_range:
            start = int(wanted.removeprefix("bytes=").rstrip("-"))
            status = 206
            headers["content-range"] = f"bytes {start}-{len(body) - 1}/{len(body)}"
        part = body[start:]
        headers["content-length"] = self.length_override or str(len(part))
        if self.fail_after is not None:
            cut = self.fail_after
            self.fail_after = None
            return httpx.Response(status, headers=headers, stream=_Broken(part[:cut]))
        return httpx.Response(status, headers=headers, content=part)


class _Broken(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data
        raise httpx.ReadError("connection lost")


class Bridge:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.asked: list[ConsentRequest] = []

    async def ask(
        self, request: ConsentRequest, durations: tuple[Duration, ...]
    ) -> PromptAnswer | None:
        self.asked.append(request)
        return PromptAnswer(self.approve, Duration.ONCE)


class Setup:
    def __init__(self, home: Path, *, approve: bool = True, bridge: bool = True) -> None:
        self.home = home
        home.mkdir(parents=True, exist_ok=True)
        self.storage = Storage.in_memory()
        signer = UnavailableSecretStore("tests")
        self.audit = AuditLog(self.storage, signer)
        self.bridge = Bridge(approve)
        broker = PermissionBroker(
            self.storage, signer, self.audit, bridge=self.bridge if bridge else None
        )
        self.server = FakeServer()
        self.manager = ModelManager(
            home=home,
            storage=self.storage,
            audit=self.audit,
            consent=broker,
            catalogue={ENTRY.id: ENTRY},
            transport=httpx.MockTransport(self.server.handler),
            clock=lambda: "2026-12-19T12:00:00+00:00",
        )
        self.dest = home / "models" / "llm" / ENTRY.name
        self.partial = self.dest.with_name(f".{ENTRY.name}.partial")
        self.record = self.dest.with_name(f".{ENTRY.name}.partial.json")

    def outcomes(self, prefix: str = "download.") -> list[tuple[str, str]]:
        return [(e.action, e.outcome) for e in self.audit.entries() if e.action.startswith(prefix)]

    async def download(self, **kw: Any) -> Any:
        return await self.manager.download(ENTRY.id, **kw)


@pytest.fixture
def setup(tmp_path: Path) -> Setup:
    return Setup(tmp_path / "NOVA")


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("this account cannot create symbolic links")


# ---------------------------------------------------------------------------- success


class TestSuccessfulDownload:
    async def test_downloads_verifies_installs_and_records(self, setup: Setup) -> None:
        seen: list[tuple[int, int]] = []

        def progress(got: int, total: int) -> None:
            seen.append((got, total))

        installed = await setup.download(progress=progress)
        assert installed.path == setup.dest
        assert setup.dest.read_bytes() == DATA
        assert not setup.partial.exists()
        assert not setup.record.exists()
        assert seen[-1] == (len(DATA), len(DATA))
        row = setup.storage.model_rows()[0]
        assert (row.model_id, row.file, row.sha256) == (ENTRY.id, ENTRY.name, ENTRY.sha256)
        assert setup.outcomes() == [("download.start", "started"), ("download.done", "installed")]
        assert setup.manager.verified_path(ENTRY.id) == setup.dest
        assert [i.entry.id for i in setup.manager.installed()] == [ENTRY.id]

    async def test_the_dialog_shows_licence_host_size_disk_and_hash(self, setup: Setup) -> None:
        await setup.download()
        request = setup.bridge.asked[0]
        assert request.permission == "network.host"
        assert request.requester == "models"
        for text in ("test-model-Q4_K_M.gguf", "models.example", "Apache-2.0", ENTRY.sha256):
            assert text in request.preview
        assert "GB free" in request.preview

    async def test_requests_ignore_proxy_settings_and_carry_no_cookies(
        self, setup: Setup, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
        await setup.download()
        assert setup.server.requests[0].url.host == "models.example"
        assert "cookie" not in setup.server.requests[0].headers


# ---------------------------------------------------------------------------- S19


class TestApproval:
    async def test_no_grant_no_request(self, setup: Setup) -> None:
        refused = Setup(setup.home.parent / "other", approve=False)
        with pytest.raises(DownloadError, match="not approved"):
            await refused.download()
        assert refused.server.requests == []
        assert not refused.dest.exists()

    async def test_without_a_window_nothing_is_downloaded(self, tmp_path: Path) -> None:
        nobody = Setup(tmp_path / "N", bridge=False)
        with pytest.raises(DownloadError, match="not approved"):
            await nobody.download()
        assert nobody.server.requests == []

    async def test_never_unattended_and_not_even_asked(self, setup: Setup) -> None:
        with pytest.raises(DownloadError, match="never run unattended"):
            await setup.download(unattended=True)
        assert setup.bridge.asked == []
        assert setup.server.requests == []
        assert setup.outcomes() == [("download.refused", "unattended")]

    async def test_every_download_is_approved_separately(self, setup: Setup) -> None:
        await setup.download()
        setup.dest.unlink()
        await setup.download()
        assert len(setup.bridge.asked) == 2
        assert setup.bridge.asked[0].scope != setup.bridge.asked[1].scope

    async def test_a_file_outside_the_catalogue_is_never_downloaded(self, setup: Setup) -> None:
        with pytest.raises(DownloadError, match="reviewed catalogue"):
            await setup.manager.download("not-in-catalogue")
        assert setup.bridge.asked == []

    async def test_not_enough_disk_space(
        self, setup: Setup, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        def tiny_disk(_: object) -> object:
            return shutil._ntuple_diskusage(10, 10, 1)  # pyright: ignore[reportPrivateUsage]

        monkeypatch.setattr(models.shutil, "disk_usage", tiny_disk)
        with pytest.raises(DownloadError, match="disk space"):
            await setup.download()
        assert setup.bridge.asked == []


# ---------------------------------------------------------------------------- S18


class TestRedirects:
    async def test_a_redirect_to_a_listed_host_is_followed(self, setup: Setup) -> None:
        target = "https://cdn.example/blob/123"
        setup.server.redirects[URL] = target
        setup.server.files[target] = DATA
        await setup.download()
        assert [str(r.url) for r in setup.server.requests] == [URL, target]

    @pytest.mark.parametrize(
        "target",
        [
            "https://evil.example/x.gguf",
            "http://cdn.example/x.gguf",
            "https://cdn.example.evil.example/x",
            "https://192.0.2.1/x",
        ],
    )
    async def test_a_redirect_elsewhere_is_refused_and_audited(
        self, setup: Setup, target: str
    ) -> None:
        setup.server.redirects[URL] = target
        with pytest.raises(DownloadError, match="not listed"):
            await setup.download()
        assert len(setup.server.requests) == 1  # never fetched from the target
        assert ("download.refused", "redirect_host") in setup.outcomes()
        assert not setup.dest.exists()

    async def test_endless_redirects_stop(self, setup: Setup) -> None:
        setup.server.redirects[URL] = "https://cdn.example/a"
        setup.server.redirects["https://cdn.example/a"] = URL
        with pytest.raises(DownloadError, match="Too many redirects"):
            await setup.download()


# ---------------------------------------------------------------------------- S16, S17


class TestIntegrity:
    async def test_a_hash_mismatch_deletes_the_file_and_installs_nothing(
        self, setup: Setup
    ) -> None:
        setup.server.files[URL] = b"X" + DATA[1:]  # same size, different content
        with pytest.raises(DownloadError, match="SHA-256 does not match"):
            await setup.download()
        assert not setup.dest.exists()
        assert not setup.partial.exists()
        assert setup.storage.model_rows() == []
        assert setup.outcomes()[-1] == ("download.failed", "hash_mismatch")

    async def test_an_installed_file_changed_later_is_never_loaded(self, setup: Setup) -> None:
        await setup.download()
        with setup.dest.open("r+b") as handle:
            handle.write(b"Z")
        with pytest.raises(DownloadError, match="has changed"):
            setup.manager.verified_path(ENTRY.id)
        assert ("model.check", "hash_mismatch") in setup.outcomes("model.")

    async def test_an_announced_size_mismatch_is_refused(self, setup: Setup) -> None:
        setup.server.length_override = str(len(DATA) + 1)
        with pytest.raises(DownloadError, match="size does not match"):
            await setup.download()
        assert not setup.dest.exists()

    async def test_a_stream_longer_than_the_catalogue_is_cut_off(self, setup: Setup) -> None:
        setup.server.extra = b"more"
        setup.server.length_override = str(len(DATA))  # lies about the length
        with pytest.raises(DownloadError, match="more than the catalogue size"):
            await setup.download()
        assert not setup.partial.exists()
        assert not setup.dest.exists()

    async def test_an_interrupted_download_keeps_a_verified_partial_and_resumes(
        self, setup: Setup
    ) -> None:
        setup.server.fail_after = 300_000
        with pytest.raises(DownloadError, match="interrupted"):
            await setup.download()
        assert not setup.dest.exists()
        assert setup.partial.stat().st_size == 300_000
        record = json.loads(setup.record.read_text(encoding="utf-8"))
        assert record["received"] == 300_000
        assert record["prefix_sha256"] == hashlib.sha256(DATA[:300_000]).hexdigest()

        await setup.download()
        assert setup.server.requests[-1].headers["range"] == "bytes=300000-"
        assert setup.dest.read_bytes() == DATA

    @pytest.mark.parametrize("damage", ["bytes", "record_id", "record_size", "no_record"])
    async def test_an_unverified_partial_is_deleted_and_the_download_restarts(
        self, setup: Setup, damage: str
    ) -> None:
        setup.server.fail_after = 300_000
        with pytest.raises(DownloadError):
            await setup.download()
        if damage == "bytes":
            with setup.partial.open("r+b") as handle:
                handle.write(b"\x00\x00\x00")
        elif damage == "no_record":
            setup.record.unlink()
        else:
            record = json.loads(setup.record.read_text(encoding="utf-8"))
            record["id" if damage == "record_id" else "received"] = (
                "other-model" if damage == "record_id" else 1
            )
            setup.record.write_text(json.dumps(record), encoding="utf-8")
        await setup.download()
        assert "range" not in setup.server.requests[-1].headers
        assert setup.dest.read_bytes() == DATA

    async def test_a_server_that_ignores_the_range_restarts_cleanly(self, setup: Setup) -> None:
        setup.server.fail_after = 300_000
        with pytest.raises(DownloadError):
            await setup.download()
        setup.server.honour_range = False
        await setup.download()
        assert setup.dest.read_bytes() == DATA

    async def test_an_error_status_installs_nothing(self, setup: Setup) -> None:
        setup.server.files.clear()
        with pytest.raises(DownloadError, match="404"):
            await setup.download()


# ---------------------------------------------------------------------------- S14, S15


class TestPathSafety:
    async def test_a_symlinked_models_folder_is_refused_and_audited(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _symlink(setup.home / "models", elsewhere, directory=True)
        with pytest.raises(DownloadError, match="link or junction"):
            await setup.download()
        assert list(elsewhere.iterdir()) == []
        assert setup.outcomes() == [("download.refused", "reparse_point")]
        assert setup.bridge.asked == []

    async def test_a_symlinked_kind_folder_is_refused(self, setup: Setup, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (setup.home / "models").mkdir()
        _symlink(setup.home / "models" / "llm", elsewhere, directory=True)
        with pytest.raises(DownloadError, match="link or junction"):
            await setup.download()
        assert list(elsewhere.iterdir()) == []

    @pytest.mark.skipif(not WINDOWS, reason="junctions exist only on Windows")
    async def test_a_junction_is_refused(self, setup: Setup, tmp_path: Path) -> None:
        import _winapi  # pyright: ignore[reportMissingModuleSource]

        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _winapi.CreateJunction(str(elsewhere), str(setup.home / "models"))  # type: ignore[attr-defined]
        with pytest.raises(DownloadError, match="link or junction"):
            await setup.download()
        assert list(elsewhere.iterdir()) == []
        assert setup.outcomes() == [("download.refused", "reparse_point")]

    async def test_a_link_at_the_destination_is_never_followed_or_replaced(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("keep me", encoding="utf-8")
        setup.dest.parent.mkdir(parents=True)
        _symlink(setup.dest, victim)
        with pytest.raises(DownloadError, match="will not follow or replace"):
            await setup.download()
        assert victim.read_text(encoding="utf-8") == "keep me"
        assert setup.dest.is_symlink()
        assert setup.outcomes() == [("download.refused", "link_at_destination")]

    async def test_a_link_planted_as_the_partial_file_is_removed_not_followed(
        self, setup: Setup, tmp_path: Path
    ) -> None:
        victim = tmp_path / "victim.txt"
        victim.write_text("keep me", encoding="utf-8")
        setup.dest.parent.mkdir(parents=True)
        _symlink(setup.partial, victim)
        await setup.download()
        assert victim.read_text(encoding="utf-8") == "keep me"
        assert setup.dest.read_bytes() == DATA

    def test_a_models_folder_outside_nova_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(DownloadError, match="not inside"):
            models.check_folder_chain(tmp_path / "x", tmp_path / "NOVA")

    def test_the_destination_never_leaves_the_kind_folder(self, setup: Setup) -> None:
        import dataclasses

        forged = dataclasses.replace(ENTRY, name="../../escape.gguf")  # skips the parser
        with pytest.raises(CatalogueError):
            setup.manager.destination(forged)
