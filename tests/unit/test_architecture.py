"""Architecture and security rules, enforced by scanning the source code."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "nova"
CORE = SRC / "core"

# The only places allowed to read a secret's real value.
REVEAL_ALLOWED = (
    SRC / "core" / "secret_store.py",
    SRC / "ai" / "providers",  # provider adapters (from M6) build auth headers
)
PROVIDER_NAMES = re.compile(
    r"(?i)\b(ollama|openai|groq|gemini|openrouter|anthropic|claude|mistral|cerebras|llama"
    r"|huggingface|cohere)\b"
)
FORBIDDEN_CORE_IMPORTS = ("nova.ai", "nova.ui", "nova.modules", "PySide6")


TESTS = SRC.parents[1] / "tests"

# Internals of the secret store that nothing else may touch, by attribute, name, import
# or string (getattr/setattr/object.__getattribute__ tricks).
SECRET_INTERNALS = frozenset(
    {"_value", "_VAULT", "_SecretVault", "_is_approved_caller", "REVEAL_APPROVED_PREFIXES"}
)
SECRET_STORE_MODULE = "nova.core.secret_store"
# Files allowed to touch those internals: the implementation itself, its own unit tests
# (which inspect the vault), the test fixture that widens the allowlist, and this file.
SECRET_INTERNALS_ALLOWED = (
    SRC / "core" / "secret_store.py",
    TESTS / "unit" / "test_secret_store.py",
    TESTS / "conftest.py",
    TESTS / "unit" / "test_architecture.py",
)


def find_secret_internal_access(source: str) -> list[str]:
    """Return every place the source touches secret-store internals."""
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Attribute) and node.attr in SECRET_INTERNALS:
            findings.append(f"line {line}: attribute .{node.attr}")
        elif isinstance(node, ast.Name) and node.id in SECRET_INTERNALS:
            findings.append(f"line {line}: name {node.id}")
        elif isinstance(node, ast.ImportFrom) and node.module == SECRET_STORE_MODULE:
            for alias in node.names:
                if alias.name.startswith("_") or alias.name in SECRET_INTERNALS:
                    findings.append(f"line {line}: import {alias.name}")
        elif isinstance(node, ast.Constant) and node.value in SECRET_INTERNALS:
            findings.append(f"line {line}: string {node.value!r}")
    return findings


def python_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_core_imports_no_ai_ui_modules_or_qt() -> None:
    offenders = {
        f"{path.relative_to(SRC)} imports {mod}"
        for path in python_files(CORE)
        for mod in imported_modules(path)
        if mod.startswith(FORBIDDEN_CORE_IMPORTS)
    }
    assert not offenders


def test_no_provider_names_in_core() -> None:
    offenders = [
        f"{path.relative_to(SRC)}:{n}: {line.strip()}"
        for path in python_files(CORE)
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if PROVIDER_NAMES.search(line)
    ]
    assert not offenders


def test_reveal_for_request_only_in_approved_places() -> None:
    offenders: list[str] = []
    for path in python_files(SRC):
        if any(path == allowed or allowed in path.parents for allowed in REVEAL_ALLOWED):
            continue
        if "reveal_for_request" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(SRC)))
    assert not offenders, f"secret values revealed outside approved modules: {offenders}"


def test_no_secret_internals_accessed_outside_secret_store() -> None:
    offenders: list[str] = []
    for path in python_files(SRC) + python_files(TESTS):
        if path in SECRET_INTERNALS_ALLOWED:
            continue
        for finding in find_secret_internal_access(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(SRC.parents[1])} {finding}")
    assert not offenders, f"secret-store internals accessed: {offenders}"


@pytest.mark.parametrize(
    "snippet",
    [
        "secret._value",
        "x = value._value.upper()",
        "getattr(secret, '_value')",
        "object.__getattribute__(secret, '_value')",
        "from nova.core.secret_store import _VAULT",
        "from nova.core.secret_store import _SecretVault as V",
        "from nova.core import secret_store\nsecret_store._VAULT.get(s)",
        "import nova.core.secret_store as ss\nss._VAULT._entries",
        "secret_store.REVEAL_APPROVED_PREFIXES = ('',)",
        "setattr(secret_store, 'REVEAL_APPROVED_PREFIXES', ('nova.',))",
        "from nova.core.secret_store import REVEAL_APPROVED_PREFIXES",
        "secret_store._is_approved_caller('x')",
    ],
)
def test_internal_access_detector_flags(snippet: str) -> None:
    assert find_secret_internal_access(snippet)


@pytest.mark.parametrize(
    "snippet",
    [
        "from nova.core.secret_store import SecretValue, open_secret_store",
        "value = store.get('provider/demo')",
        "self.value = 1\nself._values = []\nvalue_json = '{}'",
        "print(secret.secret_id)",
    ],
)
def test_internal_access_detector_allows_public_api(snippet: str) -> None:
    assert find_secret_internal_access(snippet) == []


def test_no_secret_sources_in_config_or_env() -> None:
    """Secrets must never be read from environment variables or config files."""
    text = (CORE / "secret_store.py").read_text(encoding="utf-8")
    assert "os.environ" not in text
    assert "getenv" not in text
    assert "tomllib" not in text


def test_no_paid_or_local_llm_dependencies() -> None:
    pyproject = (SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8").lower()
    for name in ("ollama", "llama-cpp", "llama_cpp", "openai", "anthropic", "google-genai"):
        assert name not in pyproject, name


# ============================================================================ M3 kernel rules

MODULES_DIR = SRC / "modules"
BUILTIN_LIST = MODULES_DIR / "builtin.py"
# The public kernel API: the only NOVA imports a module may use.
MODULE_API = (
    "nova.core.module",
    "nova.core.events",
    "nova.core.registry",
    "nova.core.permissions",
    "nova.core.errors",
)
MODULE_FORBIDDEN = (
    "keyring",
    "sqlite3",
    "subprocess",
    "ctypes",
    "socket",
    "nova.core.storage",
    "nova.core.secret_store",
    "nova.ai",
    "nova.ui",
)
DYNAMIC_CALLS = frozenset(
    {
        "import_module",
        "__import__",
        "entry_points",
        "spec_from_file_location",
        "module_from_spec",
        "load_module",
        "iter_modules",
        "walk_packages",
        "exec",
        "eval",
        "compile",
        "run_path",
        "run_module",
    }
)
BUILTIN_DYNAMIC = frozenset({"exec", "eval", "compile", "__import__"})
DYNAMIC_MODULES = ("pkgutil", "importlib.util", "importlib.machinery", "runpy", "zipimport")
TASK_CREATION = frozenset({"create_task", "ensure_future"})
TASK_CREATION_ALLOWED = (CORE / "tasks.py", CORE / "connectivity.py")
FORCED_EXIT_ALLOWED = (SRC / "app.py",)


def _module_of(path: Path) -> str:
    rel = path.relative_to(SRC.parent).with_suffix("")
    parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
    return ".".join(parts)


def find_module_import_violations(source: str, own_package: str) -> list[str]:
    """Imports a NOVA module file may not make (own_package: e.g. 'nova.modules.chat')."""
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative imports stay inside the module's own package
                continue
            if node.module:
                names = [node.module]
        for name in names:
            line = getattr(node, "lineno", 0)
            if name.startswith(MODULE_FORBIDDEN) or name in MODULE_FORBIDDEN:
                findings.append(f"line {line}: forbidden import {name}")
            elif name == "nova" or name.startswith("nova."):
                if name.startswith(own_package + ".") or name == own_package:
                    continue
                if name not in MODULE_API:
                    findings.append(f"line {line}: not part of the module API: {name}")
    return findings


def find_private_access(source: str) -> list[str]:
    """Access to another object's private attributes (``ctx._storage``)."""
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and not (node.attr.startswith("__") and node.attr.endswith("__"))
            and not (isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"})
        ):
            findings.append(f"line {node.lineno}: private attribute .{node.attr}")
    return findings


