"""The built wheel carries everything the desktop window needs: the bundled fonts, every
SVG icon and their licence files, and the ``nova`` command (M4.9).

The wheel is built with ``uv build`` (the project's own build backend), then unpacked,
and NOVA's resources are loaded from the unpacked copy, not from the source tree, so
this proves an installed NOVA finds its assets.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from nova.ui.resources import ICON_NAMES

REPO = Path(__file__).resolve().parents[2]
ASSETS = REPO / "src" / "nova" / "ui" / "assets"
LICENCE_FILES = {
    "nova/ui/assets/NOTICES.md",
    "nova/ui/assets/fonts/OFL.txt",
    "nova/ui/assets/icons/lucide/LICENSE",
}

LOAD_FROM_WHEEL = """
import sys
from pathlib import Path
from PySide6.QtWidgets import QApplication
app = QApplication(["nova-wheel-check", "-platform", "offscreen"])
import nova
from nova.ui import resources
assert Path(nova.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve()), nova.__file__
fonts = resources.load_fonts()
assert "Space Grotesk" in fonts.families and not fonts.failed, fonts
for name in sorted(resources.ICON_NAMES):
    assert not resources.icon(name, "#FFFFFF").pixmap(24, 24).isNull(), name
assert not resources.app_icon().pixmap(32, 32).isNull()
print("loaded", len(resources.ICON_NAMES), "icons and", fonts.families)
"""


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed here (CI and development always have it)")
    out = tmp_path_factory.mktemp("dist")
    result = subprocess.run(  # noqa: S603 - fixed arguments
        [uv, "build", "--wheel", "--out-dir", str(out), str(REPO)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    (built,) = out.glob("nova-*.whl")
    return built


def test_every_asset_file_is_in_the_wheel(wheel: Path) -> None:
    names = set(zipfile.ZipFile(wheel).namelist())
    expected = {
        "nova/ui/assets/" + path.relative_to(ASSETS).as_posix()
        for path in ASSETS.rglob("*")
        if path.is_file()
    }
    assert expected <= names, sorted(expected - names)
    assert names >= LICENCE_FILES
    fonts = {n for n in names if n.endswith(".ttf")}
    assert fonts == {
        "nova/ui/assets/fonts/SpaceGrotesk-Medium.ttf",
        "nova/ui/assets/fonts/SpaceGrotesk-Bold.ttf",
    }


def test_the_model_catalogue_is_in_the_wheel(wheel: Path) -> None:
    """NOVA reads it at run time: without it no download could ever be offered."""
    assert "nova/platform/catalogue.toml" in set(zipfile.ZipFile(wheel).namelist())


def test_the_wheel_holds_no_tests_caches_or_local_data(wheel: Path) -> None:
    for name in zipfile.ZipFile(wheel).namelist():
        assert not name.startswith("tests/"), name
        assert "__pycache__" not in name, name
        assert not name.endswith(".pyc"), name
        assert not name.endswith((".db", ".sqlite", ".log", ".env")), name
        # The reviewed download catalogue is the one TOML file NOVA ships (ADR-0014);
        # a config.toml or any other one would be local data.
        assert not name.endswith(".toml") or name == "nova/platform/catalogue.toml", name


def test_the_wheel_installs_the_nova_command(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        entry = next(n for n in archive.namelist() if n.endswith("entry_points.txt"))
        text = archive.read(entry).decode()
    assert "nova = nova.app:main" in text


def test_an_unpacked_wheel_loads_its_fonts_and_icons(wheel: Path, tmp_path: Path) -> None:
    target = tmp_path / "site"
    zipfile.ZipFile(wheel).extractall(target)
    env = {**os.environ, "PYTHONPATH": str(target), "QT_QPA_PLATFORM": "offscreen"}
    result = subprocess.run(  # noqa: S603 - our own interpreter, a fixed script
        [sys.executable, "-c", LOAD_FROM_WHEEL, str(target)],
        cwd=tmp_path,  # not the repository: nothing may come from the source tree
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"loaded {len(ICON_NAMES)} icons" in result.stdout
