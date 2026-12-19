"""ADR numbers stay consistent: docs/adr/INDEX.md is the single source of truth.

A citation such as ``ADR-0011`` anywhere in the repository must use a number from the
index, a topic given in brackets after it must match that ADR's title, every ADR file
must agree with the index (number, title, status), reserved numbers have no file yet,
and an accepted ADR is never renumbered or renamed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ADR_DIR = REPO / "docs" / "adr"
INDEX = ADR_DIR / "INDEX.md"
THIS_FILE = Path(__file__).resolve()

# Accepted ADRs are never renumbered or renamed. Changing this table means changing an
# accepted decision's identity, which the owner has ruled out.
ACCEPTED_FILES = {
    "0001": "0001-local-data-location.md",
    "0002": "0002-secret-storage.md",
    "0003": "0003-connectivity-privacy.md",
    "0004": "0004-kernel-and-modules.md",
    "0005": "0005-module-permissions-and-trust.md",
    "0006": "0006-desktop-shell.md",
    "0007": "0007-ai-layer.md",
    "0008": "0008-cloud-ai-adapters.md",
    "0009": "0009-chat-integration.md",
    "0010": "0010-consent-gated-permissions.md",
    "0011": "0011-worker-network-restrictions.md",
    "0012": "0012-third-party-licensing.md",
    "0013": "0013-ai-brain.md",
    "0014": "0014-model-management.md",
}

# Words that may follow "ADR-NNNN (" without naming the ADR's topic.
NON_TOPIC_WORDS = {
    "accepted",
    "also",
    "and",
    "conditionally",
    "draft",
    "once",
    "or",
    "pending",
    "planned",
    "proposed",
    "reserved",
    "section",
    "sections",
    "see",
    "the",
    "this",
}

CITATION = re.compile(r"ADR-(\d{4})")
TOPIC = re.compile(r"ADR-(\d{4})\s*\(([^)]*)")
LINKED = re.compile(r"\[ADR-(\d{4})\]\(([^)\s]+)\)")
INDEX_ROW = re.compile(r"^\|\s*(?:\[(\d{4})\]\(([^)]+)\)|(\d{4}))\s*\|\s*([^|]+?)\s*\|")
HEADING = re.compile(r"^# ADR-(\d{4}): (.+)$")
STATUS = re.compile(r"^- \*\*Status:\*\* (\w+)")


@dataclass(frozen=True)
class Entry:
    number: str
    title: str
    section: str  # "accepted", "proposed" or "reserved"
    file: str | None


def section_kind(heading: str) -> str | None:
    lowered = heading.lower()
    for kind in ("accepted", "proposed", "reserved"):
        if lowered.startswith(f"## {kind}"):
            return kind
    return None


def parse_index(text: str) -> dict[str, Entry]:
    entries: dict[str, Entry] = {}
    kind: str | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            kind = section_kind(line)
            continue
        match = INDEX_ROW.match(line)
        if kind is None or match is None:
            continue
        number = match.group(1) or match.group(3)
        if number in entries:
            raise ValueError(f"ADR-{number} is listed twice in the index")
        entries[number] = Entry(number, match.group(4), kind, match.group(2))
    return entries


def topic_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def topic_matches(topic: str, title: str) -> bool:
    words = topic_words(topic)
    # A bracket that starts with a number ("(20 messages ...)") gives a detail, not a topic.
    if not words or words[0][0].isdigit() or words[0] in NON_TOPIC_WORDS:
        return True
    first = words[0]
    prefix = first[: min(5, len(first))]
    return any(w.startswith(prefix) for w in topic_words(title))


def citation_problems(text: str, entries: dict[str, Entry]) -> list[str]:
    """Problems with ADR citations in one text (unknown numbers, wrong topics, links)."""
    problems: list[str] = []
    for number in CITATION.findall(text):
        if number not in entries:
            problems.append(f"ADR-{number} is not in docs/adr/INDEX.md")
    for number, topic in TOPIC.findall(text):
        entry = entries.get(number)
        if entry is not None and not topic_matches(topic, entry.title):
            problems.append(f"ADR-{number} ({topic.strip()[:40]}) does not match {entry.title!r}")
    for number, target in LINKED.findall(text):
        if not Path(target).name.startswith(f"{number}-"):
            problems.append(f"[ADR-{number}] links to {target}")
    return problems


def index_text_without_history(text: str) -> str:
    # The numbering-history table maps old, never-adopted numbers on purpose.
    return text.split("## Numbering history", 1)[0]


def cited_files() -> list[Path]:
    files = [REPO / "README.md", *sorted((REPO / "docs").rglob("*.md"))]
    for folder, pattern in (
        ("src", "*.py"),
        ("tests", "*.py"),
        ("scripts", "*.ps1"),
        ("scripts", "*.py"),
        (".github", "*.yml"),
    ):
        files.extend(sorted((REPO / folder).rglob(pattern)))
    return [f for f in files if f.resolve() != THIS_FILE and "__pycache__" not in f.parts]


@pytest.fixture(scope="module")
def entries() -> dict[str, Entry]:
    return parse_index(INDEX.read_text(encoding="utf-8"))


# --- the repository -----------------------------------------------------------------


def test_index_lists_every_section(entries: dict[str, Entry]) -> None:
    kinds = {e.section for e in entries.values()}
    assert kinds <= {"accepted", "proposed", "reserved"}
    assert {"accepted", "reserved"} <= kinds
    assert [n for n in sorted(entries)] == [f"{i:04d}" for i in range(1, len(entries) + 1)]


def test_accepted_adrs_are_never_renumbered(entries: dict[str, Entry]) -> None:
    accepted = {n: e.file for n, e in entries.items() if e.section == "accepted"}
    assert accepted == ACCEPTED_FILES
    for name in ACCEPTED_FILES.values():
        assert (ADR_DIR / name).is_file(), name


def test_every_adr_file_agrees_with_the_index(entries: dict[str, Entry]) -> None:
    files = sorted(ADR_DIR.glob("[0-9][0-9][0-9][0-9]-*.md"))
    assert files
    for path in files:
        number = path.name[:4]
        entry = entries.get(number)
        assert entry is not None, f"{path.name} is not in the index"
        assert entry.section != "reserved", f"{path.name} exists but is listed as reserved"
        assert entry.file == path.name, f"the index links {entry.file} for ADR-{number}"
        lines = path.read_text(encoding="utf-8").splitlines()
        heading = HEADING.match(lines[0])
        assert heading is not None, f"{path.name}: first line must be '# ADR-{number}: ...'"
        assert heading.group(1) == number
        assert heading.group(2).lower().startswith(entry.title.lower()), (
            f"{path.name}: title {heading.group(2)!r} does not start with {entry.title!r}"
        )
        status = next((STATUS.match(line) for line in lines if STATUS.match(line)), None)
        assert status is not None, f"{path.name}: no '- **Status:**' line"
        assert status.group(1).lower() == entry.section, (
            f"{path.name}: status {status.group(1)} but listed as {entry.section}"
        )


def test_reserved_numbers_have_no_file(entries: dict[str, Entry]) -> None:
    for entry in entries.values():
        if entry.section == "reserved":
            assert entry.file is None
            assert not list(ADR_DIR.glob(f"{entry.number}-*.md")), entry.number


@pytest.mark.parametrize("path", cited_files(), ids=lambda p: str(p.relative_to(REPO)))
def test_citations_use_indexed_numbers_and_topics(path: Path, entries: dict[str, Entry]) -> None:
    text = path.read_text(encoding="utf-8")
    if path == INDEX:
        text = index_text_without_history(text)
    assert citation_problems(text, entries) == []


# --- the checks themselves catch mistakes -------------------------------------------

SAMPLE_INDEX = """
## Accepted (unchanged)
| ADR | Title | Status |
|---|---|---|
| [0001](0001-local-data-location.md) | Local data location | Accepted (M2) |
## Proposed
| [0002](0002-consent.md) | Consent-gated permissions |
## Reserved for later
| 0003 | Voice | M9.1 |
## Numbering history
| Voice | 0002 | **0003** |
"""


def test_sample_index_is_parsed() -> None:
    parsed = parse_index(SAMPLE_INDEX)
    assert {n: e.section for n, e in parsed.items()} == {
        "0001": "accepted",
        "0002": "proposed",
        "0003": "reserved",
    }
    assert parsed["0003"].file is None


def test_duplicate_numbers_are_refused() -> None:
    with pytest.raises(ValueError, match="listed twice"):
        parse_index(SAMPLE_INDEX + "## Proposed again\n| [0002](x.md) | Other |\n")


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("see ADR-0004 for details", "ADR-0004 is not in"),
        ("ADR-0002 (Voice) decides", "does not match"),
        ("ADR-0003 (consent-gated permissions)", "does not match"),
        ("[ADR-0002](../adr/0003-voice.md)", "links to"),
    ],
)
def test_wrong_citations_are_reported(text: str, problem: str) -> None:
    problems = citation_problems(text, parse_index(SAMPLE_INDEX))
    assert any(problem in p for p in problems), problems


@pytest.mark.parametrize(
    "text",
    [
        "ADR-0002 (consent) and ADR-0003 (voice)",
        "ADR-0002 (proposed) is pending",
        "ADR-0001 (local data)",
        "[ADR-0002](../adr/0002-consent.md)",
        "ADR-0002 (20 messages, 24,000 characters)",
    ],
)
def test_correct_citations_pass(text: str) -> None:
    assert citation_problems(text, parse_index(SAMPLE_INDEX)) == []


def test_numbering_history_is_exempt() -> None:
    assert "0002 | **0003**" not in index_text_without_history(SAMPLE_INDEX)
