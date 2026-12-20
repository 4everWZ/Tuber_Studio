<div align="center">

# Tuber Studio

**Self-hosted AI creative partner & VTuber workbench for Aqua (*Da-Fei-Yu* / 大肥鱼) — 4-pillar metacognitive agent, community ops, Remotion video studio, OBS live stage, and embedded Aqua Pets (0.3.0).**

English · [简体中文](README.zh-CN.md)

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=fff)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-L0--L4_DAG-009688?style=flat-square&logo=fastapi&logoColor=fff)](docs/specs/foundation/architecture.md)
[![React 19](https://img.shields.io/badge/React-19_Workbench-149ECA?style=flat-square&logo=react&logoColor=fff)](frontend/package.json)
[![Remotion](https://img.shields.io/badge/Remotion-16%3A9_%2B_9%3A16-0B84F3?style=flat-square)](docs/specs/operations/video-production.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](LICENSE)

![Da-Fei-Yu chat pet](assets/whale/talking.gif)

[Documentation Index](docs/README.md) · [Workstation Handoff](docs/handoff.md) · [Deployment Guide](docs/guides/deployment.md) · [Architecture](docs/specs/foundation/architecture.md)

</div>

---

Tuber Studio is a self-hosted creative partner for a channel owner. Ask **Aqua** to research material, keep chatting while she works, then open the private result and tell her which part to change. Studio owns the goals, sources, editions, memories, authorizations, and platform receipts, while a separate workstation gateway provides Omni inference, voice, and image generation over an API. You can also bring your own character card, artwork, and voice.

> “Help me prep for my next stream. Watch part two of this video and pick two clips I could open with. Include timestamps and sources, and keep the brief private.”

## What You Can Do

- **4-Pillar Metacognitive Self-Model & Visual Anchor**: Situational persona model (`persona/self_model.py`) with explicit source attribution, evidence boundaries, independent judgment, and optional `224px` cached OC portrait anchoring (`visual_self_anchor_enabled`) inside the immutable prompt base.
- **Everything Plugin and the T0/T1/T2 control plane** use [typed extension points](docs/specs/foundation/architecture.md), [central registration](src/tuber_studio/app/plugin_wiring.py), and per-plugin fault isolation. Chat, the workbench, and scheduled tasks share the same controls.
- **Private Research & Working Preferences**: Research video parts and public sources in isolated background runs; review excerpts with timestamps on any device. Owner-sourced preferences stay inspectable, editable, and revocable per scope. [Operator guide](docs/guides/operations.md) · [Memory design](docs/specs/foundation/memory.md)
- **Dual-Pipeline Community Operations (`discovery` / `inbox`)**: Organize Bilibili comments by thread, triage DMs and feed drafts, pick or generate illustrations via `VisualDirector`, and require explicit per-channel approval before publishing with verifiable platform receipts.
- **Remotion Video Production & OBS Live Stage**: Pluginized 16:9 / 9:16 video templates with automated script/shot binding, draggable OBS browser stage, song requests with lyrics/lip-sync, private full-duplex voice calls, and optional embedded **Aqua Pets (`0.3.0` shared runtime)** supporting local `aqua-sprite-pack` assets.

## Architecture

```mermaid
flowchart LR
    UI["Browser / OBS (Aqua Studio React 19)<br/>Embedded Aqua Pets (0.3.0) · Live Stage"] <--> Core["tuber-core (FastAPI L0–L4)<br/>Metacognitive Agent · Control Plane · SQLite"]
    Core <--> Reader["reading-worker<br/>Isolated Chromium"]
    Core <-- "OpenAI-compatible / Realtime WS / Images" --> Omni["omni-avatar-api<br/>LLM (TP=2) · CPU Duplex · TTS · ASR · Klein + LoRA"]
```

## The Aqua Ecosystem

| Repository | Role | Target Hardware |
|---|---|---|
| [**Tuber_Studio**](https://github.com/4everWZ/Tuber_Studio) | Self-hosted AI creative partner & VTuber workbench (agent, ops, OBS stage, Remotion video, embedded Aqua Pets) | Linux / Windows workstation & browser |
| [**AquaAvatar**](https://github.com/4everWZ/AquaAvatar) | Standalone Windows Tauri 2 desktop companion, WebGL 2.5D shared runtime (`0.3.0`), Blender/WebP pipeline & Jetson 32K edge chat | Windows 11 + Jetson Orin Nano 8GB |
| [**omni-avatar-api**](https://github.com/4everWZ/omni-avatar-api) | Self-hosted multimodal inference gateway (`TP=2` Qwen4-35B-A3B 262K, CPU full-duplex voice/vision, Qwen3-TTS, faster-whisper, FLUX.2-klein + LoRA) | Dual RTX 3090 Linux workstation |

## Quick Start

Install [uv](https://docs.astral.sh/uv/) and use Python 3.12 (plus Node 24 + `pnpm@10.28.1` if building `frontend/`). Run from the repository root:

```sh
uv sync --python 3.12
pnpm --dir frontend install --frozen-lockfile --ignore-scripts
pnpm --dir frontend run build
uv run python -m tuber_studio --port 8020
```

Open the [local workbench](http://127.0.0.1:8020). Direct local access opens without a management token. For remote HTTPS access, workstation Compose, and gateway setup, follow the [deployment guide](docs/guides/deployment.md) and [Deploy Compose](deploy/omni/README.md).

For Bilibili operations, configure and verify the account under **Settings → Account and permissions**, then save channel review/send permissions under operations settings. In **Settings → Character Display**, enable **Aqua Pets** and optionally load a local `rig-assets` / `aqua-sprite-pack` folder via the browser pack picker. See the [operations guide](docs/guides/operations.md) for review, recovery, and emergency stop.

## Deployment

Core runs the workbench and Agent and holds platform credentials, business data, tasks, and memory. Configure one external Omni gateway and its application credential for chat, background tasks, vision, reference speech, and image jobs (including on-demand LoRA adapters). Private calls use short-lived browser tickets. [API contract](docs/specs/foundation/omni-deployment.md)

## Project Status

| Area | Status |
| --- | --- |
| Workbench & Control Plane | The React 19 workbench and L0–L4 backend share [T0–T2 controls](docs/specs/foundation/control-plane.md). See [desktop observations](docs/specs/desktop-perception.md) and [embedded Pets](docs/guides/private-avatar-call.md) for their separate permissions. |
| Community operations | Discovery and Inbox can progress independently. [Unconfirmed submissions](docs/specs/operations/comment-operations.md) keep their original targets reserved. [QQ and WeChat](docs/specs/operations/social-transports.md) still need account-level verification. |
| Publishing | [Long-form articles](docs/specs/operations/articles.md) and [video production](docs/specs/operations/video-production.md) support drafting and review. Each format has its own publishing authorization. [Open acceptance items](docs/plans/current.md) track platform verification. |
| Live production & Games | Images and GIFs are the default (optional Live2D tested in OBS); Stardew Valley and Plants vs. Zombies run in offline simulation, while real platform broadcasts and device loops follow the active plan. |

The [documentation index](docs/README.md) links to specifications, guides, test results, and the current workstation handoff.

## Development

The FastAPI backend lives under `src/tuber_studio/` and the React 19 workbench lives under `frontend/`. Optional online song requests live in `components/song_requests/`. Use the locked project environment for checks:

```sh
uv sync --locked --group dev --python 3.12
uv run --locked python tools/ci/export_openapi.py --check
uv run --locked python tools/ci/check_style.py
uv run --locked pytest -q
pnpm --dir frontend test
```

See [Deployment & Dev Guide](docs/guides/deployment.md#提交前检查) for the full CI and `check_release_privacy.py` gate.

## Acknowledgements

Tuber Studio's original code and documentation are licensed under the [MIT License](LICENSE). Bundled third-party code, character artwork, and voice recordings retain the terms listed with their sources.

See [Codex notices](third_party/openai-codex/NOTICE) for bundled third-party materials.

We cropped, resized and animated frames from [YunYueSama’s atlas](https://github.com/YunYueSama/codex-deepseek-pet) for the six default GIFs. See the [artwork credits](third_party/whale-avatar/UPSTREAM.md) and [asset manifest](assets/whale/manifest.json). The [optional Live2D model](assets/whale/community-live2d.json) and [voice recordings](config/voices.json) have separate terms.

## Aqua artwork and attribution

We consider it unjustified to impose noncommercial or share-alike terms on every similar work solely because someone claims to have established a character’s visual identity. Shared features such as blue ombré hair, fin-shaped ears and a navy-and-white maid dress do not establish use of a specific work. We check each asset and dependency against its source, modifications and terms, and retain the applicable credits and notices.

The U.S. Copyright Office [distinguishes a character concept from its original visual expression](https://www.copyright.gov/comp3/chap900/ch900-visual-art.pdf#page=27). For [AI-assisted work](https://www.copyright.gov/newsnet/2025/1060.html), prompting alone generally does not establish human authorship of generated material. Human-authored expression, creative arrangements and modifications can qualify for protection.
