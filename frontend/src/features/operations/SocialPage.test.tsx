import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { parseHashRoute } from "@/shell/navigation";
import type { SocialOverview, SocialThread } from "./socialModel";
import { SocialPage } from "./SocialPage";

const base = {
  state: "connected" as const, enabled: true, account_id: "fixture", name: "测试账号", qr_image: "", reason: "", callback_path: "", owner_uid: "", last_sync: 0,
  capabilities: ["direct", "quote"],
};

function fixture(): { overview: SocialOverview; threads: Record<string, SocialThread> } {
  const channels = ["alpha", "beta"].map((id) => ({ ...base, profile: {
    id, name: id === "alpha" ? "甲插件" : "乙插件", platform: id, description: "测试说明", fields: [], capabilities: ["direct", "group", "quote"], polling: false, webhook: true,
  } }));
  const conversations = channels.map((channel) => ({ id: channel.profile.id, channel: channel.profile.id, scope: "direct" as const,
    peer: "11", name: channel.profile.name + "对话", last_text: "来信", updated_at: 100, state: "received", muted: false, left: false, owner: false, person_id: "" }));
  const overview: SocialOverview = { channels, conversations, character: "Aqua", revision: "initial", policy: { channels: { alpha: { capabilities: ["direct", "quote"], mode: "manual", owner_commands: false } } } };
  const threads = Object.fromEntries(conversations.map((conversation) => [conversation.id, { conversation, relationship: "初识", messages: [
    { id: "in-" + conversation.id, sender: "11", direction: "in" as const, name: conversation.name, text: "来信", meme_id: "", meme_url: "", at: 100, mentioned: false, forwarded: false, quote: "", state: "received", reason: "", receipt: "", reply_to: "", shareable: false, shared: false, share_targets: [], sharing_revision: "" },
  ] }]));
  return { overview, threads };
}

const PREFIX = "/api/v1/operations/social";

describe("social plugin workspace", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("uses account-declared capabilities and preserves an editor per channel; unknown submissions retry with the same ID", async () => {
    const user = userEvent.setup();
    const { overview, threads } = fixture();
    const requests: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
      const path = input.replace(PREFIX, "");
      if (path === "") return Response.json(overview);
      if (path === "/conversations/alpha/send") {
        const body = JSON.parse(String(init?.body));
        requests.push(body.request_id);
        expect(body.reply_to).toBe("in-alpha");
        expect(body.quote).toBe(true);
        if (requests.length === 1) return Response.json({ code: "UNAVAILABLE", message: "连接暂时中断" }, { status: 503 });
        return Response.json(overview);
      }
      return Response.json(threads[path.split("/").at(-1) || ""]);
    }));
    render(<SocialPage route={parseHashRoute("#social")} />);
    const composer = await screen.findByRole("textbox", { name: "回复正文" });
    await user.click(await screen.findByRole("button", { name: "回复" }));
    await user.type(composer, "测试回复");
    await user.click(screen.getByRole("checkbox", { name: "引用原消息" }));
    await user.click(screen.getByRole("button", { name: "发送消息" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("连接暂时中断");
    await user.click(screen.getByRole("button", { name: /乙插件 测试账号/ }));
    const otherComposer = await screen.findByRole("textbox", { name: "回复正文" });
    expect(otherComposer).toHaveValue("");
    expect(otherComposer).toBeDisabled();
    await user.click(screen.getByRole("button", { name: /甲插件 测试账号/ }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "回复正文" })).toHaveValue("测试回复"));
    await waitFor(() => expect(screen.getByRole("button", { name: "发送消息" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "发送消息" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "回复正文" })).toHaveValue(""));
    expect(requests).toHaveLength(2);
    expect(requests[0]).toBe(requests[1]);
  });

  it("renders live capabilities separately from unsupported declarations and saves the canonical policy revision", async () => {
    const user = userEvent.setup();
    const { overview } = fixture();
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      if (input.endsWith("/policy")) {
        const body = JSON.parse(String(init?.body));
        expect(body.revision).toBe("initial");
        return Response.json({ ...overview, revision: "next", policy: body.policy });
      }
      return Response.json(overview);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<SocialPage route={parseHashRoute("#social/accounts")} />);
    const panel = within(await screen.findByRole("region", { name: "渠道权限" }));
    expect(panel.getByRole("checkbox", { name: "收发私聊" })).toBeChecked();
    expect(panel.getByRole("checkbox", { name: "收发群聊 · 不可用" })).toBeDisabled();
    expect(panel.getByRole("checkbox", { name: /允许号主私聊委派/ })).toBeDisabled();
    await user.selectOptions(panel.getByLabelText("互动模式"), "draft");
    await user.click(panel.getByRole("button", { name: "保存权限" }));
    await waitFor(() => expect(panel.getByRole("button", { name: "保存权限" })).toBeDisabled());
    const saved = fetchMock.mock.calls.find(([path]) => path.endsWith("/policy"));
    expect(JSON.parse(String(saved?.[1]?.body)).policy.channels.alpha.mode).toBe("draft");
  });

  it("grants and revokes one inbound memory for defined linked recipients", async () => {
    const user = userEvent.setup();
    const { overview, threads } = fixture();
    const message = threads.alpha.messages[0];
    message.shareable = true;
    message.share_targets = ["乙插件 · 11"];
    message.sharing_revision = "message-v1";
    threads.alpha.messages.push({ ...message, id: "quoted", text: "引用的来信", quote: "source-id" });
    const updates: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
      const path = input.replace(PREFIX, "");
      if (path === "") return Response.json(overview);
      if (path === "/messages/in-alpha/sharing") {
        const body = JSON.parse(String(init?.body));
        updates.push(body);
        message.shared = body.enabled;
        message.sharing_revision = "message-v2";
        return Response.json(overview);
      }
      return Response.json(threads[path.split("/").at(-1) || ""]);
    }));
    render(<SocialPage route={parseHashRoute("#social")} />);
    expect(await screen.findByText("乙插件 · 11")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "授权此条记忆" }));
    expect(await screen.findByRole("button", { name: "撤回此条记忆授权" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "撤回此条记忆授权" }));
    expect(await screen.findByRole("button", { name: "授权此条记忆" })).toBeEnabled();
    expect(updates).toEqual([{ enabled: true, revision: "message-v1" }, { enabled: false, revision: "message-v2" }]);
  });
});