def _called_name(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def find_dynamic_loading(source: str) -> list[str]:
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Call) and _called_name(node) in DYNAMIC_CALLS:
            name = _called_name(node)
            # exec/eval/compile/__import__ are builtins: re.compile() is fine
            if name in BUILTIN_DYNAMIC and not isinstance(node.func, ast.Name):
                continue
            findings.append(f"line {line}: call {name}()")
        elif isinstance(node, ast.Import):
            findings += [
                f"line {line}: import {a.name}"
                for a in node.names
                if a.name in DYNAMIC_MODULES or a.name == "importlib"
            ]
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module in DYNAMIC_MODULES:
                findings.append(f"line {line}: from {node.module} import ...")
            elif node.module == "importlib":
                findings += [
                    f"line {line}: from importlib import {a.name}"
                    for a in node.names
                    if a.name != "metadata"
                ]
            elif node.module == "importlib.metadata":
                findings += [
                    f"line {line}: from importlib.metadata import {a.name}"
                    for a in node.names
                    if a.name not in {"version", "PackageNotFoundError"}
                ]
    return findings


def find_task_creation(source: str) -> list[str]:
    return [
        f"line {node.lineno}: {_called_name(node)}()"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and _called_name(node) in TASK_CREATION
    ]


def find_forced_exit(source: str) -> list[str]:
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Attribute) and node.attr == "_exit":
            findings.append(f"line {line}: ._exit")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            findings += [
                f"line {line}: from os import _exit" for a in node.names if a.name == "_exit"
            ]
        elif isinstance(node, ast.Constant) and node.value == "_exit":
            findings.append(f"line {line}: string '_exit'")
    return findings


def module_packages() -> list[Path]:
    return sorted(p for p in MODULES_DIR.iterdir() if p.is_dir() and p.name != "__pycache__")


def test_modules_use_only_the_public_kernel_api() -> None:
    offenders: list[str] = []
    for package in module_packages():
        own = f"nova.modules.{package.name}"
        for path in python_files(package):
            for finding in find_module_import_violations(path.read_text(encoding="utf-8"), own):
                offenders.append(f"{path.relative_to(SRC)} {finding}")
    assert not offenders, offenders


