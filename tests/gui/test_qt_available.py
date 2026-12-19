"""Reports whether the Qt tests in this folder run (see conftest)."""

from __future__ import annotations

import pytest

from tests.gui.conftest import QT_PROBLEM, REQUIRE_GUI


def test_qt_is_usable() -> None:
    if QT_PROBLEM is None:
        return
    if REQUIRE_GUI:
        pytest.fail(f"NOVA_REQUIRE_GUI=1 but {QT_PROBLEM}")
    pytest.skip(f"desktop UI tests skipped: {QT_PROBLEM}")
