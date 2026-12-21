import { act, render, screen, within, waitFor } from "@testing-library/react";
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
    id, name: id === "alpha" ? "甲插件" : "乙插件", platform: id, description: "测试说明", fields: [], capabilities: ["direct", "group", "quote"], polling: false, webhook: true, voice_codec: "" as const,
  } }));
  const conversations = channels.map((channel) => ({ id: channel.profile.id, channel: channel.profile.id, scope: "direct" as const, timeline_revision: "",
    peer: "11", name: channel.profile.name + "对话", last_text: "来信", updated_at: 100, state: "received", muted: false, left: false, owner: false, person_id: "" }));
  const overview: SocialOverview = {
    channels,
    conversations,
    character: "Aqua",
    revision: "initial",
    policy: {
      preferred_contact_channel: "",
      studio_incoming_calls: false,
      channels: {
        alpha: {
          capabilities: ["direct", "quote"],
          mode: "manual",
          owner_commands: false,
          approval_confirmations: false,
          proactive_media: false,
          incoming_calls: false,
        },
      },
    },
    effective_policy: {
      preferred_contact_channel: "",
      studio_incoming_calls: false,
      channels: {
        alpha: {
          capabilities: ["direct", "quote"],
          mode: "manual",
          owner_commands: false,
          approval_confirmations: false,
          proactive_media: false,
          incoming_calls: false,
        },
      },
    },
    overrides: [],
  };
  const threads = Object.fromEntries(conversations.map((conversation) => [conversation.id, { conversation, relationship: "初识", before: "", after: "", topic: "", messages: [
    { id: "in-" + conversation.id, sender: "11", source_kind: "user" as const, direction: "in" as const, name: conversation.name, text: "来信", voice: false, duration_ms: 0, meme_id: "", meme_url: "", at: 100, mentioned: false, forwarded: false, quote: "", state: "received", reason: "", receipt: "", reply_to: "", shareable: false, shared: false, share_targets: [], sharing_revision: "", has_submission: false, has_draft: false, topic_source: "" },
  ] }]));
  return { overview, threads };
}

const PREFIX = "/api/v1/operations/social";

function voiceFixture() {
  const { overview, threads } = fixture();
  const capabilities = ["direct", "quote", "voice_direct", "receive_voice_direct"];
  const account = overview.channels[0];
  account.capabilities = capabilities;
  account.profile.voice_codec = "silk";
  account.profile.capabilities = [...capabilities, "group", "voice_group", "receive_voice_group"];
  overview.policy.channels = {
    alpha: {
      capabilities,
      mode: "manual",
      owner_commands: false,
      approval_confirmations: false,
      proactive_media: false,
      incoming_calls: false,
    },
  };
  const thread = threads.alpha;
  thread.messages[0].voice = true;
  thread.messages[0].duration_ms = 2000;
  thread.media = { can_send_voice: true, voice_speed: 1.15, bundled: false, standalone: true,
    candidates: [{ meme_id: "pic", label: "表情", labels: {}, mime: "image/png", url: "/img" }] };
  return { overview, threads };
}

