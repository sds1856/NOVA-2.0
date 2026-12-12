# ADR-0002: Secret storage

- **Status:** Accepted (M2)

## Context

NOVA will hold free-tier AI provider API keys (from M6). Keys must never appear in
source code, config files, environment variables, logs, the database, error messages or
diagnostics. No paid secret manager may be used.

## Decision

1. **Windows Credential Manager only**, through `keyring`'s `WinVaultKeyring`.
   - Entries: target `NOVA 2.0/<secret-name>`, account `nova`.
   - Persistence is set to **local machine**: keyring's default ("enterprise") would let
     credentials roam with a domain profile, against ADR-0001.
2. **Approved-backend list.** The backend is checked by its exact class
   (`keyring.backends.Windows.WinVaultKeyring`, on Windows). Anything else is refused:
   plaintext/encrypted-file, null, fail and chained backends, and backends selected through
   keyring's configuration or `PYTHON_KEYRING_BACKEND`.
3. **No insecure fallback.** If secure storage is unavailable, NOVA reports it (startup,
   `--diagnose`, logs) and every secret operation refuses. Nothing is saved anywhere.
4. **`SecretValue` wrapper.** `str`, `repr` and formatting print `**********`; pickling,
   copying and JSON serialization fail.
   - **The value is not stored on the object.** It lives in a private module-level
     in-memory vault, weakly keyed by the `SecretValue` (the entry disappears when the
     object is garbage collected). `vars()`, `dir()`, debuggers, `gc.get_referents(obj)`
     and `obj._value` find nothing.
   - **In-memory obfuscation, not encryption.** Each value is XORed with random bytes,
     and the random bytes are stored **in the same vault entry**. This only keeps the
     plaintext out of casual view (such as a string search of a memory dump). It provides
     **no cryptographic protection**: anyone who can inspect the private vault can recover
     every value. A test (`TestDocumentedLimitations`) demonstrates exactly that.
   - **Runtime caller check: a misuse guard, not a security boundary or sandbox.**
     `reveal_for_request()` is the only public way to the value, and it refuses
     (`SecretAccessDeniedError`, logged by secret *name*) callers whose module is not
     `nova.ai.providers.*` or the secret store itself. The check trusts the calling frame's
     `__name__` global, which Python code can spoof (for example by running code with
     `exec(..., {"__name__": "nova.ai.providers.x"})`); a test demonstrates this. It only
     catches honest mistakes, such as UI or core code calling it by accident.
   - **Architecture tests are the enforcement for NOVA's own code.** An AST scan of `src/`
     and `tests/` fails the build if anything outside the secret store touches its
     internals (`_value`, `_VAULT`, `_SecretVault`, `_is_approved_caller`,
     `REVEAL_APPROVED_PREFIXES`) by attribute, name, import or string, and a source scan
     fails it if `reveal_for_request` appears in `src/` outside the approved modules.
   - **Where real protection comes from:** stored secrets are protected at rest by Windows
     Credential Manager (per Windows user, local machine). Inside the running process,
     Python has no isolation: any code running in NOVA (including a malicious dependency or
     plugin) could read secret values. The measures above reduce accidental exposure; they
     are not a defence against malicious in-process code.
5. **Redaction.** Every value loaded or saved is registered with the redactor, which masks
   it in all log output (including tracebacks and third-party messages), diagnostics and
   error text. Key-shaped tokens are masked even if never registered.
6. **Database.** Only secret *names* are stored (`secret_index`). The storage layer also
   refuses any setting whose text contains a registered secret or key-shaped token.
7. **Never from config or environment.** The secret store does not read either.
8. Values are validated: not empty, no surrounding whitespace or control characters (a
   common paste mistake), at most 1,280 characters (Credential Manager's 2,560-byte limit).

## Consequences

- On non-Windows systems secret storage is reported as unavailable (development and
  CI use an in-memory test backend; Windows CI tests the real Credential Manager).
- **Limitation:** Credential Manager protects keys from other Windows users and from being
  copied off the machine, but not from malware running as the same user. No free local
  mechanism does. Free-tier keys are low-value and easy to revoke, which keeps this risk
  acceptable.
