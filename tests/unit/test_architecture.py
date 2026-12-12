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
