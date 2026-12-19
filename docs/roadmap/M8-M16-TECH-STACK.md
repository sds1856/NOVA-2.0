# NOVA 2.0: M8-M16 Technology Stack, Licences and Hardware Feasibility

Status: **PLANNING ONLY.** Nothing here is added to `pyproject.toml` yet. Each
dependency is added only in its milestone, after its ADR, with a licence check.
Revision 2 applies the owner's review: the licensing policy in
[ADR-0012](../adr/0012-third-party-licensing.md), provisional performance figures, and
Windows 10/11 testing.

**Licence verification:** each licence below was checked from memory or from public
sources on 18 Dec 2026. Licences change: the Piper engine moved from MIT to GPL in 2025,
and some model sizes in a family carry different licences from the rest. Each milestone
therefore re-checks the exact LICENSE file of the exact version and model it adopts, and
records it in `THIRD_PARTY_LICENSES` (planned for M16). Licence statements in this table
are **planning notes, not legal conclusions**. Under ADR-0012:
- running a GPL program as a separate executable does **not** by itself remove the GPL's
  obligations;
- strong-copyleft and restricted licences need a written review and the owner's approval
  before anything is bundled or offered for download.

**Cost:** everything listed is free of charge. Nothing needs an account, a key, billing or
a trial, except optional cloud AI services, which already exist (M6), are free-tier only
and opt-in.

## 1. Target hardware

| Part | Spec | What it means |
|---|---|---|
| CPU | Intel Core i7-6700 (Skylake, 4 cores / 8 threads, 3.4-4.0 GHz, AVX2 + FMA, no AVX-512) | llama.cpp, CTranslate2 and ONNX Runtime all have AVX2 kernels. Use 4 threads for inference (physical cores) so the desktop stays responsive. |
| RAM | 24 GB (assumed DDR4 dual channel) | Room for a 4B model (about 3 GB), STT (about 0.5-1 GB) and OCR together. LLM speed is limited by memory bandwidth, not by size. |
| GPU | Intel HD Graphics 530 (Gen9, shared memory) | **Not used for inference in the plan.** llama.cpp's Vulkan backend and OpenVINO can run on Gen9, but with shared memory they rarely beat the CPU. They may be tried later as an experiment, never required. |
| OS | Windows 10 Pro | No Snap Layouts flyout (Windows 11). Windows OCR and OneCore voices are available. Microsoft ended Windows 10 support on 14 Oct 2025, and the one-year consumer Extended Security Updates programme ended in Oct 2026. So the target OS probably no longer receives security fixes (risk R-R3). NOVA keeps Windows 10 compatibility where technically feasible. **Windows 11 is tested
explicitly** (acceptance gate G13): GitHub's `windows-latest` runner is Windows *Server*,
not Windows 11, so the plan uses a free Windows 11 evaluation virtual machine. Note: the
i7-6700 (6th generation) is not on Microsoft's supported-CPU list for Windows 11, so this
PC may not be able to run Windows 11 at all. The security limits of an unsupported
Windows 10 are documented in the security guide (R-R3). |

### Expected performance: **provisional estimates only**

Every figure below is a rough expectation, not a measurement. M8.5 benchmarks Qwen3-1.7B
and Qwen3-4B on the owner's i7-6700 / 24 GB / CPU-only PC, measuring RAM, CPU,
first-token latency and generation speed. Defaults are chosen only after the owner sees
those results.

| Workload | Option | Rough expectation on the i7-6700 | Verdict |
|---|---|---|---|
| LLM reply, 1.5-2B model Q4 | Qwen3-1.7B / Qwen2.5-1.5B | about 12-20 tokens/s generation; short prompts start in 1-3 s | **Good** for intent, short answers, JSON. **Always kept as a practical fallback.** |
| LLM reply, 3.8-4B model Q4 | Qwen3-4B / Phi-4-mini | about 6-10 tokens/s; a 1 000-token context may take 10-30 s before the first token | **Candidate** chat model, **not mandatory**. Becomes the default only if the benchmark shows it is responsive enough; otherwise the 1.7B model is the default. |
| LLM reply, 7-8B Q4 | Qwen2.5-7B / Llama-3.1-8B | about 3-5 tokens/s; long first-token delays | Optional "slow, better quality" mode only |
| LLM 13B and up | — | about 1-2 tokens/s | **Not supported** (documented limitation) |
| Speech-to-text, English | faster-whisper `base` int8 | well faster than real time | **Good** |
| Speech-to-text, Hindi | faster-whisper `small` int8 | around real time or slower for long clips; moderate accuracy | **Usable** for short commands; `medium` is too slow for interactive use |
| Speech-to-text, light | Vosk small models (English, Hindi) | real time, streaming, low CPU; lower accuracy | Fallback |
| Text-to-speech | Windows voices | instant, negligible CPU | **Default** |
| Text-to-speech | Piper (medium voice) | faster than real time on CPU | Optional |
| Wake word | openWakeWord | a few % of one core, continuously | Opt-in only (breaks the 2 % idle budget by design) |
| VAD | Silero (ONNX) | under 1 ms per 30 ms frame | **Good** |
| OCR, one screenshot | Windows OCR / RapidOCR | about 0.3-2 s | **Good** |
| Image description | small VLM (moondream2 / SmolVLM, GGUF) | tens of seconds per image | Optional "slow" feature |
| Embeddings | multilingual-e5-small (ONNX) | milliseconds per sentence | **Good** |
| Vector search | numpy brute force | under 50 ms for 50 000 vectors of 384 dimensions | **Good**; no vector database needed |

