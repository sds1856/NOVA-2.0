"""Integrity signing inside the secret store (ADR-0010 section 3a; plan tests S8-S10).

The in-memory keyring stands in for Windows Credential Manager; the real backend is
covered by the Windows CI integration test.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import pickle

import pytest

from nova.core.errors import SecretStoreError, SecretStoreUnavailableError
from nova.core.integrity import (
    MARKER_AUDIT_HEAD,
    MARKER_CONSENT_EPOCH,
    PURPOSE_AUDIT_CHAIN,
    PURPOSE_CONSENT_EPOCH,
    PURPOSE_CONSENT_GRANT,
    SIGNING_PURPOSES,
    Signer,
    marker_name,
    signing_message,
)
from nova.core.secret_store import (
    SERVICE_PREFIX,
    KeyringSecretStore,
    UnavailableSecretStore,
    open_secret_store,
)
from tests.fakes import MemoryKeyring

# A known key injected into the fake Credential Manager, so tests can search for it.
KNOWN_KEY_HEX = "5a" * 16 + "c3" * 16
KNOWN_KEY = bytes.fromhex(KNOWN_KEY_HEX)
KEY_SERVICE = (f"{SERVICE_PREFIX}/nova/integrity-key", "nova")
INSTANCE = "0b6f6c7e-3a1d-4c55-9a51-1f0e2d3c4b5a"
EPOCH = marker_name(MARKER_CONSENT_EPOCH, INSTANCE)
HEAD = marker_name(MARKER_AUDIT_HEAD, INSTANCE)
DATA = b"grant|filesystem.read|C:/Users/me/Documents|until_revoked|epoch=3"


@pytest.fixture
def backend() -> MemoryKeyring:
    return MemoryKeyring()


@pytest.fixture
def store(backend: MemoryKeyring) -> KeyringSecretStore:
    opened = open_secret_store(backend_factory=lambda: backend, approve=lambda _b: True)
    assert isinstance(opened, KeyringSecretStore)
    return opened


@pytest.fixture
def known_key(backend: MemoryKeyring) -> None:
    backend.data[KEY_SERVICE] = KNOWN_KEY_HEX


def test_stores_match_the_signer_contract(store: KeyringSecretStore) -> None:
    signers: list[Signer] = [store, UnavailableSecretStore("test")]
    assert [s.available for s in signers] == [True, False]


class TestSignVerify:
    def test_round_trip_for_every_purpose(self, store: KeyringSecretStore) -> None:
        for purpose in sorted(SIGNING_PURPOSES):
            signature = store.sign(purpose, DATA)
            assert len(signature) == 32
            assert store.verify(purpose, DATA, signature)

    def test_signature_is_hmac_sha256_of_the_separated_message(
        self, store: KeyringSecretStore, known_key: None
    ) -> None:
        expected = hmac.new(
            KNOWN_KEY, signing_message(PURPOSE_CONSENT_GRANT, DATA), hashlib.sha256
        ).digest()
        assert store.sign(PURPOSE_CONSENT_GRANT, DATA) == expected

    def test_a_signature_for_one_purpose_fails_for_every_other(
        self, store: KeyringSecretStore
    ) -> None:
        for made_for in SIGNING_PURPOSES:
            signature = store.sign(made_for, DATA)
            for other in SIGNING_PURPOSES - {made_for}:
                assert not store.verify(other, DATA, signature), (made_for, other)

    def test_changed_data_or_signature_fails(self, store: KeyringSecretStore) -> None:
        signature = store.sign(PURPOSE_AUDIT_CHAIN, DATA)
        assert not store.verify(PURPOSE_AUDIT_CHAIN, DATA + b"x", signature)
        flipped = bytes([signature[0] ^ 1]) + signature[1:]
        assert not store.verify(PURPOSE_AUDIT_CHAIN, DATA, flipped)
        assert not store.verify(PURPOSE_AUDIT_CHAIN, DATA, signature[:-1])
        assert not store.verify(PURPOSE_AUDIT_CHAIN, DATA, b"")

    @pytest.mark.parametrize("purpose", ["", "consent.grant", "consent.grant.v2", "x", "AUDIT"])
    def test_unknown_purpose_is_refused(self, store: KeyringSecretStore, purpose: str) -> None:
        with pytest.raises(ValueError, match="unknown signing purpose"):
            store.sign(purpose, DATA)
        with pytest.raises(ValueError, match="unknown signing purpose"):
            store.verify(purpose, DATA, b"\0" * 32)

    def test_message_boundaries_are_unambiguous(self) -> None:
        # Moving bytes between purpose and data must change the message.
        a = signing_message("consent.grant.v1", b"Xdata")
        b = signing_message("consent.grant.v1X", b"data")
        assert a != b

    def test_comparison_is_constant_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import nova.core.secret_store as module

        calls: list[int] = []
        real = hmac.compare_digest

        def spy(a: bytes, b: bytes) -> bool:
            calls.append(1)
            return real(a, b)

        monkeypatch.setattr(module.hmac, "compare_digest", spy)
        backend = MemoryKeyring()
        opened = open_secret_store(backend_factory=lambda: backend, approve=lambda _b: True)
        opened.verify(PURPOSE_CONSENT_EPOCH, DATA, opened.sign(PURPOSE_CONSENT_EPOCH, DATA))
        assert calls == [1]

    def test_key_is_created_once_and_kept(
        self, store: KeyringSecretStore, backend: MemoryKeyring
    ) -> None:
        assert KEY_SERVICE not in backend.data
        first = store.sign(PURPOSE_CONSENT_GRANT, DATA)
        saved = backend.data[KEY_SERVICE]
        assert len(bytes.fromhex(saved)) == 32
        assert store.sign(PURPOSE_CONSENT_GRANT, DATA) == first
        assert backend.data[KEY_SERVICE] == saved

    def test_verify_never_creates_a_key(
        self, store: KeyringSecretStore, backend: MemoryKeyring
    ) -> None:
        assert not store.verify(PURPOSE_CONSENT_GRANT, DATA, b"\0" * 32)
        assert KEY_SERVICE not in backend.data


class TestFailClosed:
    def test_unavailable_store_cannot_sign_and_verifies_nothing(self) -> None:
        store = UnavailableSecretStore("not on this OS")
        with pytest.raises(SecretStoreUnavailableError):
            store.sign(PURPOSE_CONSENT_GRANT, DATA)
        assert store.verify(PURPOSE_CONSENT_GRANT, DATA, b"\0" * 32) is False
        with pytest.raises(SecretStoreUnavailableError):
            store.read_marker(EPOCH)
        with pytest.raises(SecretStoreUnavailableError):
            store.write_marker(EPOCH, "1")

    def test_deleted_key_invalidates_every_signature(
        self, store: KeyringSecretStore, backend: MemoryKeyring
    ) -> None:
        signature = store.sign(PURPOSE_CONSENT_GRANT, DATA)
        del backend.data[KEY_SERVICE]
        assert not store.verify(PURPOSE_CONSENT_GRANT, DATA, signature)

    def test_replaced_key_invalidates_every_signature(
        self, store: KeyringSecretStore, backend: MemoryKeyring
    ) -> None:
        signature = store.sign(PURPOSE_CONSENT_GRANT, DATA)
        backend.data[KEY_SERVICE] = "00" * 32
        assert not store.verify(PURPOSE_CONSENT_GRANT, DATA, signature)

    def test_backend_failure_verifies_nothing_and_cannot_sign(
        self, store: KeyringSecretStore, backend: MemoryKeyring
    ) -> None:
        signature = store.sign(PURPOSE_CONSENT_GRANT, DATA)
        backend.fail_with = RuntimeError("Credential Manager is not responding")
        assert not store.verify(PURPOSE_CONSENT_GRANT, DATA, signature)
        with pytest.raises(SecretStoreError):
            store.sign(PURPOSE_CONSENT_GRANT, DATA)

    @pytest.mark.parametrize("damaged", ["", "zz" * 32, "ab" * 31, "AB" * 32, "ab" * 33])
    def test_damaged_key_fails_closed(
        self, store: KeyringSecretStore, backend: MemoryKeyring, damaged: str
    ) -> None:
        backend.data[KEY_SERVICE] = damaged
        assert not store.verify(PURPOSE_CONSENT_GRANT, DATA, b"\0" * 32)
        with pytest.raises(SecretStoreError, match="damaged"):
            store.sign(PURPOSE_CONSENT_GRANT, DATA)


class TestKeyNeverExposed:
    """S10 (store part): a known key is found in none of the store's outputs."""

    def test_not_in_return_values_repr_or_attributes(
        self, store: KeyringSecretStore, known_key: None
    ) -> None:
        signature = store.sign(PURPOSE_CONSENT_GRANT, DATA)
        outputs = [
            signature.hex(),
            repr(signature),
            repr(store),
            str(store),
            repr(vars(store)),
            store.backend_name,
            store.unavailable_reason,
            repr(store.verify(PURPOSE_CONSENT_GRANT, DATA, signature)),
        ]
        for text in outputs:
            assert KNOWN_KEY_HEX not in text
            assert KNOWN_KEY_HEX.upper() not in text
        assert KNOWN_KEY not in signature

    def test_not_in_logs(
        self, store: KeyringSecretStore, backend: MemoryKeyring, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        signature = store.sign(PURPOSE_CONSENT_GRANT, DATA)  # creates a key, logs it
        created = backend.data[KEY_SERVICE]
        store.verify(PURPOSE_CONSENT_GRANT, DATA, signature)
        backend.fail_with = RuntimeError(f"backend echoed {created}")
        store.verify(PURPOSE_CONSENT_GRANT, DATA, signature)
        assert caplog.records
        assert created not in caplog.text

    def test_not_in_errors(self, store: KeyringSecretStore, backend: MemoryKeyring) -> None:
        store.sign(PURPOSE_CONSENT_GRANT, DATA)
        created = backend.data[KEY_SERVICE]
        backend.fail_with = RuntimeError(f"backend echoed {created}")
        with pytest.raises(SecretStoreError) as info:
            store.sign(PURPOSE_CONSENT_GRANT, DATA)
        assert created not in str(info.value)
        assert created not in repr(info.value)
        assert created not in info.value.detail

    @pytest.mark.parametrize("name", ["nova/integrity-key", "nova/marker/consent.epoch", "nova/x"])
    def test_reserved_entries_are_unreachable_through_the_public_api(
        self, store: KeyringSecretStore, known_key: None, name: str
    ) -> None:
        for call in (store.get, store.has, store.delete):
            with pytest.raises(SecretStoreError, match="reserved"):
                call(name)
        with pytest.raises(SecretStoreError, match="reserved"):
            store.set(name, "a-replacement-value")

    def test_store_cannot_be_pickled(self, store: KeyringSecretStore, known_key: None) -> None:
        store.sign(PURPOSE_CONSENT_GRANT, DATA)
        with pytest.raises(TypeError, match="cannot be pickled"):
            pickle.dumps(store)
        assert repr(store) == f"KeyringSecretStore(backend={store.backend_name!r})"


class TestMarkers:
    def test_round_trip(self, store: KeyringSecretStore) -> None:
        assert store.read_marker(EPOCH) is None
        store.write_marker(EPOCH, "7:abcdef")
        store.write_marker(HEAD, "42:00ff")
        assert store.read_marker(EPOCH) == "7:abcdef"
        assert store.read_marker(HEAD) == "42:00ff"

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "consent",
            "nova/integrity-key",
            "../x",
            "audit.head",
            "audit.head@",
            "audit.head@../x",
        ],
    )
    def test_unknown_marker_is_refused(self, store: KeyringSecretStore, name: str) -> None:
        with pytest.raises(ValueError, match="unknown integrity marker"):
            store.read_marker(name)
        with pytest.raises(ValueError, match="unknown integrity marker"):
            store.write_marker(name, "1")

    @pytest.mark.parametrize("value", ["", "a b", "x" * 257, "é", "1\n2"])
    def test_marker_values_are_short_ascii(self, store: KeyringSecretStore, value: str) -> None:
        with pytest.raises(ValueError, match="short ASCII"):
            store.write_marker(HEAD, value)

    def test_backend_failure_is_reported(
        self, store: KeyringSecretStore, backend: MemoryKeyring
    ) -> None:
        backend.fail_with = RuntimeError("busy")
        with pytest.raises(SecretStoreError):
            store.read_marker(HEAD)
        with pytest.raises(SecretStoreError):
            store.write_marker(HEAD, "1:ab")


def test_markers_of_two_installations_are_separate(store: KeyringSecretStore) -> None:
    other = marker_name(MARKER_AUDIT_HEAD, "9c1d2e3f-0000-4000-8000-000000000001")
    store.write_marker(HEAD, "5:aa")
    store.write_marker(other, "1:bb")
    assert (store.read_marker(HEAD), store.read_marker(other)) == ("5:aa", "1:bb")
