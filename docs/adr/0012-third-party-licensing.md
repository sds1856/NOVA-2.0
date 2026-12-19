# ADR-0012: Third-party software, model and voice licensing

- **Status:** Accepted (M8.1) by the owner on 19 Dec 2026 (conditionally accepted on 18 Dec 2026, numbering in
  [INDEX.md](INDEX.md)).
- **Related:** [M8-M16-TECH-STACK.md](../roadmap/M8-M16-TECH-STACK.md),
  [M8-M16-RISK-REGISTER.md](../roadmap/M8-M16-RISK-REGISTER.md) R-L1 to R-L5.

## Context

M8-M16 bring in native runtimes, model weights and voices. Their licences vary, and they
sometimes change between versions:

- The maintained Piper engine (`piper1-gpl`) is GPL-3.0; the archived `rhasspy/piper` was
  MIT.
- espeak-ng is GPL-3.0.
- openWakeWord's pre-trained models are CC BY-NC-SA 4.0.
- Qwen2.5-3B uses the "qwen-research" licence, while other Qwen2.5 sizes are Apache-2.0.

NOVA itself has no declared licence yet, and the repository is public. Licensing must
not be guessed.

## Decision

1. **No assumptions.** Running GPL software as a separate executable avoids linking, but
   it **does not remove every obligation**. Distributing GPL binaries still requires,
   among other things:
   - the licence text;
   - the corresponding source, or an offer of it;
   - notices.

   Whether a combination is "aggregation" depends on the facts. Each case is reviewed and
   documented before anything is distributed.
2. **Classes of licence:**
   - **Permissive** (MIT, BSD, Apache-2.0, ISC, zlib, PSF, public domain): may be used and
     bundled, with notices in `THIRD_PARTY_LICENSES`.
   - **Weak copyleft** (LGPL, MPL): may be used under its conditions, with dynamic linking
     and replaceability. PySide6 (LGPL-3.0) already falls here.
   - **Strong copyleft** (GPL, AGPL): **not bundled and not downloaded by NOVA** until a
     written review of that exact component and version is approved by the owner.
   - **Restricted or non-open** (CC BY-NC*, "research" licences, Llama Community Licence,
     Gemma Terms, any licence with use restrictions): **not in the default catalogue**.
     The user may add such a model manually, with a warning showing the licence. These
     are **never** part of a distributable build without explicit licence approval from
     the owner.
3. **Text-to-speech:** Windows SAPI/OneCore voices are the **default**. Piper is **not
   bundled and not offered for download** until its exact engine, its phonemizer
   (espeak-ng), each voice, and the distribution model have been reviewed and approved.
4. **Wake word:** non-commercial pre-trained wake-word models may be used only for the
   owner's personal, non-distributed use, and only if the owner opts in. They are never
   included in or downloaded by a distributable build without explicit licence approval.
   The alternative is a custom model trained from data with a clear licence.
5. **Model catalogue entries.** Each entry records:
   - the exact model and version (repository and revision or file hash);
   - the licence name and the URL of the licence text;
   - the date it was verified, and who verified it;
   - restrictions, if any.

   An entry without a verified licence for that exact version is not added.
   - Every download, including the M8 benchmark files, needs its **own** approval by the
     user. The dialog shows the licence, the host, the size and the expected SHA-256.
   - A downloaded file whose hash differs from the catalogue is deleted and never used.
6. **Dependencies:**
   - each new dependency is added with its licence noted in the milestone's ADR;
   - `uv.lock` pins versions;
   - from M14, CI runs a licence check that fails on an unapproved licence class.
7. **NOVA's own licence** is an owner decision. It must be made before the first
   distributable build (M16 at the latest), because it decides which components can be
   shipped together.

## Consequences

- The tech stack document marks Piper, openWakeWord's models and restricted models as
  "not bundled pending review".
- M16 produces `THIRD_PARTY_LICENSES` and source offers where they are needed.
- Planning statements such as "a separate executable leaves NOVA's licence unaffected"
  are withdrawn. Each case is reviewed on its facts.

## Dependency record

New runtime dependencies, as Decision 6 requires. Each licence is read from the installed
package's metadata and checked against the project's own licence file.

| Milestone | Package | Version (in `uv.lock`) | Licence | Class | Used for |
|---|---|---|---|---|---|
| M8.3 | psutil | 7.2.2 | BSD-3-Clause | Permissive | CPU and memory readings in `nova.platform.resources`, only while a local AI worker runs |
