import { afterEach, describe, expect, it } from "vitest";
import {
  DISPLAY_TIMEZONE_STORAGE_KEY,
  getDisplayTimezone,
  getDisplayTimezoneLabel,
  setDisplayTimezone,
} from "./displayTimezone";
import { safeMessage, webCharacterName } from "./errors";
import {
  formatClockTime,
  formatRelativeTime,
  formatTimestamp,
  humanizeRoundReport,
  humanizeStatus,
  humanizeTaskReason,
} from "./formatters";
import { illustrationStatus, illustrationUrl } from "./operationImage";

describe("shared lib helpers", () => {
  afterEach(() => {
    document.head.innerHTML = "";
    localStorage.removeItem(DISPLAY_TIMEZONE_STORAGE_KEY);
    setDisplayTimezone("");
  });

  it("masks credentials in safeMessage and formats character names", () => {
    expect(safeMessage("https://x.test?sessdata=secret123&bili_jct=abc&token=xyz&api_key=k1")).toBe(
      "https://x.test?sessdata=[已隐藏]&bili_jct=[已隐藏]&token=[已隐藏]&api_key=[已隐藏]"
    );
    expect(webCharacterName({ id: "whale", display_name: "大肥鱼" })).toBe("大肥鱼");
    expect(webCharacterName({ id: "whale", name: "Whale" })).toBe("Whale");
  });

  it("humanizes statuses, task reasons, and round reports", () => {
    expect(humanizeStatus("publish_uncertain").label).toContain("发布核验中");
    expect(humanizeTaskReason({ status: "invalid" })).toMatch(/未形成有效完整候选/);
    expect(humanizeTaskReason({ status: "awaiting_review" })).toMatch(/等待人工审核/);
    const report = humanizeRoundReport({
      id: "r1",
      status: "completed",
      created_at: Date.now() / 1000,
      budget: { reads: 3, model_calls: 2, input_tokens: 1500, output_tokens: 500 },
      config: { interaction_only: true },
      public_drafts: 1,
    });
    expect(report.interactionOnly).toBe(true);
    expect(report.metrics.tokens).toBe("2.0k");
    expect(report.title).toContain("互动收件箱");
  });

  it("builds /api/v1 illustration URLs honoring <base href>", () => {
    const base = document.createElement("base");
    base.setAttribute("href", "/studio/");
    document.head.appendChild(base);

    expect(illustrationUrl("comments", "d1", { asset_id: "meme_1" })).toBe(
      "/studio/api/v1/persona/memes/meme_1/preview"
    );
    expect(illustrationUrl("dynamics", "d2", { artifact_id: "art_9" })).toBe(
      "/studio/api/v1/operations/illustrations/dynamics/d2/art_9"
    );
    expect(illustrationStatus({ status: "failed", error: "生成超时" })).toBe("生成超时");
  });

  it("manages UI-only display timezone in localStorage and formats 24h timestamps", () => {
    expect(getDisplayTimezone()).toBe("");
    setDisplayTimezone("Asia/Shanghai");
    expect(localStorage.getItem(DISPLAY_TIMEZONE_STORAGE_KEY)).toBe("Asia/Shanghai");
    expect(getDisplayTimezone()).toBe("Asia/Shanghai");
    expect(getDisplayTimezoneLabel()).toBe("Asia/Shanghai");

    const isoMidnightUtcPlus8 = "2026-12-01T16:05:09Z";
    expect(formatTimestamp(isoMidnightUtcPlus8, { includeSeconds: true })).toBe("2026-12-02 00:05:09");
    expect(formatTimestamp(isoMidnightUtcPlus8)).toBe("2026-12-02 00:05");
    expect(formatClockTime(isoMidnightUtcPlus8)).toBe("00:05:09");

    setDisplayTimezone("UTC");
    expect(formatTimestamp(isoMidnightUtcPlus8, { includeSeconds: true })).toBe("2026-12-01 16:05:09");
    expect(formatClockTime(isoMidnightUtcPlus8)).toBe("16:05:09");
    expect(formatRelativeTime("2026-01-02T03:04:05Z")).toBe("01-02 03:04");

    expect(() => setDisplayTimezone("Invalid/Zone_XYZ")).toThrow(/无效/);
  });
});
