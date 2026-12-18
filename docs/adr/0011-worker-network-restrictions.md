# ADR-0011: Worker processes and network restrictions

- **Status:** Proposed (M8-M16 planning, branch `m8-m16-planning`). Takes effect when the
  owner accepts it at the start of M8.
- **Related:** ADR-0003 (connectivity and privacy: zero traffic by default), ADR-0010
  (permissions), [M8-M16-ARCHITECTURE.md](../roadmap/M8-M16-ARCHITECTURE.md) F5.

## Context

M8-M11 run native runtimes outside NOVA's Python process:

- `llama-server` (LLM);
- speech-to-text;
- text-to-speech (optional);
- OCR;
- the skill host.

Separate processes contain crashes and let NOVA enforce memory and CPU limits.
**Windows Job Objects provide process lifetime and resource management only. They do not
isolate the network.** A worker in a Job Object can open any connection that its user
account can. The zero-network-by-default rule must therefore be enforced, or its limits
stated plainly, by other means.

## Decision

### 1. Who may use the network at all

| Process | External network | Loopback |
|---|---|---|
| NOVA main process | only for actions the user configured and authorized: cloud AI (M6), an approved model download (ADR-0010 `network.host`), "Check for updates" pressed by the user, connectivity probes the user configured | yes (to its own workers) |
| `llama-server` | **never** | listens on `127.0.0.1` only |
| STT, TTS, OCR, wake-word and embedding workers | **never** | no (pipes only) |
| Skill host | **never** in M11. The optional browser skill (Playwright) would be its own worker with user-approved domains, and it is off by default. | no (pipes only) |

No worker receives unrestricted network access. Downloads are performed by the main
process's Model Manager and never by a worker. Workers are never started with arguments
that make them fetch anything; for example, llama.cpp's `-hf` and `--model-url` options
are banned by a test of the command builder.

### 2. Layers of enforcement

| Layer | What it does | Prevents or detects | Availability |
|---|---|---|---|
| L1 Design | Workers have no network code paths; IPC uses stdin/stdout pipes; `llama-server` gets a fixed argument list with no URL options; binaries are pinned by SHA-256 | prevents by construction (for honest code) | always |
| L2 Python audit hook | Our own Python workers install `sys.addaudithook` that blocks `socket.connect`/`getaddrinfo` to anything but loopback (proven in the M7 probe) | prevents in Python code; **native extensions can bypass it** | always (Python workers) |
| L3 Connection monitor | The Process Supervisor lists each worker's sockets every few seconds (`GetExtendedTcpTable`/`GetExtendedUdpTable` through psutil). Any non-loopback TCP connection, or any UDP endpoint that is not loopback, kills the worker at once and records it in the audit log; the subsystem is shown as failed; a repeat disables that worker until the user acts. | **detects and stops**, after the fact (a short connection or a single UDP packet can slip through between samples) | always |
| L4 Windows Defender Firewall rules | Outbound **block** rules per worker executable path. Creating them needs administrator rights, so NOVA offers it only as an explicit, optional "Harden network" step (one UAC prompt, rules listed before they are applied, removable). The rules are verified by a test connection from each worker that must fail. | **prevents at OS level** | optional; needs admin once; the firewall must be on |
| L5 AppContainer (research) | Start workers in an AppContainer without the `internetClient` capabilities: OS-level network denial without admin rights. Pipes still work; loopback servers do not without an admin exemption, so `llama-server` would need pipe-based IPC. | prevents at OS level | **spike in M8, decision in M14**; not promised |

### 3. Honest statement of the limits (shown in Settings and in the security guide)

- Without L4 (or L5 if adopted), **nothing at OS level stops a worker binary from
  connecting out**. NOVA relies on vetted, hash-pinned binaries (L1), blocking in Python
  (L2) and detect-and-kill (L3).
- L3 is sampling. It cannot guarantee that zero packets leave.
- Malware running as the same Windows user is out of scope; it does not need NOVA's
  workers to reach the network.
- The `127.0.0.1` server of `llama-server` is reachable by other programs of the same
  user. It requires a per-session random API key and runs only while it is needed.

### 4. Zero-network default kept

With default settings, NOVA starts no worker and opens no external connection (the
existing M7 network audit is extended to workers). The Windows verification script
checks every NOVA process and every worker for external connections, as it already does
for NOVA itself.

## Consequences

- M8 implements L1-L3 in the Process Supervisor, offers L4 as an optional step with its
  own tests (rule creation, a verification connection that must fail, removal), and runs
  the L5 AppContainer spike.
- Tests:
  - the worker command builder refuses URL and download options;
  - a test worker that connects out is killed and audited;
  - the audit hook blocks Python connections;
  - the L4 rules block a test connection (Windows CI with admin, and the owner's PC by
    choice).
- The limits in section 3 appear in the security guide (M16) and the threat model (M14).
