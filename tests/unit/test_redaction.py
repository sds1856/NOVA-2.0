from __future__ import annotations

import pytest

from nova.core.redaction import MASK, Redactor


@pytest.fixture
def r() -> Redactor:
    return Redactor()


class TestKnownValues:
    def test_registered_value_is_masked_with_its_name(self, r: Redactor) -> None:
        r.register("my-very-own-secret-value", "provider/demo")
        out = r.redact("using my-very-own-secret-value now")
        assert out == "using [REDACTED:provider/demo] now"

    def test_unregister_and_clear(self, r: Redactor) -> None:
        r.register("aaaaaaaaaaaa", "x")
        r.unregister("aaaaaaaaaaaa")
        assert r.redact("aaaaaaaaaaaa") == "aaaaaaaaaaaa"
        r.register("bbbbbbbbbbbb", "y")
        r.clear()
        assert r.redact("bbbbbbbbbbbb") == "bbbbbbbbbbbb"
        r.unregister("never-registered")  # no error

    def test_short_values_are_not_registered(self, r: Redactor) -> None:
        r.register("abc", "x")
        assert r.redact("abc def") == "abc def"

    def test_longest_secret_wins_when_nested(self, r: Redactor) -> None:
        r.register("secretvalue", "short")
        r.register("secretvalue-extended", "long")
        assert r.redact("secretvalue-extended") == "[REDACTED:long]"

    def test_regex_special_characters_in_secret(self, r: Redactor) -> None:
        r.register("a.b*c+d?(e)[f]{g}", "x")
        assert r.redact("value=a.b*c+d?(e)[f]{g}!").startswith("value=")
        assert "a.b*c" not in r.redact("value=a.b*c+d?(e)[f]{g}!")

    def test_contains_secret(self, r: Redactor) -> None:
        assert not r.contains_secret("hello world")
        r.register("registered-secret-1", "x")
        assert r.contains_secret("xx registered-secret-1 xx")
        assert r.contains_secret("gsk_" + "A" * 30)
        assert r.contains_secret("-----BEGIN PRIVATE KEY-----\nabc")


@pytest.mark.parametrize(
    "secret",
    [
        "sk-" + "a1B2" * 8,
        "sk-proj-" + "Z9" * 15,
        "sk-or-v1-" + "f0" * 20,
        "gsk_" + "Q" * 40,
        "AIza" + "x" * 35,
        "ghp_" + "y" * 36,
        "github_pat_" + "z" * 30,
        "xoxb-123456789012-abcdef",
        "AKIAABCDEFGHIJKLMNOP",
        "hf_" + "k" * 34,
        "csk-" + "m" * 30,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
    ],
)
def test_token_shapes_are_masked(r: Redactor, secret: str) -> None:
    out = r.redact(f"before {secret} after")
    assert secret not in out
    assert MASK in out
    assert out.startswith("before ")
    assert out.endswith(" after")


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop"),
        ("authorization=Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
        ("headers={'x-api-key': 'plainkey12345'}", "plainkey12345"),
        ("bearer qwertyuiopasdfgh", "qwertyuiopasdfgh"),
        ("password=hunter22", "hunter22"),
        ('{"api_key": "abc123def456"}', "abc123def456"),
        ("client_secret = 'topsecret99'", "topsecret99"),
        ("ACCESS_TOKEN:zzz111yyy222", "zzz111yyy222"),
        ("connect https://bob:pa55word@db.example.invalid/x", "pa55word"),
        ("GET https://api.example.invalid/v1?key=QUERYKEY123&x=1", "QUERYKEY123"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
            "MIIEow",
        ),
    ],
)
def test_context_patterns_are_masked(r: Redactor, text: str, hidden: str) -> None:
    out = r.redact(text)
    assert hidden not in out
    assert MASK in out


@pytest.mark.parametrize(
    "text",
    [
        "Started NOVA 2.0 in 1.2s",
        "max_tokens=1000 temperature=0.7",
        "token_count=42",
        "author=someone",
        "secret_id=provider/demo stored",
        "Path C:\\Users\\Ünïcødé\\AppData\\Local\\NOVA",
        "skip-this-word and task-list",
    ],
)
def test_ordinary_text_is_untouched(r: Redactor, text: str) -> None:
    assert r.redact(text) == text


def test_empty_text(r: Redactor) -> None:
    assert r.redact("") == ""


def test_redact_is_reentrant_on_the_same_thread() -> None:
    """Regression: a GC finalizer that logs while redact() holds the lock (same thread)
    re-enters redact(). With a non-reentrant lock that deadlocked the whole process."""
    import threading

    redactor = Redactor()
    redactor.register("reentrant-secret-123456", "k")
    result: list[str] = []

    def nested() -> None:
        with redactor._lock:  # pyright: ignore[reportPrivateUsage] - simulate "held"
            result.append(redactor.redact("x reentrant-secret-123456"))
            result.append(str(redactor.contains_secret("reentrant-secret-123456")))

    thread = threading.Thread(target=nested, daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive(), "redact() deadlocked when re-entered on the same thread"
    assert result == ["x [REDACTED:k]", "True"]
