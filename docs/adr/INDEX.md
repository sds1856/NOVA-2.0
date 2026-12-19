# Architecture Decision Records: index and numbering

This index is the **single source of truth for ADR numbers**. A number, once given to an
accepted ADR, is never reused or changed. A superseded ADR keeps its number and file,
and its status says what replaces it.

## Accepted (unchanged; never renumbered)

| ADR | Title | Status |
|---|---|---|
| [0001](0001-local-data-location.md) | Local data location | Accepted (M2) |
| [0002](0002-secret-storage.md) | Secret storage | Accepted (M2) |
| [0003](0003-connectivity-privacy.md) | Privacy-first connectivity monitoring | Accepted (M2) |
| [0004](0004-kernel-and-modules.md) | Kernel, event bus, module lifecycle and bounded exit | Accepted (M3) |
| [0005](0005-module-permissions-and-trust.md) | Module permissions and trust | Accepted (M3). Its reserved-permission table would be replaced for subsystem services by ADR-0010 once that ADR is accepted; the rest of ADR-0005 stays in force. |
| [0006](0006-desktop-shell.md) | Desktop shell | Accepted (M4) |
| [0007](0007-ai-layer.md) | AI layer | Accepted (M5) |
| [0008](0008-cloud-ai-adapters.md) | Cloud AI adapters | Accepted (M6) |
| [0009](0009-chat-integration.md) | Chat integration | Accepted (M7) |

## Proposed (owner's conditional acceptance on 18 Dec 2026, pending corrections; final acceptance in M8.1)

| ADR | Title |
|---|---|
| [0010](0010-consent-gated-permissions.md) | Consent-gated permissions and the Permission Broker |
| [0011](0011-worker-network-restrictions.md) | Worker processes and network restrictions |
| [0012](0012-third-party-licensing.md) | Third-party software, model and voice licensing |

## Proposed in M8.1 (awaiting the owner's acceptance)

| ADR | Title |
|---|---|
| [0013](0013-ai-brain.md) | AI Brain (BrainService, labels, intent and planner contracts, model selection) |
| [0014](0014-model-management.md) | Model management and downloads (catalogue, download flow, pinned binaries) |

## Reserved for M8-M16 (not written yet)

| ADR | Title | Milestone |
|---|---|---|
| 0015 | Voice | M9.1 |
| 0016 | Vision | M10.1 |
| 0017 | Skills | M11.1 |
| 0018 | Memory | M12.1 |
| 0019 | Automation | M13.1 |

M14-M16 ADRs take the next free numbers when they are needed.

## Numbering history (reconciliation)

Roadmap revision 1 (commit `81da970`) used a **different, never-adopted** numbering for
ADRs that did not exist yet. No ADR file was ever written under those numbers, and no
accepted ADR was affected. Revision 2 (`a951749`) introduced the numbering above. The
mapping, for anyone reading the older commit:

| Topic | Revision 1 (`81da970`, superseded) | Current |
|---|---|---|
| AI Brain | 0010 | **0013** |
| Consent-gated permissions | 0011 | **0010** |
| Worker processes and network | 0012 | **0011** |
| Licensing | none | **0012** |
| Model management | 0013 | **0014** |
| Voice | 0014 | **0015** |
| Vision | 0015 | **0016** |
| Skills | 0016 | **0017** |
| Memory | 0017 | **0018** |
| Automation | 0018 | **0019** |

Every planning document at or after `a951749`, the M8 implementation plan, and the
ADR files themselves use the current numbering. `tests/unit/test_docs_adr_refs.py` (M8.1)
fails the build if a document, source file or script cites an ADR number that is not in
this index, if a citation's topic word does not match the title listed here, if an ADR
file's number, title or status disagrees with this index, or if an accepted ADR's file
name changes. The numbering history table above is exempt from the topic check.
