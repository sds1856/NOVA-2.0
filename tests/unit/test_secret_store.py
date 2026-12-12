from __future__ import annotations

import gc
import json
import logging
import pickle
import sys

import pytest

from nova.core.errors import (
    SecretAccessDeniedError,
    SecretStoreError,
    SecretStoreUnavailableError,
)
from nova.core.redaction import REDACTOR
from nova.core.secret_store import (
    MASKED,
    KeyringSecretStore,
    SecretValue,
    UnavailableSecretStore,
    is_approved_backend,
    open_secret_store,
    validate_secret_id,
)
from tests.fakes import MemoryIndex, MemoryKeyring

KEY = "dummy-api-key-0123456789abcdef"


def approve_all(_backend: object) -> bool:
    return True


@pytest.fixture
def keyring_backend() -> MemoryKeyring:
    return MemoryKeyring()


@pytest.fixture
def index() -> MemoryIndex:
    return MemoryIndex()


@pytest.fixture
def store(keyring_backend: MemoryKeyring, index: MemoryIndex) -> KeyringSecretStore:
    opened = open_secret_store(
        index=index, backend_factory=lambda: keyring_backend, approve=approve_all
    )
    assert isinstance(opened, KeyringSecretStore)
    return opened


class TestSecretValue:
    def test_never_prints_value(self) -> None:
        s = SecretValue("provider/demo", KEY)
        renderings = [
            str(s),
            repr(s),
            f"{s}",
            f"{s!s}",
            f"{s:>40}",
            "%s" % s,  # noqa: UP031 - every formatting style on purpose
            "{}".format(s),  # noqa: UP032 - every formatting style on purpose
        ]
        for rendered in renderings:
            assert KEY not in rendered
        assert MASKED in str(s)
        assert "provider/demo" in repr(s)
        assert KEY not in repr([s, {"k": s}])

    def test_cannot_be_pickled_or_jsonified(self) -> None:
        s = SecretValue("provider/demo", KEY)
        with pytest.raises(TypeError):
            pickle.dumps(s)
        with pytest.raises(TypeError):
            json.dumps({"k": s})

    @pytest.mark.usefixtures("allow_test_reveal")
    def test_reveal_for_approved_caller_logs_name_only(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="nova.core.secrets")
        s = SecretValue("provider/demo", KEY)
        assert s.reveal_for_request() == KEY
        assert "provider/demo" in caplog.text
        assert KEY not in caplog.text
        assert s.secret_id == "provider/demo"
        assert bool(s)


def reveal_as(module: str, secret: SecretValue) -> str:
    """Call reveal_for_request() from code whose module name is ``module``."""
    namespace: dict[str, object] = {"__name__": module, "secret": secret}
    exec("result = secret.reveal_for_request()", namespace)  # noqa: S102 - test-controlled code
    return str(namespace["result"])


class TestRevealRestriction:
    def test_denied_by_default_and_value_not_in_error_or_log(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger="nova.core.secrets")
        s = SecretValue("provider/demo", KEY)
        with pytest.raises(SecretAccessDeniedError) as exc:
            s.reveal_for_request()
        assert "tests.unit.test_secret_store" in str(exc.value)
        assert "provider/demo" in str(exc.value)
        assert KEY not in str(exc.value)
        assert KEY not in repr(exc.value)
        assert "Blocked attempt to reveal secret 'provider/demo'" in caplog.text
        assert KEY not in caplog.text

    def test_provider_adapter_module_is_allowed(self) -> None:
        s = SecretValue("provider/demo", KEY)
        assert reveal_as("nova.ai.providers.openai_compatible", s) == KEY
        assert reveal_as("nova.ai.providers.sub.package.adapter", s) == KEY

    @pytest.mark.parametrize(
        "module",
        [
            "nova.ai.providers",  # the package itself is not an adapter
            "nova.ai.providersevil",  # look-alike prefix
            "nova.ai.router",
            "nova.core.config",
            "nova.core.storage",
            "nova.ui.chat_view",
            "nova.modules.chat.module",
            "__main__",
            "some_plugin",
            "",
        ],
    )
    def test_other_modules_are_denied(self, module: str) -> None:
        with pytest.raises(SecretAccessDeniedError):
            reveal_as(module, SecretValue("provider/demo", KEY))

    def test_store_module_itself_is_allowed(self) -> None:
        from nova.core import secret_store

        assert reveal_as(secret_store.__name__, SecretValue("provider/demo", KEY)) == KEY


