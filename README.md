# NOVA 2.0

A modular, privacy-first personal AI desktop assistant for Windows.

> **Status:** Phase 01 - Foundation, milestone **M1 (project scaffold)**.
> The app starts and reports its version. The desktop UI, AI providers and modules come in later milestones.

## Principles

- **Zero paid services, permanently.** No paid APIs, subscriptions, software, hosting, credit-card trials or auto-upgrades. Free and open-source tools only.
- **Hybrid AI.** Free cloud AI providers sit behind a swappable provider interface. Local AI is optional. NOVA never depends on a single provider.
- **Local-first data.** Settings, history and memory stay on your PC. API keys go in Windows Credential Manager, never in files or source code.
- **Works offline.** Core desktop features keep working without internet.
- **Modular.** The core knows nothing about specific AI providers. Features plug in as modules.

## Requirements

- Windows 10 or 11 (64-bit)
- [uv](https://docs.astral.sh/uv/) (free, open source). uv installs Python 3.12 for you if needed.
- Git (optional, for version control)

## Quick start (Windows PowerShell)

```powershell
# 1. Install uv (one time)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# 2. From the project folder: create the environment and install locked dependencies
uv sync

# 3. Run NOVA
uv run nova
# or
uv run python -m nova
```

## Development

```powershell
uv run pytest               # tests
uv run ruff check .         # lint
uv run ruff format .        # format
uv run pyright              # strict type check
```

## Project layout

```
src/nova/
  app.py            bootstrap / entry point
  core/             kernel: config, logging, events, registry, modules (provider-agnostic)
  ai/               provider interface, router, fallback chain
    providers/      one adapter per provider
  modules/          features (chat; later voice, memory, vision, PC control)
  ui/               PySide6 desktop UI
tests/              unit, integration, ui, contract, fixtures
config/             shipped defaults (never secrets)
docs/               architecture notes and decision records (ADRs)
```

## Dependencies and licenses

| Package | Purpose | License |
|---|---|---|
| PySide6-Essentials (+ shiboken6) | Desktop UI toolkit (Qt 6) | LGPL-3.0 |
| ruff *(dev)* | Lint and format | MIT |
| pyright *(dev)* | Static type checking | MIT |
| nodejs-wheel-binaries *(dev, via pyright)* | Bundled Node.js runtime for pyright | MIT |
| pytest *(dev)* | Testing | MIT |
| uv / uv_build *(tool)* | Environment, lockfile, build backend | MIT or Apache-2.0 |

## Roadmap (Phase 01)

M1 Scaffold -> M2 Core services -> M3 Kernel -> M4 Desktop shell -> M5 AI layer -> M6 Cloud adapters -> M7 Chat and settings -> M8 Hardening and `v0.1.0`
