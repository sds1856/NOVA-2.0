# ADR-0014: Model management and downloads (catalogue, download flow, pinned binaries)

- **Status:** Proposed (M8.1). Awaits the owner's acceptance. Depends on ADR-0010
  (consent: each download needs a `network.host` grant), ADR-0011 (worker processes) and
  ADR-0012 (licensing).
- **Plan:** [M8 implementation plan](../roadmap/M8-IMPLEMENTATION-PLAN.md), step M8.4.

## Context

M8's local AI needs files that NOVA does not ship: a `llama-server` binary and one or
more GGUF models of about 1-4 GB each. Downloading them is network traffic, uses disk
space, and brings in third-party licences. NOVA's rules allow network traffic only when
the user authorizes it, and every licence must be verified for the exact file
(ADR-0012).

## Decision

### 1. A reviewed catalogue in the repository

A catalogue file, `catalogue.toml` in the `nova.platform` package (added in M8.4), lists
every file NOVA may download. For each **exact
file** it records: name, kind (`llm`, `binary`; later `stt`, `tts`, `ocr`, `embed`, `vad`,
`wake`), revision, licence (checked for that revision), size in bytes, SHA-256, the RAM
needed, languages, and the https hosts it may be downloaded from (including redirect
targets). Changing the catalogue is a reviewed code change. NOVA never downloads a file
that is not in it.

### 2. Each download is approved separately

- The user starts a download from Settings > Local AI. A dialog shows the file, licence,
  host, size, free disk space and SHA-256, and needs an explicit approve action (no
  default button). Approval creates a `network.host` grant for that download only
  (ADR-0010) and is written to the audit log first.
- **Never** during unattended runs, at start-up, or as a fallback. Benchmark downloads
  follow the same rule (owner's decision 6).

### 3. Download flow

1. https only; redirects only to the hosts listed for that entry.
2. The size announced by the server must match the catalogue, and the stream is cut off
   if it grows beyond it.
3. The file is streamed into a temporary file created exclusively in the destination
   folder.
4. The SHA-256 is verified. On a mismatch the temporary file is deleted, nothing is
   installed, and the failure is audited and shown.
5. On success, an atomic replace moves it into place and the `models` table (schema v4)
   records the file, hash and install time.

**Resume** (plan test S17) is allowed only from a partial file that NOVA itself created in
that folder for the same catalogue entry, with its size and hash state recorded; any other
partial file is deleted and the download starts again. The complete file is always
verified against the SHA-256 at the end, so a damaged partial can only fail that check.

### 4. Path safety

- Catalogue file names must match `[A-Za-z0-9._-]+`: no separators, no `..`, no drive
  letters, no `:` (alternate data streams), no reserved device names (`CON`, `NUL`, ...).
- The resolved destination must stay under the models folder
  (`%LOCALAPPDATA%\NOVA\models` by default).
- The models folder and each parent up to the NOVA folder must not be a symlink,
  junction or other reparse point (checked with `lstat`). If one is, the download is
  refused and audited.
- An existing file is never followed or overwritten through a link.

### 5. Pinned binaries and use

- `llama-server` is one pinned official llama.cpp Windows CPU x64 release (MIT). Its
  SHA-256 is checked **before every start**, not only after download (ADR-0011).
- Models are loaded on demand and unloaded after an idle time (`[models] idle_unload_s`,
  default 300 s), coordinated with the Resource Governor (F3).

### 6. Not in M8

- **Ollama discovery is deferred** (owner's decision 3). NOVA does not contact an Ollama
  installation.
- User-chosen model folders are a later option.
- No automatic updates of models or binaries.

## Consequences

- No file reaches the PC without the user approving that exact file, and every file is
  verified against a pinned hash.
- Adding a model means a reviewed catalogue change, including its licence for that
  revision.
- Large downloads take time and disk space; the dialog shows both before anything starts.

## Tests

The plan's section 9, items S13-S20: path traversal in names (including reserved device
names and Unicode look-alikes), symlinks, junctions and reparse points on the folder or
its parents, a hash mismatch (file deleted, nothing installed), a size mismatch or
truncated download, resume only from a verified partial, a redirect to an unlisted host,
worker command lines with URL or download options refused, a download refused without
a grant or during an unattended run, the audit entries for each case, and the binary
hash check before start. CI uses a local fake server only and never downloads a model.