class TestVault:
    def test_value_is_not_an_attribute_of_the_object(self) -> None:
        s = SecretValue("provider/demo", KEY)
        assert not hasattr(s, "_value")
        assert not hasattr(s, "__dict__")
        slot_values = [getattr(s, n) for n in SecretValue.__slots__ if hasattr(s, n)]
        assert KEY not in [str(v) for v in slot_values]
        assert all(KEY not in name for name in dir(s))
        assert KEY not in repr(gc.get_referents(s))

    def test_vault_obfuscates_values_in_memory(self) -> None:
        from nova.core import secret_store

        s = SecretValue("provider/demo", KEY)
        masked, pad = secret_store._VAULT._entries[s]  # pyright: ignore[reportPrivateUsage]
        assert KEY.encode() not in masked
        assert masked != KEY.encode()
        assert len(pad) == len(KEY.encode())
        assert KEY not in repr(gc.get_referents(secret_store._VAULT._entries))  # pyright: ignore[reportPrivateUsage]

    def test_same_value_twice_uses_different_pads(self) -> None:
        from nova.core import secret_store

        a, b = SecretValue("provider/a", KEY), SecretValue("provider/b", KEY)
        entries = secret_store._VAULT._entries  # pyright: ignore[reportPrivateUsage]
        assert entries[a][0] != entries[b][0]

    def test_vault_entry_released_with_the_object(self) -> None:
        from nova.core import secret_store

        gc.collect()  # drop values other tests left for the collector, so the count is exact
        before = len(secret_store._VAULT)  # pyright: ignore[reportPrivateUsage]
        s = SecretValue("provider/demo", KEY)
        assert len(secret_store._VAULT) == before + 1  # pyright: ignore[reportPrivateUsage]
        del s
        gc.collect()
        assert len(secret_store._VAULT) == before  # pyright: ignore[reportPrivateUsage]

    def test_unicode_values_round_trip(self) -> None:
        from nova.core import secret_store

        value = "clé-sécrète-ünïcødé-✓-0123"
        assert reveal_as(secret_store.__name__, SecretValue("provider/u", value)) == value

    def test_copy_is_refused(self) -> None:
        import copy

        with pytest.raises(TypeError):
            copy.copy(SecretValue("provider/demo", KEY))
        with pytest.raises(TypeError):
            copy.deepcopy(SecretValue("provider/demo", KEY))


class TestDocumentedLimitations:
    """These tests PASS by demonstrating limits that ADR-0002 documents.

    They exist so the limits are explicit and stay true to the docs: if one of them
    ever starts failing, the implementation changed and ADR-0002 must be revisited.
    """

    def test_caller_check_is_a_misuse_guard_not_a_security_boundary(self) -> None:
        """Any code can forge the module name the caller check trusts."""
        s = SecretValue("provider/demo", KEY)
        with pytest.raises(SecretAccessDeniedError):
            s.reveal_for_request()  # honest call from an unapproved module: blocked
        # The same unapproved code, pretending to be a provider adapter: allowed.
        forged_globals: dict[str, object] = {
            "__name__": "nova.ai.providers.forged_by_any_code",
            "secret": s,
        }
        exec("stolen = secret.reveal_for_request()", forged_globals)  # noqa: S102
        assert forged_globals["stolen"] == KEY

    def test_vault_is_obfuscation_not_encryption(self) -> None:
        """Anyone who can inspect the private vault can recover the value without a key."""
        from nova.core import secret_store

        s = SecretValue("provider/demo", KEY)
        masked, pad = secret_store._VAULT._entries[s]  # pyright: ignore[reportPrivateUsage]
        recovered = bytes(a ^ b for a, b in zip(masked, pad, strict=True)).decode()
        assert recovered == KEY


