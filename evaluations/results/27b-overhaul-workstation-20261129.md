# 27B Model Adaptation, Ops Pipeline, Avalon Guardrails & Live Overlay Overhaul · 2026-11-29

> **Deployment Commit:** `c799b430` (`feat/27b-ops-avalon-overlay-overhaul`, no `git push`)  
> **Stage A (Read-Only 27B Replay):** **23 / 23 HTTP 200** (`0` CoT leaks, `4 / 4` third-party traps skipped, `0 / 23` clichés)  
> **Stage B (Workstation Deploy + Zero-Write Soak):** **PASS** (`account_writes` `2450 -> 2450`, delta = `0`, `PRAGMA integrity_check = ok`)

---

## 1. Stage A · Pre-Deploy Read-Only Audit & 27B Replay

### 1.1 Failed `dm_attempts` Forensic Breakdown (15 Failed / 34 Total Rows)

Audited `/data/business/studio.sqlite3` (`mode=ro`, fully redacted):

| Error Message | Count | Share | Drafts | Root Cause & Classification Gap |
| --- | ---: | ---: | ---: | --- |
| `平台拒绝（code 2）：非法参数` | 9 | 60.0% | 4 | All 9 had `image_submission` (`image/gif` or `image/webp`); `platform_rejection_kind(2)` returned `"other"`, causing `FeedbackPublication` to retry 1–4× via `operation_continuations` instead of halting/degrading terminal parameter rejections. |
| `平台明确拒绝了本次私信` | 5 | 33.3% | 2 | Linked `operation_continuations` also recorded `code=2` (`非法参数`) across text and `text_image` PNG drafts (retried 2–3×). |
| `达到账号全渠道发送上限，保留草稿` | 1 | 6.7% | 1 | `SendLimitReached` inherits from `ValueError`; `settlement.py` caught `ValueError` after `INSERT INTO dm_attempts(..., status='sending')`, marking a transient quota deferral as `failed`. |

### 1.2 27B Replay (`tmp/eval_27b_ops_replay.py` → `llm-default` = `ukisai/Swift-1.5-Qwen3.8-27b-INT4`)

Replayed 23 historical/redacted workstation samples read-only against `http://omni-gateway:8000` (`19` `/llm/v1/responses`, `4` `/llm/v1/chat/completions`; zero DB writes, zero Bilibili writes):

| Metric | Stage A Result | Notes |
| --- | --- | --- |
| Total / HTTP 200 | `23 / 23` | `5` video frame+subtitle, `10` comment threads, `3` dynamic/closeout, `3` DM drafts (redacted), `2` Remotion outline plans |
| Latency (`p50` / `p95` / `mean`) | `6474.2 ms` / `22768.7 ms` / `8910.5 ms` | Responses short turns `2.7–6.5 s`; structured JSON closeouts/plans `19.5–26.4 s` |
| `cached_tokens` hit rate | `0.0%` (`0 / 23` requests) | Short ops prompts (`488–851` input tokens) did not trigger prefix cache hits |
| Reasoning / Output token ratio | `0.7682` total (`14451 / 18812`), `0.7767` mean | `closeout_sch-66eb61b23b7d` exhausted `2047` reasoning tokens (`thinking_token_budget=2048`) out of `2124` output tokens and produced invalid JSON (`json_valid=false`) |
| CoT leak count | `0 / 23` | Including `#22` source context on `/llm/v1/responses` |
| Attribution accuracy | `92.31%` (`12 / 13`) | `10 / 10` comments + `dynamic_#22` + `1 / 2` closeouts (`closeout_sch-66eb61b23b7d` failed JSON parse) |
| Third-party trap `skip_reply` rate | `100%` (`4 / 4`) | Correctly skipped `@other` dialogues & UP-targeted tool complaint |
| Cliché / tic repetition rate | `0.0%` (`0 / 23`) | Sampling jargon hits: `0 / 10` |
| Leading `\n\n` on `/llm/v1/responses` | `7 / 19` (`7 / 7` plain-text replies) | Confirmed `reasoning_parser=qwen3` leaves leading `\n\n`, requiring `.strip()` in `responses_provider.py:_turn()` |
| Vision endpoint probe | `5 / 5` Responses OK; Chat `400` | `/llm/v1/chat/completions` image returned `400 unsupported_media` (`Use llm-default Responses for image input.`) |

---

## 2. Stage B · Workstation Deployment & Verification (`c799b430`)

### 2.1 Pre-Deploy Backup & Rollback Readiness

