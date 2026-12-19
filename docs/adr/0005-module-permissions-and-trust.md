# ADR-0005: Module permissions and trust

- **Status:** Accepted (M3). Its reserved-permission table is replaced for subsystem
  services and skills by ADR-0010 (accepted 19 Dec 2026); the rest stays in force.

## Context

Later modules will want sensitive abilities: API keys, the microphone, the screen, PC
control, files. M3 has no feature that needs any of them, and the user must be able to
see what each module is allowed to do.

## Decision

A module lists the permissions it needs in its manifest. The kernel decides **once**,
during validation, using only that list (`nova.core.permissions.decide`). The result is
fixed for the module's lifetime and shown by `nova --diagnose`.

| Permission | M3 decision |
|---|---|
| `storage.own` | granted: the module's own namespaced storage |
| `network` | granted but **declared only**: recorded and shown, not enforced in M3 |
| `secrets` | **reserved: always denied** |
| `microphone` | **reserved: always denied** |
| `screen` | **reserved: always denied** |
| `pc_control` | **reserved: always denied** |
| `filesystem` | **reserved: always denied** |
| anything else | unknown: denied |

- A module that requests a reserved or unknown permission is **invalid**: it is never
  instantiated, its state is `FAILED` with the reason, and modules that need it are
  `BLOCKED`.
- **Nothing can grant a reserved permission**: there is no config key, environment
  variable or database setting for permissions. A `permissions` key under
  `[modules.<name>]` is rejected as a config error.
- Module storage is strictly namespaced: keys are `module:<name>:<key>` with `<key>`
  matching `[a-z0-9][a-z0-9._-]{0,127}`, so a module cannot form a key in another
  module's namespace or reach core settings such as `kernel:module_enabled:*`. Values
  containing secrets are refused, as for all settings.
- Modules may import only the public kernel API (`nova.core.module`, `events`,
  `registry`, `permissions`, `errors`). They may not import each other, `sqlite3`,
  `socket`, `subprocess`, `ctypes`, `keyring`, storage, the secret store, `nova.ai` or
  `nova.ui`, or touch private attributes of kernel objects. Architecture tests enforce
  this.
- No dynamic loading anywhere in NOVA (`import_module`, `__import__`, entry points,
  `pkgutil`, `exec`/`eval`...): the module list is explicit code.

## Trust model and limitations

These checks run inside the same Python process as the module. They are **in-process
misuse guards, not a security boundary** or sandbox. Code in the same process can always
get around them (for example through `gc`, `ctypes` or by building a `PermissionSet`
object directly); a test documents this. They exist to catch honest mistakes and make
intent visible and reviewable.

Real protection comes from what NOVA *loads*: only its own built-in modules, reviewed in
this repository, with no third-party plugin mechanism. If third-party modules are ever
considered, they would need real isolation (a separate process with its own permissions)
and a new ADR.

## Consequences

- Granting a reserved permission later is a deliberate code change with its own ADR,
  tests and user-visible consent design, never a configuration switch.
- `nova --diagnose` shows each module's permissions, so the user can always see them.