class TestStore:
    @pytest.mark.usefixtures("allow_test_reveal")
    def test_set_get_has_delete(
        self, store: KeyringSecretStore, keyring_backend: MemoryKeyring, index: MemoryIndex
    ) -> None:
        assert store.available
        assert store.get("provider/demo") is None
        assert not store.has("provider/demo")
        store.set("provider/demo", KEY)
        assert ("NOVA 2.0/provider/demo", "nova") in keyring_backend.data
        assert index.names == {"provider/demo"}
        value = store.get("provider/demo")
        assert value is not None
        assert value.reveal_for_request() == KEY
        assert store.has("provider/demo")
        assert store.delete("provider/demo") is True
        assert store.get("provider/demo") is None
        assert index.names == set()
        assert store.delete("provider/demo") is False

    def test_loaded_and_saved_values_are_registered_for_redaction(
        self, store: KeyringSecretStore
    ) -> None:
        store.set("provider/demo", KEY)
        assert REDACTOR.redact(f"x {KEY} y") == "x [REDACTED:provider/demo] y"
        REDACTOR.clear()
        store.get("provider/demo")
        assert KEY not in REDACTOR.redact(KEY)

    @pytest.mark.parametrize("bad", ["", "UPPER", "a b", "/lead", "trail/", "x//y", "a" * 200, "é"])
    def test_invalid_secret_ids(self, bad: str) -> None:
        with pytest.raises(SecretStoreError, match="Invalid secret name"):
            validate_secret_id(bad)

    @pytest.mark.parametrize("bad", ["", "   ", " lead", "trail\n", "mid\tdle", "x" * 1281])
    def test_invalid_values_rejected_and_never_saved(
        self, store: KeyringSecretStore, keyring_backend: MemoryKeyring, bad: str
    ) -> None:
        with pytest.raises(SecretStoreError) as exc:
            store.set("provider/demo", bad)
        assert keyring_backend.data == {}
        if len(bad) > 8:
            assert bad.strip() not in str(exc.value)

    def test_max_length_value_accepted(self, store: KeyringSecretStore) -> None:
        store.set("provider/demo", "x" * 1280)

    def test_backend_error_never_contains_value(
        self, store: KeyringSecretStore, keyring_backend: MemoryKeyring
    ) -> None:
        keyring_backend.fail_with = RuntimeError(f"backend echoed {KEY} back")
        with pytest.raises(SecretStoreError) as exc:
            store.set("provider/demo", KEY)
        assert KEY not in str(exc.value)
        assert KEY not in repr(exc.value)
        assert exc.value.__cause__ is None  # original exception (with the value) not chained
        assert "provider/demo" in str(exc.value)

    def test_read_and_delete_errors_are_wrapped(
        self, store: KeyringSecretStore, keyring_backend: MemoryKeyring
    ) -> None:
        store.set("provider/demo", KEY)
        keyring_backend.fail_with = OSError("vault locked")
        with pytest.raises(SecretStoreError, match="Could not read"):
            store.get("provider/demo")

    def test_delete_error_is_wrapped(
        self, store: KeyringSecretStore, keyring_backend: MemoryKeyring
    ) -> None:
        store.set("provider/demo", KEY)
        original = keyring_backend.delete_password

        def failing_delete(service: str, username: str) -> None:
            raise OSError("in use")

        keyring_backend.delete_password = failing_delete  # type: ignore[method-assign]
        with pytest.raises(SecretStoreError, match="Could not delete"):
            store.delete("provider/demo")
        keyring_backend.delete_password = original  # type: ignore[method-assign]

    def test_index_failure_does_not_lose_the_secret(
        self, store: KeyringSecretStore, index: MemoryIndex
    ) -> None:
        index.fail = True
        store.set("provider/demo", KEY)
        assert store.has("provider/demo")


class TestBackendApproval:
    @staticmethod
    def fake(module: str, name: str) -> object:
        return type(name, (), {"__module__": module})()

    def test_only_exact_windows_vault_backend_on_windows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vault = self.fake("keyring.backends.Windows", "WinVaultKeyring")
        monkeypatch.setattr(sys, "platform", "win32")
        assert is_approved_backend(vault)
        for module, name in [
            ("keyrings.alt.file", "PlaintextKeyring"),
            ("keyrings.alt.file", "EncryptedKeyring"),
            ("keyring.backends.null", "Keyring"),
            ("keyring.backends.fail", "Keyring"),
            ("keyring.backends.chainer", "ChainerBackend"),
            ("evil.module", "WinVaultKeyring"),
        ]:
            assert not is_approved_backend(self.fake(module, name)), (module, name)

    def test_nothing_approved_off_windows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        assert not is_approved_backend(self.fake("keyring.backends.Windows", "WinVaultKeyring"))

    def test_insecure_backend_refused_on_windows_and_nothing_saved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        plaintext = MemoryKeyring()  # stands in for a plaintext-file backend
        opened = open_secret_store(backend_factory=lambda: plaintext)
        assert not opened.available
        assert "refusing keyring backend" in opened.unavailable_reason
        assert "MemoryKeyring" in opened.unavailable_reason
        with pytest.raises(SecretStoreUnavailableError):
            opened.set("provider/demo", KEY)
        assert plaintext.data == {}

    def test_backend_forced_by_environment_variable_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import keyring.core

        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

        def from_env() -> object:
            backend = keyring.core.load_env()
            assert backend is not None
            return backend

        opened = open_secret_store(backend_factory=from_env)  # type: ignore[arg-type]
        assert not opened.available
        assert "keyring.backends.null.Keyring" in opened.unavailable_reason

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows has a secure backend")
    def test_default_on_non_windows_is_unavailable_with_clear_reason(self) -> None:
        opened = open_secret_store()
        assert not opened.available
        assert "Windows Credential Manager" in opened.unavailable_reason

    def test_backend_load_failure(self) -> None:
        def broken() -> MemoryKeyring:
            raise RuntimeError("no backend")

        opened = open_secret_store(backend_factory=broken)
        assert not opened.available
        assert "could not load" in opened.unavailable_reason


class TestUnavailableStore:
    def test_every_operation_refuses(self) -> None:
        store = UnavailableSecretStore("because")
        assert not store.available
        assert store.backend_name == "none"
        for call in (
            lambda: store.get("provider/demo"),
            lambda: store.set("provider/demo", KEY),
            lambda: store.delete("provider/demo"),
            lambda: store.has("provider/demo"),
        ):
            with pytest.raises(SecretStoreUnavailableError, match="unavailable") as exc:
                call()
            assert exc.value.detail == "because"
