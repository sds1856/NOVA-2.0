# ADR-0001: Local data location

- **Status:** Accepted (M2)
- **Decision owner:** project owner

## Context

NOVA stores configuration, a SQLite database (settings now; chat history and memory
later), logs and database backups. Chat history and memory are private and must stay on
this PC. Windows offers two per-user folders:

- `%APPDATA%` (Roaming): can be copied to a domain server and to other machines.
- `%LOCALAPPDATA%` (Local): stays on this machine; not synced by OneDrive by default.

## Decision

All NOVA data lives in **`%LOCALAPPDATA%\NOVA`**:

| Item | Path |
|---|---|
| User config | `config.toml` |
| Database | `data\nova.db` |
| DB backups | `data\backups\` |
| Logs | `logs\nova.log` (rotating) |

- The environment variable **`NOVA_HOME`** relocates everything (tests, portable use).
- Paths are resolved with `platformdirs` (`roaming=False`), so development and CI on
  other operating systems work too.
- Only the home folder is required. If it cannot be created or written, NOVA exits with
  a clear message (exit code 2). Sub-folders belong to their services: if one fails,
  only that service degrades.

## Consequences

- Data does not follow the user to other PCs. This is intended.
- Encryption at rest relies on Windows per-user folder permissions; turning on
  **BitLocker** (free, built into Windows) is recommended. SQLCipher was rejected for now
  because it needs native builds; it can be revisited in the Security phase.