describe("social plugin workspace", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("paginates and follows topics while preserving the selected reply source", async () => {
    const user = userEvent.setup();
    const { overview, threads } = fixture();
    const original = threads.alpha.messages[0];
    const early = { ...original, id: "early", text: "旧问题", topic_source: "early", has_draft: true };
    const latest = { ...threads.alpha, before: original.id };
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const url = new URL(input, "http://localhost");
      if (url.pathname === PREFIX) return Response.json(overview);
      calls.push(url.search);
      if (url.searchParams.get("before") === original.id) return Response.json({ ...threads.alpha, messages: [early], after: early.id });
      if (url.searchParams.get("topic") === early.id) return Response.json({ ...threads.alpha, messages: [early, original], topic: early.id });
      return Response.json(latest);
    }));
    render(<SocialPage route={parseHashRoute("#social")} />);
    await user.click(await screen.findByRole("button", { name: "回复" }));
    await user.type(screen.getByLabelText("回复正文"), "保留此稿");
    await user.click(screen.getByRole("button", { name: "更早消息" }));
    expect(await screen.findByText("旧问题")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发送消息" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "生成草稿" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "查看话题" }));
    expect(await screen.findByText("关联话题")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发送消息" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "返回最新会话" }));
    expect(await screen.findByRole("button", { name: "更早消息" })).toBeInTheDocument();
    expect(screen.getByLabelText("回复正文")).toHaveValue("保留此稿");
    expect(calls.slice(-3)).toEqual(["?before=in-alpha", "?topic=early", ""]);
  });

  it("refreshes a pending transcript without requiring a manual sync", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { overview, threads } = voiceFixture();
    const message = threads.alpha.messages[0];
    threads.alpha.conversation.timeline_revision = "first";
    Object.assign(message, { state: "processing", text: "", duration_ms: 0 });
    const read = vi.fn(async (input: string) => Response.json(input.endsWith("/alpha") ? threads.alpha : overview));
    vi.stubGlobal("fetch", read);
    render(<SocialPage route={parseHashRoute("#social")} />);
    expect(await screen.findByText("语音条")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "回复" })).toBeDisabled();
    read.mockClear();
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(read.mock.calls.map(([path]) => path)).toEqual([PREFIX]);
    threads.alpha.conversation.timeline_revision = "transcribed";
    Object.assign(message, { state: "manual", text: "已完成转写", duration_ms: 2000 });
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(screen.getByText("语音转写 · 2 秒")).toBeInTheDocument();
    expect(screen.getByText("已完成转写")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "回复" })).toBeEnabled();
  });

  it("drops an expired topic projection and resets its cursor on refresh", async () => {
    const user = userEvent.setup();
    const { overview, threads } = fixture();
    const latest = threads.alpha;
    latest.messages[0].topic_source = "in-alpha";
    let expired = false;
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      if (input === PREFIX) return Response.json(overview);
      if (!input.includes("topic=")) return Response.json(latest);
      if (expired) return Response.json({ message: "话题来源已失效" }, { status: 409 });
      return Response.json({ ...latest, topic: "in-alpha", messages: [{ ...latest.messages[0], text: "已读话题原文" }] });
    }));
    render(<SocialPage route={parseHashRoute("#social")} />);
    await user.click(await screen.findByRole("button", { name: "查看话题" }));
    expect(await screen.findByText("已读话题原文")).toBeInTheDocument();
    expired = true;
    await user.click(screen.getByRole("button", { name: "刷新消息" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText("已读话题原文")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "刷新" }));
    expect(await screen.findByRole("button", { name: "查看话题" })).toBeEnabled();
  });

  it("sends only a voice note, preserves its script across an error and isolates other sessions", async () => {
    const user = userEvent.setup();
    const { overview, threads } = voiceFixture();
    const requests: Record<string, unknown>[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
      const path = input.replace(PREFIX, "");
      if (!path) return Response.json(overview);
      if (path.endsWith("/send")) {
        requests.push(JSON.parse(String(init?.body)));
        if (requests.length === 1) return Response.json({ message: "发送失败" }, { status: 503 });
        threads.alpha.messages.push({ ...threads.alpha.messages[0], id: "sent", direction: "out",
          state: "verified", text: "回复原文", receipt: "receipt", reply_to: "in-alpha", duration_ms: 3000 });
        return Response.json(overview);
      }
      return Response.json(threads[path.split("/").at(-1) || ""]);
    }));
    render(<SocialPage route={parseHashRoute("#social")} />);
    expect(await screen.findByText("语音转写 · 2 秒")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "回复" }));
    await user.click(screen.getByRole("checkbox", { name: "引用原消息" }));
    expect(screen.getByText("选择表情")).toBeInTheDocument();
    await user.click(screen.getByRole("checkbox", { name: "发送语音条" }));
    expect(screen.getByText(/1\.15 倍语速/)).toBeInTheDocument();
    expect(screen.queryByText("选择表情")).not.toBeInTheDocument();
    expect(screen.queryByText("引用原消息")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发送语音" })).toBeDisabled();
    await user.type(screen.getByLabelText("语音口播稿"), "回复原文");
    await user.click(screen.getByRole("button", { name: "发送语音" }));
    await screen.findByRole("alert");
    expect(requests[0]).toMatchObject({ text: "回复原文", voice: true, quote: false, reply_to: "in-alpha" });
    expect(requests[0]).not.toHaveProperty("mention");
    expect(requests[0]).not.toHaveProperty("meme_id");
    await user.click(screen.getByRole("button", { name: /乙插件 测试账号/ }));
    expect(await screen.findByLabelText("回复正文")).toHaveValue("");
    expect(screen.queryByLabelText("发送语音条")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /甲插件 测试账号/ }));
    expect(await screen.findByLabelText("语音口播稿")).toHaveValue("回复原文");
    await waitFor(() => expect(screen.getByRole("button", { name: "发送语音" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "发送语音" }));
    expect(await screen.findByText("语音口播稿 · 3 秒")).toBeInTheDocument();
    expect(screen.getByText(/无法确认对方是否播放/)).toBeInTheDocument();
    expect(requests).toEqual([requests[0], requests[0]]);
    expect(screen.getByLabelText("回复正文")).toHaveValue("");
  });

  it("keeps a voice draft selected after permission loss until the operator chooses text", async () => {
    const user = userEvent.setup();
    const { overview, threads } = voiceFixture();
    const thread = threads.alpha;
    thread.messages.push({ ...thread.messages[0], id: "draft", direction: "out",
      state: "draft", text: "待审稿", reply_to: "in-alpha", duration_ms: 0 });
    const requests: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
      if (input.endsWith("/send")) requests.push(JSON.parse(String(init?.body)));
      return Response.json(input.endsWith("/alpha") ? thread : overview);
    }));
    render(<SocialPage route={parseHashRoute("#social")} />);
    await user.click(await screen.findByRole("button", { name: "编辑草稿" }));
    expect(screen.getByLabelText("发送语音条")).toBeChecked();
    expect(screen.getByLabelText("语音口播稿")).toHaveValue("待审稿");
    thread.media!.can_send_voice = false;
    await user.click(screen.getByRole("button", { name: "刷新消息" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("口播稿已保留");
    expect(screen.getByRole("button", { name: "发送语音" })).toBeDisabled();
    expect(requests).toEqual([]);
    await user.click(screen.getByLabelText("发送语音条"));
    await user.click(screen.getByRole("button", { name: "发送消息" }));
    expect(requests).toMatchObject([{ voice: false, text: "待审稿", draft_id: "draft" }]);
  });

  it("honors group-specific voice access and never combines voice with a mention", async () => {
    const user = userEvent.setup();
    const { overview, threads } = voiceFixture();
    const thread = threads.alpha;
    thread.conversation.scope = "group";
    const capabilities = overview.channels[0].capabilities;
    capabilities.push("group", "mention_send");
    vi.stubGlobal("fetch", vi.fn(async (input: string) =>
      Response.json(input.endsWith("/alpha") ? thread : overview)));
    render(<SocialPage route={parseHashRoute("#social")} />);
    await user.click(await screen.findByRole("button", { name: "回复" }));
    await user.click(screen.getByLabelText("提及发言者"));
    expect(screen.queryByLabelText("发送语音条")).not.toBeInTheDocument();
    capabilities.push("voice_group");
    await user.click(screen.getByRole("button", { name: "刷新" }));
    await user.click(await screen.findByLabelText("发送语音条"));
    expect(screen.queryByLabelText("提及发言者")).not.toBeInTheDocument();
    await user.click(screen.getByLabelText("发送语音条"));
    expect(screen.getByLabelText("提及发言者")).not.toBeChecked();
  });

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
    const { overview } = voiceFixture();
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      if (input.includes("/api/v1/control/approvals")) {
        return Response.json({ approvals: [] });
      }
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
    expect(panel.getByRole("checkbox", { name: "私聊接收语音" })).toBeChecked();
    expect(panel.getByRole("checkbox", { name: "群聊发送语音 · 不可用" })).toBeDisabled();
    expect(panel.getByRole("checkbox", { name: "群聊接收语音 · 不可用" })).toBeDisabled();
    await user.click(panel.getByRole("checkbox", { name: "私聊发送语音" }));
    expect(panel.getByRole("checkbox", { name: /允许号主私聊委派/ })).toBeDisabled();
    await user.selectOptions(panel.getByLabelText("互动模式"), "draft");
    await user.click(panel.getByRole("button", { name: "保存权限" }));
    await waitFor(() => expect(panel.getByRole("button", { name: "保存权限" })).toBeDisabled());
    const saved = fetchMock.mock.calls.find(([path]) => path.endsWith("/policy"));
    expect(JSON.parse(String(saved?.[1]?.body)).policy.channels.alpha.mode).toBe("draft");
    expect(JSON.parse(String(saved?.[1]?.body)).policy.channels.alpha.capabilities).toEqual(["direct", "quote", "receive_voice_direct"]);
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

  it("manages separated channel permissions, temporary overrides, and unified control approvals", async () => {
    const user = userEvent.setup();
    const { overview } = voiceFixture();
    overview.channels[0].owner_uid = "owner-1";
    overview.channels[0].capabilities = ["direct", "proactive_direct", "inline_buttons", "voice_direct"];
    overview.policy.channels!.alpha = {
      capabilities: ["direct", "proactive_direct", "inline_buttons", "voice_direct"],
      mode: "manual",
      owner_commands: true,
      approval_confirmations: true,
      proactive_media: false,
      incoming_calls: false,
    };
    overview.effective_policy = structuredClone(overview.policy);
    const approvals = [
      {
        request_id: "req-1",
        status: "pending",
        scope: "session",
        max_risk_tier: "T1",
        preview_version: "ver1234567890",
        expires_at: Math.floor(Date.now() / 1000) + 600,
        diffs: [{ op_id: "op-1", domain: "operations", target: "automation.start", title: "开启自主运营", before: false, after: true, risk_tier: "T1" }],
        executable_op_ids: ["op-1"],
        external_dispatches: [],
      },
    ];
    let current = overview;
    const dispatched: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
      if (input.endsWith("/api/v1/control/approvals")) {
        return Response.json({ approvals });
      }
      if (input.endsWith("/api/v1/control/t2-approvals")) {
        return Response.json({
          allowed_targets: [{ domain: "operations", target: "messages.auto_send", title: "私信自动发送", risk_tier: "T2", scope: "persistent", current: false }],
          approvals: [],
        });
      }
      if (input.includes("/approvals/req-1/dispatch")) {
        dispatched.push(String(init?.body));
        return Response.json({
          grant_id: "g1",
          request_id: "req-1",
          channel: "alpha",
          thread_id: "alpha",
          owner_uid: "owner-1",
          delivery_method: "inline_buttons",
          delivery_state: "verified",
          preview_version: "ver1234567890",
          expires_at: Math.floor(Date.now() / 1000) + 600,
          state: "pending",
        });
      }
      if (input.endsWith("/overrides") && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        current = {
          ...current,
          overrides: [{ id: "ov-1", channel: body.channel, overrides: body.overrides, reason: body.reason, created_at: 100, expires_at: 3700 }],
        };
        return Response.json(current);
      }
      if (input.endsWith("/overrides/ov-1") && init?.method === "DELETE") {
        current = { ...current, overrides: [] };
        return Response.json(current);
      }
      return Response.json(current);
    }));
    render(<SocialPage route={parseHashRoute("#social/accounts")} />);
    const perms = within(await screen.findByRole("region", { name: "渠道权限" }));
    expect(perms.getByRole("checkbox", { name: /外部高危确认/ })).toBeChecked();
    expect(perms.getByRole("checkbox", { name: /允许主动联系发送图片与语音媒体/ })).not.toBeChecked();
    expect(perms.getByRole("checkbox", { name: /允许工坊主动来电/ })).not.toBeChecked();

    const overrides = within(screen.getByRole("region", { name: "临时授权覆盖" }));
    await user.click(overrides.getByRole("button", { name: "添加临时覆盖" }));
    expect(await overrides.findByRole("button", { name: "撤销" })).toBeInTheDocument();
    await user.click(overrides.getByRole("button", { name: "撤销" }));
    await waitFor(() => expect(overrides.getByText("当前无生效中的临时授权覆盖。")).toBeInTheDocument());

    const approvalPanel = within(screen.getByRole("region", { name: "统一控制审批" }));
    expect(await approvalPanel.findByText(/ver123456789/)).toBeInTheDocument();
    await user.click(approvalPanel.getByRole("button", { name: "派发外部确认" }));
    await waitFor(() => expect(dispatched).toHaveLength(1));
  });
});
