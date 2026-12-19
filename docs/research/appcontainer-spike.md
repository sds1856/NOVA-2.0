# L5 research: running workers in an AppContainer (ADR-0011)

- **Status:** desk study, 19 Dec 2026 (M8.4). **No experiment has been run yet.**
- **Claims:** none. Nothing in NOVA uses AppContainers, and no test asserts protection
  from one (plan test N6). This report lists what would have to be proven first.
- **Decision:** deferred to M14 (threat model), as ADR-0011 says.

## Why look at it

Standard mode (L1-L3) detects network use but cannot prevent it, and Hardened mode (L4)
needs administrator rights once. An AppContainer is a Windows sandbox that a normal user
can create without administrator rights. A process in an AppContainer that is given no
network *capabilities* is meant to be denied network access by Windows itself. If that
holds for NOVA's workers, it would be OS-level prevention without a UAC prompt.

## How it would work (to be verified)

1. NOVA creates an AppContainer profile once (`CreateAppContainerProfile`, userenv.dll).
2. Each worker starts with that container's security capabilities
   (`PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` in an extended startup-info block),
   with no `internetClient`, `internetClientServer` or `privateNetworkClientServer`
   capability.
3. The worker can read only what is explicitly shared with the container's SID, so the
   worker binary and the models folder need ACL entries for it.

Python's `subprocess` cannot pass that attribute. Starting such a worker needs a
ctypes start-up path, which would change the Process Supervisor's design (today `Popen`
is the only way NOVA starts a worker). Whether that is worth it is part of the decision.

## Open questions an experiment must answer

| # | Question | Why it matters |
|---|---|---|
| Q1 | Does a capability-less AppContainer process fail TCP connect and UDP send to an external address (192.0.2.1) at once? | The core claim; it needs a test like N4 |
| Q2 | Can NOVA (outside the container) connect to `llama-server` listening on `127.0.0.1` inside the container, or does Windows loopback isolation block it? Is a loopback exemption needed, and what would that open? | `llama-server` is reached over loopback (M8.5) |
| Q3 | Are name lookups for the container through the DNS Client service blocked, or do they still leave? | The DNS gap of L3 and L4 |
| Q4 | Can the worker read the model file and its own DLLs after the ACL grants, without granting more than that? | File access and least privilege |
| Q5 | Do the Job Object limits (kill on close, memory, CPU) still apply together with the container? | F5's lifetime guarantees must not be lost |
| Q6 | Does it work on Windows 10 22H2 and Windows 11, from a standard user account, with no administrator step? | Supported systems |
| Q7 | Does `llama-server`'s CPU speed change inside the container? | The benchmark (M8.5) |
| Q8 | What does a "Less Privileged AppContainer" (LPAC) change for Q1-Q4? | A stricter variant |

## Proposed experiment (not run)

A throw-away script under `scripts/spikes/` (never shipped in NOVA's package), run in
Windows CI and once on the owner's PC by choice:

1. Create a test AppContainer profile; start a copy of `curl.exe` in it with no
   capabilities; repeat N4's TCP and TFTP attempts against 192.0.2.1 (Q1).
2. Start a small loopback server in the container and connect to it from outside (Q2).
3. Ask the contained process to resolve a name in the reserved `.invalid` domain and look
   for the query (Q3).
4. Grant read access to one folder and check that a second folder stays unreadable (Q4).
5. Put the contained process in a Job Object and close the job (Q5).
6. Delete the profile afterwards.

## Until then

NOVA's network modes stay exactly as ADR-0011 section 2a states: Standard (detection,
not a guarantee) and the optional Hardened mode (Windows Firewall rules). Settings and
the security guide do not mention AppContainers as a protection.
