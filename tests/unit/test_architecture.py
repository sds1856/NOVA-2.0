"""Architecture and security rules, enforced by scanning the source code."""

from __future__ import annotations

import ast
import re
from pathlib import Path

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
