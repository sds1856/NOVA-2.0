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
4. **`SecretValue` wrapper.** `str`, `repr` and formatting print `**********`; pickling
   and JSON serialization fail. The real value is available only through
   `reveal_for_request()`, intended for building a provider request's authentication
   header. An architecture test fails the build if it is called outside
   `nova/core/secret_store.py` or `nova/ai/providers/`. Each reveal is logged by
   secret *name* only.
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
