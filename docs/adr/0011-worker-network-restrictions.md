# ADR-0011: Worker processes and network restrictions

- **Status:** Proposed. **Conditionally accepted** by the owner on 18 Dec 2026, pending
  corrections (revision 2 of this ADR, below) and the numbering reconciliation in
  [INDEX.md](INDEX.md). Final acceptance happens in M8.1.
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

### 2. Layers: prevention versus detection

**No layer, and no combination of L1-L3, guarantees that a worker sends zero network
traffic.** Only L4 (and L5, if research proves it) prevents traffic at the OS level.

| Layer | Kind | What it does | Applies to | Does **not** cover |
|---|---|---|---|---|
| L1 Design | **Prevention by construction, for honest code only** | Workers have no network code paths. IPC uses stdin/stdout pipes. `llama-server` gets a fixed argument list; the builder refuses URL and download options (`-hf`, `--hf-*`, `--model-url`). Binaries are pinned by SHA-256 and checked before every start. | all workers | a binary that contains network code anyway (a bug, a compromised build, a future version) |
| L2 Python audit hook | **Prevention inside Python only** | `sys.addaudithook` blocks `socket.connect`, `getaddrinfo` and similar calls to anything but loopback (proven in the M7 probe) | NOVA's own **Python** workers | native code and C extensions; **does not apply to `llama-server` at all** (a native program) |
| L3 Connection monitor | **Detection and response, not prevention** | Every 2 s, the Process Supervisor lists each worker's sockets (psutil, using Windows' TCP and UDP tables). Any non-loopback TCP connection or non-loopback UDP endpoint kills the worker at once, writes an audit record, marks the subsystem as failed, and blocks that worker after a repeat until the user acts. | all workers | the **sampling gap** (below); DNS lookups made for the worker by the Windows DNS Client service, which are attributed to that service, not to the worker |
| L4 Windows Firewall rules | **Prevention at OS level** | Outbound **block** rules for each worker executable path. Offered only as the optional "Harden network" step, with the rules listed first, explicit consent in NOVA, then **one Windows UAC prompt**. Verified after creation; removable. | each listed executable | a disabled firewall or deleted rules (checked at every start and reported); DNS queries made by the DNS Client service on a worker's behalf |
| L5 AppContainer | **Research only, until proven** | Starting workers without network capabilities | to be determined | everything: **no claim is made** until an M8 spike and an M14 decision prove it |

**The L3 sampling gap.** L3 looks every 2 s. These can happen entirely between two looks:
- a connection that opens, sends data and closes within that time;
- a single UDP datagram;
- a short burst on a socket that is already closed.

Data could leave in that window. L3 makes any *lasting* connection visible and stops it;
it cannot prove that nothing was sent.

### 2a. Enforcement modes shown to the user

| Mode | Layers | What NOVA claims |
|---|---|---|
| **Standard** (default) | L1, L2 (Python workers), L3 | "Workers are built and checked to make no network connections. NOVA watches for connections and stops any worker that makes one. This is detection, not a guarantee." |
| **Hardened** (optional; needs admin once) | L1-L4 | "Windows Firewall blocks these programs from the network." Rules are verified at every start; if they are missing, NOVA falls back to Standard and says so. |

### 3. Honest statement of the limits (shown in Settings and in the security guide)

- In Standard mode, **nothing at OS level stops a worker binary from connecting out**.
  NOVA relies on vetted, hash-pinned binaries (L1), blocking in Python (L2, Python workers
  only), and detection with a kill (L3, which has a sampling gap).
- Even in Hardened mode, name lookups through the Windows DNS Client service are not
  blocked by per-program firewall rules. A compromised worker could leak small amounts of
  data through DNS queries.
- Malware running as the same Windows user is out of scope; it does not need NOVA's
  workers to reach the network.
- The `127.0.0.1` server of `llama-server` is reachable by other programs of the same
  user. It requires a per-session random API key, NOVA checks that the listening socket
  belongs to its own child process (the PID check), and the server runs only while it is
  needed.

### 4. Zero-network default kept

With default settings, NOVA starts no worker and opens no external connection (the
existing M7 network audit is extended to workers). The Windows verification script
checks every NOVA process and every worker for external connections, as it already does
for NOVA itself.

## Consequences

- M8 implements L1-L3 in the Process Supervisor, offers L4 as an optional step with its
  own tests (rule creation, a verification connection that must fail, removal), and runs
  the L5 AppContainer spike.
- **Tests for every claimed mode.** They use only the documentation-only address
  `192.0.2.1` (TEST-NET-1), so no real internet host is contacted.
  - **Standard mode:**
    - the command builder refuses URL and download options;
    - the Python audit hook makes a Python worker's external `connect` fail at once;
    - a native test worker that holds an external TCP connection attempt is detected,
      killed and audited within one sampling interval plus a tolerance;
    - a test that opens and closes a connection between samples **documents** the gap (it
      checks that the limit is real, not that it is closed).
  - **Hardened mode** (Windows CI with admin rights; the owner's PC only by choice): with
    the rules in place, a worker's TCP connect and UDP send fail at once with an OS error;
    removing a rule is detected at the next start, and the status falls back to Standard.
  - **AppContainer:** no test asserts L5 protection until the research proves it.
- The limits in section 3 appear in the security guide (M16) and the threat model (M14).