## 2. Evaluation of the proposed technologies

| Technology | Licence | Use in NOVA | Decision |
|---|---|---|---|
| Python 3.12, uv | PSF / MIT-Apache | exists | Keep |
| PySide6 (Essentials) | LGPL-3.0 | exists; Qt capture (`QScreen.grabWindow`), clipboard (`QClipboard`) and audio could avoid new dependencies | Keep. Prefer Qt features over new libraries. PySide6-Addons only if needed (multimedia), since the architecture rule bans it today. |
| SQLite (+ FTS5) | Public domain | exists; memory search via FTS5 | Keep |
| PostgreSQL | PostgreSQL licence | — | **Not needed.** A single user on one machine with WAL SQLite is enough; a server adds an install, a service, ports and backups. Rejected unless a concrete need appears. |
| **llama.cpp** (`llama-server` binary) | MIT | local LLM runtime (M8), embeddings and multimodal option | **Adopt** as a supervised child process; reuses the existing OpenAI-compatible adapter. No Python native build. |
| llama-cpp-python | MIT | in-process alternative | Not adopted: native wheels for CPU on Windows are fragile, and a crash would take down NOVA. |
| **Ollama** | MIT | optional: use the user's own Ollama install if present | **Optional discovery only, never required.** Its Windows app runs a background service and checks for updates itself, which is outside NOVA's privacy control (documented). |
| **whisper.cpp** | MIT | STT alternative | Candidate. A binary worker like llama.cpp. |
| **faster-whisper** (+ CTranslate2) | MIT / MIT | STT (M9) | **Preferred.** pip wheels for Windows CPU, int8, good speed; weights MIT. Runs in the STT worker process. |
| Vosk | Apache-2.0 (models vary; check each) | light streaming STT, Hindi small model | Fallback option |
| Silero VAD | MIT | voice activity detection | **Adopt** (ONNX, tiny) |
| openWakeWord | code Apache-2.0; **pre-trained models CC BY-NC-SA 4.0 (non-commercial)** | wake word | **Opt-in only, for the owner's personal use.** Never in a distributable build without explicit licence approval (ADR-0012). A custom "Hey NOVA" model trained from data with a clear licence is the alternative. |
| Porcupine (Picovoice) | needs an AccessKey / account | — | **Rejected** (account and commercial terms) |
| **Piper TTS** | maintained `piper1-gpl`: **GPL-3.0**; archived `rhasspy/piper`: MIT; espeak-ng (phonemes): GPL-3.0; **each voice has its own licence** | optional natural voice | **Not bundled and not offered for download** until its exact engine, espeak-ng, each voice, and the distribution model are reviewed and approved (ADR-0012). A separate executable does not by itself remove GPL obligations. |
| Windows OneCore / SAPI voices | part of Windows | default TTS, Hindi voices where installed | **Adopt as default.** Free and offline. |
| Kokoro-82M | weights Apache-2.0 (G2P may use espeak-ng, GPL) | natural TTS candidate | Evaluate in M9 only after the same licence review (its phonemizer may be GPL) |
| sounddevice (+ PortAudio) | MIT / MIT-style | microphone and speaker streams | **Adopt** in `nova.platform.audio` only (narrows the M4 ban) |
| **ONNX Runtime** | MIT | VAD, wake word, OCR (RapidOCR), embeddings | **Adopt** once (M9), shared |
| **OpenCV** (`opencv-python-headless`) | Apache-2.0 (4.5+); bundled FFmpeg LGPL | image preprocessing and template matching | **Only if needed** in M10 (about 40 MB). Qt and numpy cover most needs. |
| RapidOCR (onnxruntime) | Apache-2.0 (PaddleOCR models Apache-2.0) | OCR | Candidate (pip, offline after download) |
| Windows.Media.Ocr (via PyWinRT `winrt-*` packages, MIT) | part of Windows | OCR | **Preferred first**: no model download; uses installed language packs |
| Tesseract | Apache-2.0 | OCR, Hindi (`hin`) | Fallback (separate installer; heavier for the user) |
| UI Automation (comtypes MIT / `uiautomation` Apache-2.0 / pywinauto BSD-3) | as stated | UI element detection, window control | **Adopt one** in M10 (comtypes is the smallest; NOVA's tests already use UIA through PowerShell) |
| pywin32 | PSF | Win32 windows and shell | Optional; plain ctypes in `nova.platform` is preferred |
| psutil | BSD-3 | resource governor | **Adopt** (M8) |
| numpy | BSD-3 | vectors, audio buffers | **Adopt** (M9 or M12; faster-whisper brings it anyway) |
| scikit-learn | BSD-3 | intent classifier | **Not adopted.** About 30 MB plus SciPy. Rules plus a small LLM with a JSON grammar cover intent, and embeddings with nearest-neighbour search cover similarity. |
| sqlite-vec | MIT / Apache-2.0 | vector index | Only if numpy brute force becomes too slow (unlikely below 50 000 items) |
| Embedding models: multilingual-e5-small / all-MiniLM-L6-v2 | MIT / Apache-2.0 | memory search (Hindi + English needs multilingual) | **Adopt** multilingual-e5-small (verify the licence at download) |
| send2trash | BSD-3 | file deletes go to the Recycle Bin | **Adopt** (M11) |
| Playwright | Apache-2.0 (downloads its own Chromium) | safe browser automation | **Optional, off by default** (large, network). The default browser skill only opens URLs. |
| cryptography | Apache-2.0 / BSD | encrypted backups; Ed25519 update signatures (minisign format) | **Adopt** (M14/M16) |
| minisign | ISC | release signing on the build side | Build tool only |
| pip-audit | Apache-2.0 | dependency vulnerability check in CI | **Adopt** (M14), CI only (it queries the free OSV database) |
| PyInstaller | GPL-2.0 with bootloader exception (fine for any app) | freeze NOVA | **Preferred** for M16 |
| Nuitka | Apache-2.0 | alternative freezer | Fallback if antivirus or startup results are better |
| Inno Setup | Inno Setup licence (free, including commercial) | installer and uninstaller | **Preferred** (M16) |
| NSIS / WiX | zlib / MS-RL | installer alternatives | Not chosen |

### Local language models (weights are separate from the runtime)

| Model | Size | Licence (must be verified for the exact files before entering the catalogue) | Role |
|---|---|---|---|
| Qwen3-1.7B (Q4_K_M GGUF) | about 1.1 GB | Apache-2.0 (expected; to verify) | benchmarked in M8.5; intent, JSON, short answers; practical fallback |
| Qwen3-4B (Q4_K_M) | about 2.5 GB | Apache-2.0 (expected; to verify) | benchmarked in M8.5; chat and planning candidate (not mandatory) |
| Phi-4-mini-instruct (3.8B) | about 2.4 GB | MIT (expected; to verify) | alternative candidate |
| Qwen2.5-1.5B / 7B Instruct | about 1 / 4.7 GB | Apache-2.0 | alternatives (note: **Qwen2.5-3B is under the non-commercial "qwen-research" licence**; not in the default catalogue) |
| Llama 3.x | various | Llama Community Licence (free, but not open source; has use restrictions) | Not in the default catalogue; the user may add one with a warning |
| Gemma 3 | various | Gemma Terms of Use | Same as Llama |
| moondream2 / SmolVLM (vision) | about 1-2 GB | Apache-2.0 | optional image description (M10) |

Hindi: Qwen3 is multilingual, and Hindi quality from small models is only fair. M8.10
will measure it with a small Hindi and English test set. Answers can be
English-first, with Hindi replies offered as "best effort".

## 3. Features that need optional hardware or explicit network access

| Feature | Needs | Default |
|---|---|---|
| Any model, voice pack or binary download | network, once, after the user approves (host, size and licence shown) | nothing is downloaded |
| Cloud AI (exists, M6) | network and a free-tier key | off |
| Microphone input, wake word | a microphone; the `microphone` permission | push-to-talk off until set up; wake word off |
| Speaker output | speakers or headphones | text only until enabled |
| Second monitor, mixed DPI | extra hardware | — |
| Snap Layouts | Windows 11 | — |
| Browser automation (Playwright) | a large download, and network for the sites visited | off |
| Update check | network to GitHub Releases, when the user presses it | off |
| Connectivity probe (exists) | configured targets | off |
| GPU acceleration | a discrete GPU (none on the target PC) | not used |

## 4. Dependencies that will **not** be added

- Any vendor AI SDK (`openai`, `anthropic`, `google-genai`, ...). The existing httpx
  adapter covers every OpenAI-compatible endpoint, including local `llama-server`.
- Paid speech, OCR, vision or wake-word services (Azure, Google Cloud, AWS, Picovoice).
- Telemetry or crash-reporting services (Sentry etc.). Diagnostics bundles are local and
  redacted, and shared only by the user.
- Electron or web frameworks for the UI (the Qt UI stays).
- PostgreSQL, Redis, Docker or any background server for NOVA's own data.
