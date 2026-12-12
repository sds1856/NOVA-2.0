"""Real Windows Credential Manager round trip. Runs on Windows (CI) only."""

from __future__ import annotations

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
