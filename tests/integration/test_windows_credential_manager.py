"""Real Windows Credential Manager round trip. Runs on Windows (CI) only."""

from __future__ import annotations

import contextlib
import sys
import uuid

import pytest

from nova.core.secret_store import APPROVED_BACKEND, KeyringSecretStore, open_secret_store
from tests.fakes import MemoryIndex

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform != "win32", reason="needs Windows Credential Manager"),
]


@pytest.mark.usefixtures("allow_test_reveal")
def test_real_credential_manager_round_trip() -> None:
    index = MemoryIndex()
    store = open_secret_store(index=index)
    assert store.available, store.unavailable_reason
    assert isinstance(store, KeyringSecretStore)
    assert store.backend_name == APPROVED_BACKEND

    secret_id = f"test/nova-ci-{uuid.uuid4().hex[:12]}"
    value = f"dummy-ci-value-{uuid.uuid4().hex}"
    try:
        assert store.get(secret_id) is None
        store.set(secret_id, value)
        loaded = store.get(secret_id)
        assert loaded is not None
        assert loaded.reveal_for_request() == value
        assert index.names == {secret_id}
    finally:
        store.delete(secret_id)
    assert store.get(secret_id) is None
    assert index.names == set()


def test_local_machine_persistence_is_set() -> None:
    import keyring

    store = open_secret_store()
    assert store.available
    backend = keyring.get_keyring()
    from win32ctypes.pywin32 import win32cred  # type: ignore[import-not-found]

    assert backend.persist == win32cred.CRED_PERSIST_LOCAL_MACHINE  # type: ignore[attr-defined]


def test_real_credential_manager_signing(monkeypatch: pytest.MonkeyPatch) -> None:
    """sign/verify and markers on the real backend, under a unique test-only service name.

    The prefix is changed so this never creates, reads or replaces the integrity key or
    markers of a real NOVA installation on the PC running the tests.
    """
    import keyring

    import nova.core.secret_store as module
    from nova.core.integrity import (
        MARKER_AUDIT_HEAD,
        PURPOSE_AUDIT_CHAIN,
        PURPOSE_CONSENT_GRANT,
        marker_name,
    )

    prefix = f"NOVA 2.0 test {uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(module, "SERVICE_PREFIX", prefix)
    store = open_secret_store()
    assert store.available, store.unavailable_reason
    backend = keyring.get_keyring()
    head = marker_name(MARKER_AUDIT_HEAD, uuid.uuid4().hex)
    try:
        signature = store.sign(PURPOSE_CONSENT_GRANT, b"ci data")
        assert store.verify(PURPOSE_CONSENT_GRANT, b"ci data", signature)
        assert not store.verify(PURPOSE_AUDIT_CHAIN, b"ci data", signature)
        store.write_marker(head, "1:abcd")
        assert store.read_marker(head) == "1:abcd"
    finally:
        for name in ("nova/integrity-key", f"nova/marker/{head}"):
            with contextlib.suppress(Exception):  # already absent
                backend.delete_password(f"{prefix}/{name}", "nova")
    assert not store.verify(PURPOSE_CONSENT_GRANT, b"ci data", signature)
