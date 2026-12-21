import { render, screen, fireEvent } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { IncomingCallBanner } from "./IncomingCallBanner";
import type { PrivateCallRecord } from "../types";

const SAMPLE_CALL: PrivateCallRecord = {
  call_id: "call_0123456789abcdef",
  request_id: "req-incoming-1",
  account_id: "acc-1",
  character_id: "whale",
  auth_version: "v1",
  channel: "studio",
  call_type: "appointment",
  direction: "incoming",
  state: "ringing",
  reason: "到点一起核对今晚脚本",
  topic: "脚本核对",
  related_item: { id: "appt-7", summary: "今晚 8 点脚本复盘" },
  requested_media: ["audio", "camera", "screen"],
  active_media: {
    audio: true,
    camera: { enabled: false, state: "off", label: "", epoch: 0, updated_at: 0, reason: "" },
    screen: { enabled: false, state: "off", label: "", epoch: 0, updated_at: 0, reason: "" },
    active_visual_source: null,
  },
  media_epoch: 0,
  receipts: { accepted_at: 1000, delivered_at: 1000 },
  expires_at: 1060,
  created_at: 1000,
  updated_at: 1000,
};

describe("IncomingCallBanner", () => {
  it("shows caller reason, audio-only privacy notice, countdown, and wires accept/reject", () => {
    const onAccept = vi.fn();
    const onReject = vi.fn();
    render(
      <IncomingCallBanner
        call={SAMPLE_CALL}
        characterName="大肥鱼"
        remainingSeconds={42}
        busyAction=""
        onAccept={onAccept}
        onReject={onReject}
      />
    );

    expect(screen.getByText("大肥鱼 发来约定来电")).toBeTruthy();
    expect(screen.getByText("到点一起核对今晚脚本")).toBeTruthy();
    expect(screen.getByText("关联事项：今晚 8 点脚本复盘")).toBeTruthy();
    expect(screen.getByText("42s 后转未接")).toBeTruthy();
    expect(screen.getByText(/摄像头与屏幕共享保持关闭/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "接听（仅语音）" }));
    expect(onAccept).toHaveBeenCalledWith(SAMPLE_CALL);

    fireEvent.click(screen.getByRole("button", { name: "拒绝" }));
    expect(onReject).toHaveBeenCalledWith(SAMPLE_CALL);
  });
});