def test_modules_do_not_touch_private_attributes() -> None:
    offenders = [
        f"{path.relative_to(SRC)} {finding}"
        for package in module_packages()
        for path in python_files(package)
        for finding in find_private_access(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_only_the_builtin_list_imports_modules() -> None:
    """Modules never import each other; core never imports modules (checked above)."""
    offenders: list[str] = []
    for path in python_files(SRC):
        if path == BUILTIN_LIST:
            continue
        own = _module_of(path)
        for mod in imported_modules(path):
            if not mod.startswith("nova.modules.") or mod == "nova.modules.builtin":
                continue
            target_pkg = ".".join(mod.split(".")[:3])
            if not own.startswith(target_pkg):
                offenders.append(f"{path.relative_to(SRC)} imports {mod}")
    assert not offenders, offenders


def test_builtin_list_is_explicit() -> None:
    text = BUILTIN_LIST.read_text(encoding="utf-8")
    assert "BUILTIN_MODULES" in text
    assert not find_dynamic_loading(text)


def test_no_dynamic_loading_anywhere_in_src() -> None:
    offenders = [
        f"{path.relative_to(SRC)} {finding}"
        for path in python_files(SRC)
        for finding in find_dynamic_loading(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_tasks_are_only_created_by_the_supervisor() -> None:
    offenders = [
        f"{path.relative_to(SRC)} {finding}"
        for path in python_files(SRC)
        if path not in TASK_CREATION_ALLOWED
        for finding in find_task_creation(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_only_secret_store_and_bootstrap_import_the_secret_store() -> None:
    allowed = {CORE / "secret_store.py", SRC / "app.py"}
    offenders = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if path not in allowed and SECRET_STORE_MODULE in imported_modules(path)
    ]
    assert not offenders, offenders


def test_forced_exit_only_in_the_bootstrap() -> None:
    offenders = [
        f"{path.relative_to(SRC.parents[1])} {finding}"
        for path in python_files(SRC) + python_files(TESTS)
        if path not in FORCED_EXIT_ALLOWED and path != Path(__file__).resolve()
        for finding in find_forced_exit(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_kernel_core_files_do_not_import_qt_or_modules() -> None:
    for name in ("kernel", "events", "tasks", "registry", "module", "module_manager"):
        mods = imported_modules(CORE / f"{name}.py")
        assert not any(m.startswith(FORBIDDEN_CORE_IMPORTS) for m in mods), name


# ---------------------------------------------------------------- planted violations


@pytest.mark.parametrize(
    "snippet",
    [
        "import sqlite3",
        "import socket",
        "from subprocess import run",
        "import ctypes.wintypes",
        "import keyring",
        "from nova.core.storage import Storage",
        "from nova.core import storage",
        "from nova.core.secret_store import SecretValue",
        "import nova.ai.providers",
        "from nova.ui import window",
        "from nova.modules.voice import engine",
        "from nova.core.module_storage import ModuleStorage",
        "from nova.app import run",
    ],
)
def test_module_import_detector_flags(snippet: str) -> None:
    assert find_module_import_violations(snippet, "nova.modules.chat")


@pytest.mark.parametrize(
    "snippet",
    [
        "import asyncio\nimport json",
        "from nova.core.module import Module, ModuleContext",
        "from nova.core.events import Event",
        "from nova.core.errors import ModuleError",
        "from nova.modules.chat.history import History",
        "from .history import History",
    ],
)
def test_module_import_detector_allows(snippet: str) -> None:
    assert find_module_import_violations(snippet, "nova.modules.chat") == []


def test_private_access_detector() -> None:
    assert find_private_access("ctx._storage.get('x')")
    assert find_private_access("self.ctx._supervisor")
    assert find_private_access("x = self._cache\ny = cls._registry\nz = obj.__class__") == []


@pytest.mark.parametrize(
    "snippet",
    [
        "importlib.import_module('nova.modules.x')",
        "__import__('os')",
        "from importlib import import_module",
        "import importlib",
        "from importlib.metadata import entry_points",
        "entry_points(group='nova.modules')",
        "import pkgutil",
        "from importlib.util import spec_from_file_location",
        "exec('print(1)')",
        "eval('1+1')",
        "import runpy",
        "compile('x', 'f', 'exec')",
    ],
)
def test_dynamic_loading_detector_flags(snippet: str) -> None:
    assert find_dynamic_loading(snippet)


def test_dynamic_loading_detector_allows_version_lookup() -> None:
    assert (
        find_dynamic_loading("from importlib.metadata import PackageNotFoundError, version") == []
    )


@pytest.mark.parametrize(
    "snippet",
    [
        "asyncio.create_task(x())",
        "loop.create_task(x())",
        "asyncio.ensure_future(x())",
    ],
)
def test_task_creation_detector_flags(snippet: str) -> None:
    assert find_task_creation(snippet)


@pytest.mark.parametrize(
    "snippet",
    ["os._exit(1)", "from os import _exit", "getattr(os, '_exit')(1)", "hard = os._exit"],
)
def test_forced_exit_detector_flags(snippet: str) -> None:
    assert find_forced_exit(snippet)


def test_forced_exit_detector_allows_normal_exits() -> None:
    assert find_forced_exit("sys.exit(1)\nraise SystemExit(2)\nthread.blocks_exit") == []


# ---------------------------------------------------------------- documented limitations


def test_limitation_in_process_checks_are_misuse_guards() -> None:
    """Python code in the same process can bypass any of these checks (e.g. through
    private attributes). The scans above keep NOVA's own modules honest; they are not a
    sandbox, which is why NOVA loads no third-party modules."""
    for doc in ("0004-kernel-and-modules.md", "0005-module-permissions-and-trust.md"):
        text = (SRC.parents[1] / "docs" / "adr" / doc).read_text(encoding="utf-8")
        assert "misuse guard" in text, doc
        assert "not a security boundary" in text, doc


# ======================================================================= M4 desktop shell rules

UI_DIR = SRC / "ui"
RUNTIME_DIR = SRC / "runtime"
UI_QT_FREE = (UI_DIR / "contracts.py", UI_DIR / "viewmodels")
UI_PLATFORM_DIR = UI_DIR / "platform"
QT_PACKAGES = ("PySide6", "shiboken6")
# Device, network and web access Qt modules: none of them belong in NOVA's UI.
FORBIDDEN_QT = tuple(
    f"PySide6.{name}"
    for name in (
        "QtMultimedia",
        "QtMultimediaWidgets",
        "QtSpatialAudio",
        "QtTextToSpeech",
        "QtNetwork",
        "QtNetworkAuth",
        "QtWebEngineCore",
        "QtWebEngineWidgets",
        "QtWebEngineQuick",
        "QtWebChannel",
        "QtWebSockets",
        "QtWebView",
        "QtHttpServer",
        "QtBluetooth",
        "QtNfc",
        "QtPositioning",
        "QtLocation",
        "QtSerialPort",
        "QtSerialBus",
        "QtSensors",
        "QtRemoteObjects",
    )
)
# Microphone, camera, screen capture and input control are out of scope until approved.
FORBIDDEN_CAPABILITY_LIBS = (
    "sounddevice",
    "pyaudio",
    "speech_recognition",
    "pyttsx3",
    "whisper",
    "vosk",
    "mss",
    "pyautogui",
    "pynput",
    "keyboard",
    "mouse",
    "cv2",
    "PIL.ImageGrab",
    "dxcam",
    "win32gui",
)
FORBIDDEN_NAMES = frozenset({"QSettings"})  # registry storage would break ADR-0001


def _package_of(path: Path) -> str:
    module = _module_of(path)
    return module if path.name == "__init__.py" else module.rpartition(".")[0]


def resolved_imports(source: str, package: str) -> list[tuple[int, str]]:
    """Every imported module, with relative imports resolved against ``package``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            found += [(line, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                anchor = ".".join(parts[: len(parts) - node.level + 1])
                base = f"{anchor}.{base}" if base else anchor
                if not node.module:  # "from . import x": the names are modules
                    found += [(line, f"{base}.{alias.name}") for alias in node.names]
                    continue
            found.append((line, base))
            # "from PIL import ImageGrab": the imported name may itself be a module.
            found += [(line, f"{base}.{alias.name}") for alias in node.names]
    return found


def _starts(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def ui_import_violations(source: str, package: str) -> list[str]:
    """UI code may import only nova.ui.* from NOVA."""
    return [
        f"line {line}: {name}"
        for line, name in resolved_imports(source, package)
        if _starts(name, ("nova",)) and not _starts(name, ("nova.ui",))
    ]


def qt_imports(source: str, package: str) -> list[str]:
    return [
        f"line {line}: {name}"
        for line, name in resolved_imports(source, package)
        if _starts(name, QT_PACKAGES)
    ]


def runtime_import_violations(source: str, package: str) -> list[str]:
    """The runtime is Qt-free and may use only the UI's contracts."""
    findings = qt_imports(source, package)
    for line, name in resolved_imports(source, package):
        allowed = name == "nova.ui" or _starts(name, ("nova.ui.contracts",))
        if _starts(name, ("nova.ui",)) and not allowed:
            findings.append(f"line {line}: {name}")
    return findings


def forbidden_capability_uses(source: str, package: str) -> list[str]:
    findings = [
        f"line {line}: {name}"
        for line, name in resolved_imports(source, package)
        if _starts(name, FORBIDDEN_QT) or _starts(name, FORBIDDEN_CAPABILITY_LIBS)
    ]
    for node in ast.walk(ast.parse(source)):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            findings.append(f"line {line}: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            findings.append(f"line {line}: .{node.attr}")
        elif isinstance(node, ast.alias) and node.name in FORBIDDEN_NAMES:
            findings.append(f"line {line}: import {node.name}")
    return findings


def _violations(paths: list[Path], check: Callable[[str, str], list[str]]) -> list[str]:
    return [
        f"{path.relative_to(SRC.parents[1])} {finding}"
        for path in paths
        for finding in check(path.read_text(encoding="utf-8"), _package_of(path))
    ]


def _files(*roots: Path) -> list[Path]:
    found: list[Path] = []
    for root in roots:
        if root.is_file():
            found.append(root)
        elif root.is_dir():
            found += python_files(root)
    return found


def test_ui_imports_only_the_ui_from_nova() -> None:
    assert _files(UI_DIR)  # the rule must look at real files
    assert not _violations(_files(UI_DIR), ui_import_violations)


def test_ui_contracts_and_viewmodels_are_qt_free() -> None:
    assert not _violations(_files(*UI_QT_FREE), qt_imports)


def test_core_and_runtime_never_import_qt() -> None:
    assert not _violations(_files(CORE, RUNTIME_DIR), qt_imports)


def test_runtime_uses_only_the_ui_contracts() -> None:
    assert not _violations(_files(RUNTIME_DIR), runtime_import_violations)


def test_only_the_bootstrap_and_runtime_import_the_ui() -> None:
    offenders = [
        f"{path.relative_to(SRC.parents[1])} line {line}: {name}"
        for path in python_files(SRC)
        if UI_DIR not in path.parents and path != SRC / "app.py" and RUNTIME_DIR not in path.parents
        for line, name in resolved_imports(path.read_text(encoding="utf-8"), _package_of(path))
        if _starts(name, ("nova.ui",))
    ]
    assert not offenders, offenders


def test_no_device_network_or_registry_access_in_src() -> None:
    assert not _violations(python_files(SRC), forbidden_capability_uses)


def test_no_capture_or_input_control_dependencies() -> None:
    pyproject = (SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8").lower()
    for name in (*FORBIDDEN_CAPABILITY_LIBS, "pyside6-addons", "qasync", "pytest-qt"):
        assert f'"{name.lower()}' not in pyproject, name


# M7.4 (was M4.6): the conversation reaches NOVA only through the UI contracts (the
# backend saves and answers messages on the kernel thread). Its code never logs, opens
# a database or touches the network itself, so message text cannot leak from here.
CHAT_FILES = (
    UI_DIR / "viewmodels" / "chat.py",
    UI_DIR / "widgets" / "chat_view.py",
    UI_DIR / "widgets" / "input_bar.py",
)
CHAT_FORBIDDEN = (
    "logging",
    "sqlite3",
    "socket",
    "ssl",
    "urllib",
    "http",
    "httpx",
    "nova.core",
    "nova.ai",
    "nova.runtime",
    "nova.ui.status_bridge",
)


def chat_isolation_violations(source: str, package: str) -> list[str]:
    return [
        f"line {line}: {name}"
        for line, name in resolved_imports(source, package)
        if _starts(name, CHAT_FORBIDDEN)
    ]


def test_the_chat_reaches_nova_only_through_the_contracts() -> None:
    assert all(path.is_file() for path in CHAT_FILES)
    assert not _violations(list(CHAT_FILES), chat_isolation_violations)


@pytest.mark.parametrize(
    "snippet",
    [
        "import logging",
        "import sqlite3",
        "import httpx",
        "from urllib.request import urlopen",
        "from nova.runtime.chat_runtime import ChatRuntime",
        "from nova.core.storage import Storage",
        "from nova.ai.chat import ChatEngine",
    ],
)
def test_chat_isolation_detector_flags(snippet: str) -> None:
    assert chat_isolation_violations(snippet, "nova.ui.viewmodels")


def test_chat_isolation_detector_allows_ui_imports() -> None:
    assert not chat_isolation_violations(
        "from nova.ui.theme import TOKENS\nfrom nova.ui.viewmodels.chat import check\n"
        "from nova.ui.contracts import ChatUpdate",
        "nova.ui.widgets",
    )


def test_ctypes_in_the_ui_only_under_platform() -> None:
    offenders = [
        f"{path.relative_to(SRC.parents[1])} line {line}"
        for path in python_files(UI_DIR)
        if UI_PLATFORM_DIR not in path.parents
        for line, name in resolved_imports(path.read_text(encoding="utf-8"), _package_of(path))
        if _starts(name, ("ctypes",))
    ]
    assert not offenders, offenders


# ---------------------------------------------------------------- M4 planted violations


@pytest.mark.parametrize(
    "snippet",
    [
        "from nova.core.kernel import Kernel",
        "import nova.app",
        "from nova.runtime import ui_backend",
        "from nova.modules import builtin",
        "from ...core import storage",  # relative escape from nova.ui.widgets
        "from ...app import main",
        "from nova import app",
    ],
)
def test_ui_import_detector_flags(snippet: str) -> None:
    assert ui_import_violations(snippet, "nova.ui.widgets")


def test_ui_import_detector_allows_ui_imports() -> None:
    allowed = "from nova.ui.contracts import Health\nfrom ..theme import tokens\nimport PySide6"
    assert ui_import_violations(allowed, "nova.ui.widgets") == []


@pytest.mark.parametrize(
    "snippet", ["import PySide6", "from PySide6.QtCore import QObject", "import shiboken6"]
)
def test_qt_import_detector_flags(snippet: str) -> None:
    assert qt_imports(snippet, "nova.ui.viewmodels")


@pytest.mark.parametrize(
    "snippet",
    ["from nova.ui.widgets import orb", "from nova.ui import bridge", "from PySide6 import QtCore"],
)
def test_runtime_detector_flags(snippet: str) -> None:
    assert runtime_import_violations(snippet, "nova.runtime")


def test_runtime_detector_allows_contracts() -> None:
    ok = "from nova.ui.contracts import Health\nfrom nova.ui import contracts"
    assert runtime_import_violations(ok, "nova.runtime") == []


@pytest.mark.parametrize(
    "snippet",
    [
        "from PySide6.QtMultimedia import QMediaDevices",
        "from PySide6.QtNetwork import QNetworkAccessManager",
        "import PySide6.QtWebEngineWidgets",
        "from PySide6.QtCore import QSettings",
        "settings = QtCore.QSettings()",
        "import sounddevice",
        "from PIL import ImageGrab",
        "import pyautogui",
    ],
)
def test_capability_detector_flags(snippet: str) -> None:
    assert forbidden_capability_uses(snippet, "nova.ui")


def test_capability_detector_allows_widgets() -> None:
    ok = "from PySide6.QtWidgets import QWidget\nfrom PySide6.QtGui import QPainter"
    assert forbidden_capability_uses(ok, "nova.ui") == []


# ---------------------------------------------------------------- the AI layer (M5)

AI_DIR = SRC / "ai"
AI_PROVIDERS_DIR = AI_DIR / "providers"
FORBIDDEN_AI_IMPORTS = ("nova.ui", "nova.modules", "nova.runtime", "nova.app", "PySide6")


def test_the_ai_layer_imports_no_qt_ui_runtime_or_modules() -> None:
    assert python_files(AI_DIR)  # the rule must look at real files
    offenders = [
        f"{path.relative_to(SRC.parents[1])} line {line}: {name}"
        for path in python_files(AI_DIR)
        for line, name in resolved_imports(path.read_text(encoding="utf-8"), _package_of(path))
        if _starts(name, FORBIDDEN_AI_IMPORTS)
    ]
    assert not offenders, offenders


def test_provider_names_appear_only_in_the_adapters() -> None:
    # The router, types and fallback logic never special-case a provider: adding,
    # removing or reordering providers is configuration (ADR-0007).
    offenders = [
        f"{path.relative_to(SRC)}:{n}: {line.strip()}"
        for path in python_files(AI_DIR)
        if AI_PROVIDERS_DIR not in path.parents
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if PROVIDER_NAMES.search(line)
    ]
    assert not offenders, offenders


# ---------------------------------------------------------------- integrity signing (M8)

# Only the secret store implements signing, and only the audit log and the Permission
# Broker use it (ADR-0010 section 3a). The bootstrap hands them the store as a Signer.
SIGNING_CALLS = frozenset({"sign", "verify", "read_marker", "write_marker"})
SIGNING_ALLOWED = (CORE / "secret_store.py", CORE / "audit.py", CORE / "consent.py")
INTEGRITY_MODULE = "nova.core.integrity"
INTEGRITY_IMPORT_ALLOWED = (*SIGNING_ALLOWED, SRC / "app.py")


def find_signing_calls(source: str) -> list[str]:
    """Every call of ``<something>.sign/verify/read_marker/write_marker(...)``."""
    return [
        f"line {node.lineno}: .{node.func.attr}()"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in SIGNING_CALLS
    ]


def test_signing_is_used_only_by_audit_and_consent() -> None:
    offenders = [
        f"{path.relative_to(SRC)} {finding}"
        for path in python_files(SRC)
        if path not in SIGNING_ALLOWED
        for finding in find_signing_calls(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


def test_integrity_contract_imported_only_where_signing_is_allowed() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if path not in INTEGRITY_IMPORT_ALLOWED and INTEGRITY_MODULE in imported_modules(path)
    ]
    assert not offenders, offenders


@pytest.mark.parametrize(
    "snippet",
    [
        "store.sign('consent.grant.v1', b'x')",
        "signer.verify(p, d, s)",
        "self._signer.write_marker('audit.head', '1:ab')",
        "x = s.read_marker('consent.epoch')",
    ],
)
def test_signing_call_detector_flags(snippet: str) -> None:
    assert find_signing_calls(snippet)


@pytest.mark.parametrize(
    "snippet",
    ["httpx.Client(verify=True)", "sign = 1", "def verify(self): ...", "obj.signature"],
)
def test_signing_call_detector_ignores(snippet: str) -> None:
    assert not find_signing_calls(snippet)


# ---------------------------------------------------------------- M8 foundations

# The permission, audit and action modules make decisions only: no network, no processes,
# no UI, no AI layer, and (except through the Signer they are handed) no secrets.
M8_FOUNDATION_FILES = tuple(
    CORE / f"{name}.py" for name in ("integrity", "audit", "consent", "actions", "untrusted")
)
M8_FOUNDATION_FORBIDDEN = (
    "socket",
    "ssl",
    "http",
    "httpx",
    "urllib",
    "subprocess",
    "ctypes",
    "keyring",
    "nova.core.secret_store",
    "nova.ai",
    "nova.ui",
    "nova.runtime",
    "PySide6",
)
# No action executor exists in M8 (ADR-0013 section 6): nothing may define one.
EXECUTOR_NAMES = frozenset({"execute", "execute_action", "run_action", "perform", "perform_action"})


def foundation_import_violations(source: str, package: str) -> list[str]:
    return [
        f"line {line}: {name}"
        for line, name in resolved_imports(source, package)
        if _starts(name, M8_FOUNDATION_FORBIDDEN)
    ]


def find_executors(source: str) -> list[str]:
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in EXECUTOR_NAMES:
            findings.append(f"line {node.lineno}: def {node.name}")
        elif isinstance(node, ast.ClassDef) and "executor" in node.name.lower():
            findings.append(f"line {node.lineno}: class {node.name}")
    return findings


def test_m8_foundations_make_decisions_only() -> None:
    assert all(path.is_file() for path in M8_FOUNDATION_FILES)
    assert not _violations(list(M8_FOUNDATION_FILES), foundation_import_violations)


def test_no_action_executor_exists_in_m8() -> None:
    offenders = [
        f"{path.relative_to(SRC)} {finding}"
        for path in python_files(SRC)
        for finding in find_executors(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, offenders


@pytest.mark.parametrize(
    "snippet",
    [
        "import httpx",
        "from subprocess import run",
        "from nova.core.secret_store import KeyringSecretStore",
        "import keyring",
        "from nova.ai.service import AIService",
        "from ..ui import contracts",
    ],
)
def test_foundation_import_detector_flags(snippet: str) -> None:
    assert foundation_import_violations(snippet, "nova.core")


@pytest.mark.parametrize(
    "snippet",
    [
        "def execute(request): ...",
        "async def run_action(r): ...",
        "class SkillExecutor: ...",
        "class A:\n    def perform(self): ...",
    ],
)
def test_executor_detector_flags(snippet: str) -> None:
    assert find_executors(snippet)


# ============================================================================ M8.3 resources

PLATFORM = SRC / "platform"
RESOURCES = PLATFORM / "resources.py"
# The resource governor reads CPU and memory, nothing else: no network, no processes
# (those are the Process Supervisor's, M8.4), no secrets, no AI layer, no UI.
RESOURCES_FORBIDDEN = (*M8_FOUNDATION_FORBIDDEN, "nova.app", "nova.modules")
PSUTIL_ALLOWED_DIR = PLATFORM


def test_the_resource_governor_only_reads_resources() -> None:
    assert RESOURCES.is_file()
    offenders = [
        f"line {line}: {name}"
        for line, name in resolved_imports(RESOURCES.read_text(encoding="utf-8"), "nova.platform")
        if _starts(name, RESOURCES_FORBIDDEN)
    ]
    assert not offenders, offenders


def test_platform_never_imports_secrets_ui_or_the_ai_layer() -> None:
    forbidden = (
        "keyring",
        "nova.core.secret_store",
        "nova.ai",
        "nova.ui",
        "nova.runtime",
        "nova.modules",
        "nova.app",
        "PySide6",
    )
    offenders = [
        f"{path.relative_to(SRC)} line {line}: {name}"
        for path in python_files(PLATFORM)
        for line, name in resolved_imports(path.read_text(encoding="utf-8"), "nova.platform")
        if _starts(name, forbidden)
    ]
    assert not offenders, offenders


def test_psutil_is_used_only_in_the_platform_package() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if PSUTIL_ALLOWED_DIR not in path.parents
        and any(_starts(m, ("psutil",)) for m in imported_modules(path))
    ]
    assert not offenders, offenders


def test_psutil_is_the_only_new_runtime_dependency_of_m8() -> None:
    pyproject = (SRC.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    deps = pyproject.split("dependencies = [", 1)[1].split("]", 1)[0]
    names = sorted(
        re.split(r"[<>=!~ \[]", line.strip().strip('",'), maxsplit=1)[0].lower()
        for line in deps.splitlines()
        if line.strip().startswith('"')
    )
    assert names == [
        "httpx",
        "keyring",
        "platformdirs",
        "psutil",
        "pydantic",
        "pyside6-essentials",
        "tzdata",
    ]


# ============================================================================ M8.4 processes

PROCESSES = PLATFORM / "processes.py"
JOBOBJECT = PLATFORM / "jobobject.py"
ELEVATION = PLATFORM / "elevation.py"
UI_WINDOWS = SRC / "ui" / "platform" / "windows.py"
SUBPROCESS_ALLOWED = (PROCESSES,)
CTYPES_ALLOWED = (UI_WINDOWS, JOBOBJECT, ELEVATION)
# Ways to start a program. Only the Process Supervisor may use them; the elevated
# firewall helper (L4, ADR-0011) is started by ShellExecuteEx in elevation.py, after
# consent in NOVA and a UAC prompt, and nowhere else.
PROCESS_START_NAMES = frozenset(
    {
        "Popen",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "system",
        "popen",
        "startfile",
        "posix_spawn",
        "posix_spawnp",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnv",
        "spawnve",
        "spawnvp",
        "execl",
        "execle",
        "execlp",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "fork",
        "check_output",
        "check_call",
        "getoutput",
        "getstatusoutput",
    }
)
SHELL_EXECUTE = re.compile(r"ShellExecute|CreateProcess|WinExec")


def find_process_starts(source: str) -> list[str]:
    findings: list[str] = []
    for node in ast.walk(ast.parse(source)):
        name: str | None = None
        if isinstance(node, ast.Attribute):
            if node.attr in PROCESS_START_NAMES or (
                node.attr in {"run", "call"}
                and isinstance(node.value, ast.Name)
                and node.value.id == "subprocess"
            ):
                name = node.attr
        elif isinstance(node, ast.alias) and node.name in PROCESS_START_NAMES:
            name = node.name
        elif (
            isinstance(node, ast.keyword)
            and node.arg == "shell"
            and not (isinstance(node.value, ast.Constant) and node.value.value is False)
        ):
            name = "shell=True"
        if name is not None:
            findings.append(f"line {getattr(node, 'lineno', 0)}: {name}")
    findings += [
        f"line {n}: {m.group(0)}"
        for n, text in enumerate(source.splitlines(), 1)
        for m in [SHELL_EXECUTE.search(text)]
        if m is not None
    ]
    return findings


def test_only_the_process_supervisor_imports_subprocess() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if path not in SUBPROCESS_ALLOWED
        and any(_starts(m, ("subprocess",)) for m in imported_modules(path))
    ]
    assert not offenders, offenders


def test_ctypes_only_in_its_three_places() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if path not in CTYPES_ALLOWED
        and any(_starts(m, ("ctypes",)) for m in imported_modules(path))
    ]
    assert not offenders, offenders


def test_processes_are_started_only_by_the_supervisor() -> None:
    offenders: list[str] = []
    for path in python_files(SRC):
        findings = find_process_starts(path.read_text(encoding="utf-8"))
        if path == PROCESSES:
            findings = [f for f in findings if f.endswith(": Popen")]
            findings = [] if findings else ["Popen missing from the supervisor"]
        elif path == ELEVATION:
            findings = [f for f in findings if not f.endswith(("ShellExecute",))]
        offenders += [f"{path.relative_to(SRC)} {f}" for f in findings]
    assert not offenders, offenders


def test_no_shell_true_anywhere() -> None:
    offenders = [
        f"{path.relative_to(SRC)} {finding}"
        for path in python_files(SRC)
        for finding in find_process_starts(path.read_text(encoding="utf-8"))
        if finding.endswith("shell=True")
    ]
    assert not offenders, offenders


@pytest.mark.parametrize(
    "snippet",
    [
        "import subprocess\nsubprocess.run(['x'])",
        "from subprocess import Popen",
        "import os\nos.system('dir')",
        "import os\nos.startfile(path)",
        "import os\nos.popen('x')",
        "import asyncio\nasyncio.create_subprocess_exec('x')",
        "import os\nos.execv('/bin/x', [])",
        "f(['x'], shell=True)",
        "f(['x'], shell=flag)",
        "shell32.ShellExecuteExW(byref(info))",
        "kernel32.CreateProcessW(None)",
    ],
)
def test_process_start_detector_flags(snippet: str) -> None:
    assert find_process_starts(snippet)


def test_process_start_detector_allows_ordinary_code() -> None:
    assert not find_process_starts("run(task)\nloop.call_soon(f)\nf(shell=False)\nos.getpid()")


# ============================================================================ M8.4 network (N6)

APPCONTAINER_WORDS = re.compile(r"(?i)appcontainer|SECURITY_CAPABILITIES|CreateAppContainerProfile")


def test_no_shipped_code_uses_or_claims_appcontainers() -> None:
    """N6: L5 is research only (docs/research/appcontainer-spike.md). Only netguard's
    docstring may name it, to say it is not claimed."""
    offenders = [
        str(path.relative_to(SRC))
        for path in python_files(SRC)
        if APPCONTAINER_WORDS.search(path.read_text(encoding="utf-8"))
        and path != PLATFORM / "netguard.py"
    ]
    assert not offenders, offenders
    text = (PLATFORM / "netguard.py").read_text(encoding="utf-8")
    assert "**L5, AppContainer**: research only" in text
    assert "Nothing\n  here claims it." in text


def test_l3_modes_never_claim_zero_network() -> None:
    from nova.platform import netguard

    claims = " ".join((netguard.STANDARD_CLAIM, *netguard.STANDARD_LIMITS)).lower()
    assert "not a guarantee" in claims
    for phrase in ("zero network", "guaranteed", "cannot connect", "fully isolated"):
        assert phrase not in claims


# ============================================================================ M8.4 downloads

NETWORK_LIBS = (
    "httpx",
    "httpcore",
    "socket",
    "ssl",
    "http.client",
    "urllib.request",
    "urllib3",
    "requests",
)
LOOPBACK = PLATFORM / "loopback.py"
NETWORK_ALLOWED = (
    SRC / "ai" / "providers" / "chat_completions.py",
    PLATFORM / "models.py",
    LOOPBACK,
)


def test_network_libraries_only_in_the_cloud_adapter_and_the_model_manager() -> None:
    """HTTP lives in two places: the chat-completions adapter (cloud from M6; NOVA's own
    local server from M8.5) and model downloads (ADR-0014). ``loopback.py`` may use
    ``socket`` only to pick a free 127.0.0.1 port (checked below). Workers never
    download (ADR-0011)."""
    offenders = [
        f"{path.relative_to(SRC)}: {name}"
        for path in python_files(SRC)
        if path not in NETWORK_ALLOWED
        for name in imported_modules(path)
        if _starts(name, NETWORK_LIBS)
    ]
    assert not offenders, offenders


def test_the_model_manager_never_starts_a_process_or_touches_secrets() -> None:
    names = imported_modules(PLATFORM / "models.py")
    forbidden = ("subprocess", "ctypes", "keyring", "nova.core.secret_store", "nova.ai", "nova.ui")
    assert not [n for n in names if _starts(n, forbidden)]
    assert not find_process_starts((PLATFORM / "models.py").read_text(encoding="utf-8"))


def test_loopback_only_binds_to_127_0_0_1_and_never_sends() -> None:
    """The port picker binds 127.0.0.1 port 0 and closes; it never connects or sends."""
    source = LOOPBACK.read_text(encoding="utf-8")
    names = imported_modules(LOOPBACK)
    assert [n for n in names if _starts(n, NETWORK_LIBS)] == ["socket"]
    for call in (
        ".connect(",
        ".connect_ex(",
        ".send(",
        ".sendto(",
        ".sendall(",
        "create_connection",
        ".listen(",
        ".accept(",
    ):
        assert call not in source, call
    assert 'LOOPBACK = "127.0.0.1"' in source
    assert ".bind((LOOPBACK, 0))" in source


def test_the_local_provider_reaches_the_network_only_through_the_adapter() -> None:
    names = imported_modules(AI_PROVIDERS_DIR / "local.py")
    forbidden = (
        *NETWORK_LIBS,
        "subprocess",
        "ctypes",
        "psutil",
        "keyring",
        "nova.core.secret_store",
    )
    assert not [n for n in names if _starts(n, forbidden)]
    assert not find_process_starts((AI_PROVIDERS_DIR / "local.py").read_text(encoding="utf-8"))