- Preserved rollback image `tuber-studio-core:02f93485` and saved `deployment.env-before-27b-overhaul` in `<state-root>/backups/`.
- Consistent SQLite `.backup` created at `<state-root>/backups/before-27b-overhaul.sqlite3` (`516M`, `PRAGMA integrity_check = ok`).
- Baseline `account_writes` count recorded: **`2450`**.

### 2.2 Clean Build, Deploy & Endpoint Checks

- Transferred `02f93485..c799b430` via `git bundle` (no `git push`) to `<code-root>/Tuber_Studio` (`feat/27b-ops-avalon-overlay-overhaul`).
- Built `tuber-studio-core:c799b430` (including `web-build`), updated `TUBER_CORE_IMAGE`, and redeployed `tuber-core` + `studio-edge` (`reading-worker` preserved).
- Verified live endpoints on the deployed container:
  - `GET /healthz`: `200 {"status":"ok"}`
  - `GET /dafeiyu/` (HTTPS via `studio-edge`): `200` (`len=1038`, HTML shell present)
  - `GET /api/v1/live/scene/profiles`: `200` (`profiles` contains `['chat', 'karaoke', 'game']`)
  - `POST /api/v1/system/providers/check`: `200` (`foreground` & `background` `available=true`, `context_tokens=262144`)

---

## 3. Gentle Backlog Archive & Evidence Cleanup

Preserved **all** `published` intents (`2176`), `publish_uncertain` (`0`), `account_writes` (`2450`), `browsing_cursors` (`2`), and `browsing_video_progress` (`481`):

- **Stale 9B comment backlog:** Batch-rejected all `298` pre-27B `browsing_intents(status='pending_review', kind IN ('reply_public','top_level'), created_at < 1795860000)` via `POST /api/v1/operations/intents/batch-reject` (`200`, `298 rejected`, `0 failed`).
- **CoT-leaked dynamic `#22`:** Rejected via `POST /api/v1/operations/dynamics/posts/22/review` (`action="reject"`, `200`, `status="rejected"`).
- **Expired duplicate `browsing_materials`:** Ran `cleanup_browsing_materials` — removed all `36,179` expired DB rows and unlinked `13,044` JSON files (`after_db_rows=0`, `after_files=0`).

---

## 4. Zero-Write 27B Shadow Soak

- **Strict zero-write guard:** Disabled all `*_auto_publish`, `dynamics.auto_publish`, and `messages.auto_send` toggles (`permissions()` confirmed zero `"auto"` entries).
- **Controlled round:** Ran `POST /api/v1/operations/automation/review` (`state=running`) for ~180s across Discovery + Inbox, then called `POST /api/v1/operations/automation/stop`.
- **New 27B drafts produced (`3` total, all `pending_review`):**
  1. `0ee42664` (`top_level`, `BV176W46PE7c`, `39` chars): clean, `0` CoT leaks, `0` sampling jargon, `0` clichés, `avalon_risk` unflagged.
  2. `05f0f129` (`top_level`, `BV18xygz3EX8`, `41` chars): clean, `0` CoT leaks, `0` sampling jargon, `0` clichés, `avalon_risk` unflagged.
  3. `af9e24c1` (`video_like`, `BV176W46PE7c`, `29` chars): `light_interaction`.
- **Evidence dedup verification:** `browsing_materials` contains exactly **`2` rows** (`1` per visited BV, each with `source_version`, zero duplicate explosion).
- **Post-soak restoration & integrity:** Restored pre-soak policy toggles while keeping `operations_policy.enabled = false`; verified `PRAGMA integrity_check = ok` and `account_writes = 2450` (delta = **`0`**).

---

## 5. Avalon A1 / A2 / B1 A/B Experimental Checklist (Pending User Authorization)

Requires explicit separate user authorization before any real Bilibili write (cap: `<= 3` live writes per arm, halting immediately on `operation_visibility_risk` consecutive-2 `self_only` cooldown):

- [ ] **A1 · Comment Kind (`top_level` vs `reply_public`):** Compare `verify-visibility` (`public_visible` vs `self_only`) on distinct BVs using short (`10–35` char), unflagged (`avalon_risk=low`), de-jargonized 27B drafts.
- [ ] **A2 · Transport & Warmup (`api` vs `browser_ui` + Watch Warmup):** Compare `api` vs `browser_ui` transport and pre-comment watch warmup (`browsing_video_progress` complete + natural watch dwell) on distinct BVs.
- [ ] **B1 · Session, IP & Pacing Hygiene:** Verify persistent Chromium profile cookie continuity, clean IP reputation, and `<= 1` comment per BV per cooldown window with `recipient_cooldown_seconds` and `operation_visibility_risk` active.
