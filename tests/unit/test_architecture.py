"""Architecture and security rules, enforced by scanning the source code."""

from __future__ import annotations

import ast
import re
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
