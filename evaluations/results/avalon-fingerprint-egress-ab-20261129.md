# Avalon Fingerprint vs. Domestic Egress Controlled A/B Evaluation (2026-11-29)

> **Environment:** `workstation` (`tuber-studio-core:6a3fc492` on `main`)  
> **Trigger & Context:** After manual browser testing by the operator confirmed `public_visible` on domestic Chromium (ruling out long-term account shadowban), two remaining hypotheses were tested sequentially:  
> 1. **Container browser fingerprint contradiction** (Linux Debian `--disable-gpu` Chromium previously overriding `User-Agent` to `Windows NT 10.0 / Chrome 131` and forcing `timezone_id="Asia/Taipei"` against `AE` egress).  
> 2. **AE overseas egress IP filtering** (if Hypothesis 1 still produced `self_only`, fallback contrast via `BILIBILI_COMMENT_PROXY` over domestic residential egress).  
> **Safety Guardrails:** `operations_policy.enabled = false`, all unattended permissions `"review"` / `false` / `"off"` (`0` `"auto"` entries), single mild `20–30`-char video-grounded text-only comment on an untouched low-controversy BV, `>= 120s` wait, immediate **STOP** on first `public_visible`.  
> **`studio.sqlite3` `account_writes`:** `2452 → 2452` (`+0` scheduled automation writes; `1` controlled direct `BrowsingAdapter.publish_top_level` write executed outside `OperationsService`).  
> **Result:** **Step 1 immediately achieved `public_visible` (`1 / 1`, `100%`)** without any proxy — Step 2 was skipped by protocol.

---

## 1. Controlled Contrast Matrix

| Arm | Egress (Redacted) | Proxy | Transport | Fingerprint State (`UA` / `Platform` / `TZ`) | BV (`aid`) | Receipt (`code` / `captcha` / `invisible` / `rpid`) | Wait | Verification (`Workstation Auth` / `Workstation Anon` / `Domestic Anon`) | `account_writes` Delta | Outcome |
| --- | --- | --- | --- | --- | --- | --- | ---: | --- | --- | --- |
| **Pre-fix Baseline** ([previous A1/A2](avalon-ab-27b-20261129.md)) | `AE` mobile/telecom (`AS15802`) | None | `browser_ui` | Spoofed `Win10 / Chrome 131` + `Asia/Taipei` | `BV18xygz3EX8`, `BV1jAsv6sEbt` | `0` / `false` / `false` | 132s / 130s | `auth=true`, `anon=false` (`0/2`) | `+2` (`2450 → 2452`) | **`self_only` (`0/2`)** |
| **Step 1 (Unspoofed UA/TZ)** | `AE` mobile/telecom (`AS15802`, `mobile=true`, `hosting=false`, `proxy=false`) | None (`BILIBILI_COMMENT_PROXY` unset) | `browser_ui` | Native `Linux x86_64` / `HeadlessChrome/156.0.0.0` / `UTC` (`webdriver=false`) | `BV18WyHzGEC4` (`117664538233913`) | `0` / `false` / `false` / `321686847905` (`发送成功`) | 125s | `auth_visible=true` (`10`), `anon_mode2_visible=true` (`10`), `anon_seek_visible=true` (`top #1`), **Independent Domestic Anon** `visible=true` (`10`) | DB `0` (`+1` direct write) | **`public_visible` (STOP)** |
| **Arm 2a (Domestic Browser)** | — | — | `browser_ui` | — | — | — | — | — | — | **SKIPPED** (Step 1 `public_visible`) |
| **Arm 2b (Domestic HTTP API)** | — | — | `http_api` | — | — | — | — | — | — | **SKIPPED** (Step 1 `public_visible`) |

**Exact Step 1 Video & Comment Body:**
- **Target:** `BV18WyHzGEC4` (*从硬咽夹生面，到踏实喝热汤，今天带你体验，在野外露营做饭*, `103` CC subtitles, `0` prior writes or comments from this account).
- **Text (`29` chars, grounded in subtitles 3–12, zero clichés/slop):** `三十块小炉头配硬纸板挡风煮挂面，第一次露营这画面太真实了。`

---

## 2. Code Fixes Shipped (`6a3fc492` on `main`)

1. **`src/tuber_studio/infra/platforms/bilibili/browser_comments.py`:**
   - Removed forced `"user_agent": BILIBILI_WEB_USER_AGENT` override from `launch_persistent_context` so Debian Linux Chromium uses its consistent native UA and platform traits.
   - Made `timezone_id` optional (configured only when `TUBER_BILIBILI_BROWSER_TIMEZONE` or explicit `timezone_id` is provided; no longer hardcodes `"Asia/Taipei"` on overseas egress).
   - Syncs `DedeUserID__ckMd5` in `_sync_cookies()` when present in stored credentials without fabricating missing fields.
   - Added optional comment-only `proxy` (`BILIBILI_COMMENT_PROXY`).
2. **`src/tuber_studio/infra/platforms/bilibili/client.py`, `browsing.py`, `deploy/omni/app-compose.yml`:**
   - Added optional `BILIBILI_COMMENT_PROXY` isolated strictly to comment publish (`POST /x/v2/reply/add` + session cookie bootstrap / Playwright comment context), leaving video reading, frame sampling, inference, and WebUI direct.

---

## 3. Root Cause Conclusion & Deployment Recommendation

1. **Confirmed Root Cause:** The post-`2026-11-27` `self_only` streak on Workstation came from **Playwright Chromium fingerprint contradiction** (`X11; Linux x86_64` headless runtime with `Windows NT 10.0 / Chrome 131` UA spoofing and mismatched `Asia/Taipei` timezone against `AE` egress) rather than permanent account shadowban or AE overseas egress by itself.
2. **Recommended Long-Term Architecture:**
   - **Keep direct deployment on Workstation (`tuber-studio-core:6a3fc492+`) with `BILIBILI_COMMENT_PROXY` unset** — no cross-border proxy or dedicated comment worker is required.
   - Retain `BILIBILI_COMMENT_PROXY` in `client.py` / `browser_comments.py` / `app-compose.yml` strictly as an optional dormant escape hatch if future regional IP filtering ever occurs.
   - Keep `operations_policy.enabled = false` and review-gated publishing (`"review"`) until the operator explicitly chooses to resume supervised runs; note that the standalone 1-shot test did not clear the prior historical `visibility_risk.streak=2` counter in `studio.sqlite3` (`active=false`), which will reset cleanly on the next `OperationsService` `public_visible` verification.
