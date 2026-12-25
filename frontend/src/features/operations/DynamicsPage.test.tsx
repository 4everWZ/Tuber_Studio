import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearDirtyRegistry } from "@/shared/lib/dirtyRegistry";
import { parseHashRoute } from "@/shell/navigation";
import { DynamicsPage } from "./DynamicsPage";
import { operationsStore } from "@/shared/operations/operationsStore";
import type { DynamicPost } from "./types";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makePost(id: number, overrides: Partial<DynamicPost> = {}): DynamicPost {
  return {
    id,
    status: "pending_review",
    content: `初始动态正文 ${id}`,
    review_key: `rk-${id}`,
    created_at: 1700000000,
    ...overrides,
  };
}

describe("DynamicsPage", () => {
  beforeEach(() => {
    operationsStore.reset();
    clearDirtyRegistry();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    operationsStore.reset();
    clearDirtyRegistry();
  });

  it("preserves the current caption and checks the version when clearing a blocked invitation", async () => {
    const user = userEvent.setup();
    let post = makePost(7, { presentation: { mention_review: "邀请关系已失效" } });
    const requests: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/posts")) return jsonResponse([post]);
      if (url.endsWith("/review")) {
        const body = JSON.parse(String(init?.body));
        requests.push(body);
        post = { ...post, content: body.text, presentation: {}, review_key: "rk-new" };
        return jsonResponse(post);
      }
      if (url.endsWith("/policy")) return jsonResponse({ enabled: true });
      if (url.endsWith("/materials")) return jsonResponse({ sources: [] });
      return jsonResponse([]);
    }));
    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics")} />);
    await user.click(await screen.findByText(/#7 · 待审核/));
    const approve = container.querySelector("[data-approve-dynamic]") as HTMLButtonElement;
    expect(approve).toBeDisabled();
    expect(screen.getByText("邀请关系已失效")).toBeVisible();
    const caption = container.querySelector("[data-dynamic-textarea]") as HTMLTextAreaElement;
    fireEvent.change(caption, { target: { value: "袖口比剧情还抢戏。" } });
    await user.click(screen.getByText("编辑 @"));
    await user.click(screen.getByRole("button", { name: "保存提及" }));
    await waitFor(() => expect(approve).toBeEnabled());
    expect(requests).toEqual([{ action: "edit", mentions: [], text: "袖口比剧情还抢戏。", review_key: "rk-7" }]);
    expect(screen.queryByText("邀请关系已失效")).not.toBeInTheDocument();
    expect(caption.value).toBe("袖口比剧情还抢戏。");
  });

  it("preserves inline draft edits across manual refreshes and clears them on reject", async () => {
    const user = userEvent.setup();
    let currentPosts: DynamicPost[] = [makePost(1), makePost(2)];
    const reviewCalls: Array<{ postId: string; body: unknown }> = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;

        if (url === "/api/v1/operations/dynamics/policy") {
          return jsonResponse({ enabled: true, auto_publish: false });
        }
        if (url === "/api/v1/operations/dynamics/posts") return jsonResponse(currentPosts);
        if (url === "/api/v1/operations/dynamics/decisions") return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/materials") return jsonResponse({ sources: [] });
        if (url.startsWith("/api/v1/operations/dynamics/memories")) return jsonResponse([]);

        if (url.endsWith("/review") && method === "POST") {
          const postId = url.split("/").slice(-2)[0];
          reviewCalls.push({ postId, body });
          if (body.action === "reject") {
            currentPosts = currentPosts.map((p) =>
              String(p.id) === postId ? { ...p, status: "rejected" } : p
            );
          }
          return jsonResponse(currentPosts[0]);
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics")} />);

    const post1Btn = (await container.querySelector('[data-post-id="1"]')) ||
      (await screen.findByText(/#1 · 待审核/));
    await user.click(post1Btn);

    const textarea = container.querySelector("[data-dynamic-textarea]") as HTMLTextAreaElement;
    await user.clear(textarea);
    await user.type(textarea, "编辑但尚未保存的动态文案");

    // Manual refresh preserves unsaved local edit for post #1
    await user.click(container.querySelector("[data-refresh-dynamics]") as HTMLElement);
    await waitFor(() => {
      expect(
        (container.querySelector("[data-dynamic-textarea]") as HTMLTextAreaElement).value
      ).toBe("编辑但尚未保存的动态文案");
    });

    // Reject clears edited text and deselects post
    await user.click(container.querySelector("[data-reject-dynamic]") as HTMLElement);
    await waitFor(() => {
      expect(reviewCalls.some((c) => c.postId === "1" && (c.body as { action: string }).action === "reject")).toBe(true);
      expect(container.querySelector("[data-dynamic-textarea]")).toBeNull();
    });
  });

  it("refreshes into publish_uncertain and disables publish on publish error", async () => {
    const user = userEvent.setup();
    let currentPost = makePost(5, { status: "approved", content: "待发布的动态" });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        if (url === "/api/v1/operations/dynamics/policy") {
          return jsonResponse({ enabled: true, auto_publish: false });
        }
        if (url === "/api/v1/operations/dynamics/posts") return jsonResponse([currentPost]);
        if (url === "/api/v1/operations/dynamics/decisions") return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/materials") return jsonResponse({ sources: [] });
        if (url.startsWith("/api/v1/operations/dynamics/memories")) return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/posts/5/publish" && method === "POST") {
          currentPost = makePost(5, {
            status: "publish_uncertain",
            content: "待发布的动态",
            error: "响应超时",
          });
          return jsonResponse({ detail: "提交响应超时" }, 504);
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics")} />);
    await user.click(await screen.findByText(/#5 · 已审核/));

    const publishBtn = container.querySelector("[data-publish-dynamic]") as HTMLButtonElement;
    expect(publishBtn).toBeEnabled();
    await user.click(publishBtn);

    await waitFor(() => {
      expect(publishBtn).toBeDisabled();
      expect(container.querySelector("[data-publish-uncertain-notice]")?.textContent).toContain(
        "请核对 B 站动态与发布回执。"
      );
    });
  });

  it("handles background poll throttling and keeps dirty editor readOnly when removed to terminal state", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    let postsFetchCount = 0;
    let currentPosts: DynamicPost[] = [makePost(9, { status: "pending_review" })];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/operations/dynamics/policy") return jsonResponse({ enabled: true });
        if (url === "/api/v1/operations/dynamics/posts") {
          postsFetchCount += 1;
          return jsonResponse(currentPosts);
        }
        if (url === "/api/v1/operations/dynamics/decisions") return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/materials") return jsonResponse({ sources: [] });
        if (url.startsWith("/api/v1/operations/dynamics/memories")) return jsonResponse([]);
        return jsonResponse({});
      })
    );

    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics")} />);
    await waitFor(() => expect(postsFetchCount).toBeGreaterThanOrEqual(1));

    await user.click(await screen.findByText(/#9 · 待审核/));
    const textarea = container.querySelector("[data-dynamic-textarea]") as HTMLTextAreaElement;
    await user.type(textarea, " · 本地追加");

    // Advance 10s so background poll runs once while post #9 turns terminal ("published")
    currentPosts = [makePost(9, { status: "published" })];
    await act(async () => {
      vi.advanceTimersByTime(10_500);
    });

    await waitFor(() => {
      expect(container.querySelector("[data-detached-notice]")?.textContent).toContain(
        "草稿已移出当前列表，本地修改可复制。"
      );
    });
    const detachedTextarea = container.querySelector("[data-dynamic-textarea]") as HTMLTextAreaElement;
    expect(detachedTextarea.readOnly).toBe(true);
    expect(detachedTextarea.disabled).toBe(false);
    expect(detachedTextarea.value).toContain("本地追加");
  });

  it("renders comment card participants, deduplicated links, card images with onError fallback, and inline edit apply", async () => {
    const user = userEvent.setup();

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        if (url === "/api/v1/operations/dynamics/policy") return jsonResponse({ enabled: true });
        if (url === "/api/v1/operations/dynamics/posts") {
          return jsonResponse([
            makePost(12, {
              comment_card: {
                page_count: 1,
                omitted: 2,
                missing: 1,
                comments: [
                  { author: "粉丝A", uid: 42, quote: "这条太有趣了", time_label: "今天 12:00" },
                ],
                links: [
                  { bvid: "BV1card1", url: "https://www.bilibili.com/video/BV1card1#reply1" },
                  { bvid: "BV1card1", url: "https://www.bilibili.com/video/BV1card1#reply2" },
                ],
              },
              sources: [
                {
                  type: "comment",
                  text: "同视频重复链接不应再展示",
                  source_url: "https://www.bilibili.com/video/BV1card1#reply9",
                },
                {
                  type: "video",
                  text: "另一个来源视频",
                  source_url: "https://www.bilibili.com/video/BV1other2",
                },
                {
                  type: "comment",
                  text: "同一视频的补充材料仍展示",
                  source_url: "https://www.bilibili.com/video/BV1other2#reply7",
                },
              ],
            }),
          ]);
        }
        if (url === "/api/v1/operations/dynamics/decisions") return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/materials") return jsonResponse({ sources: [] });
        if (url.startsWith("/api/v1/operations/dynamics/memories")) return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/edits/req-42/apply" && method === "POST") {
          return jsonResponse({ request_id: "req-42", status: "applied", platform_id: "dyn-999" });
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics/edits/req-42")} />);

    await user.click(await screen.findByText(/#12 · 待审核/));

    // Participants, omitted/missing notices, and deduplicated BVID links
    expect(container.querySelector("[data-comment-card-participants]")?.textContent).toContain(
      "粉丝A"
    );
    expect(screen.getByText(/已略去 2 条未展示评论/)).toBeInTheDocument();
    expect(screen.getByText(/另有 1 条关联评论已缺失或不可读/)).toBeInTheDocument();
    const cardLinks = container.querySelectorAll("[data-comment-card-links] a");
    expect(cardLinks).toHaveLength(1);
    expect(cardLinks[0].textContent).toBe("打开原评论 · BV1card1");

    // Duplicate BV1card1 source_url suppressed inside sources list, while BV1other2 renders
    expect(container.querySelectorAll('[data-dynamic-sources] a[href*="BV1card1"]')).toHaveLength(0);
    expect(container.querySelectorAll('[data-dynamic-sources] a[href*="BV1other2"]')).toHaveLength(1);
    expect(container.querySelector("[data-dynamic-sources]")).toHaveTextContent("同一视频的补充材料仍展示");

    // Comment card image error displays accessible fallback
    const cardImg = container.querySelector("img.commentCardImage, img[src*='comment-card']") as HTMLImageElement;
    expect(cardImg?.src).toContain("/api/v1/operations/dynamics/posts/12/comment-card?page=1");
    fireEvent.error(cardImg);
    expect(await screen.findByText(/评论引用图第 1 页加载失败/)).toBeInTheDocument();

    // Inline dynamic edit apply from route #dynamics/edits/req-42
    expect(screen.getByLabelText("发布请求编号")).toBeInTheDocument();
    expect(container.textContent).not.toContain("request_id");
    const applyBtn = container.querySelector("[data-apply-dynamic-edit]") as HTMLButtonElement;
    expect((container.querySelector("[data-dynamic-edit-request-id]") as HTMLInputElement).value).toBe(
      "req-42"
    );
    await user.click(applyBtn);
    await waitFor(() => {
      expect(container.querySelector("[data-dynamic-edit-status]")?.textContent).toContain(
        "已核对原动态更新"
      );
      expect(applyBtn).toBeDisabled();
    });
  });

  it("supports publish_failed editing, inline published dynamic edit, and redrafting", async () => {
    const user = userEvent.setup();
    const editRequests: Array<{ postId: string; body: unknown }> = [];
    const redraftRequests: Array<{ postId: string; body: unknown }> = [];
    let currentPosts: DynamicPost[] = [
      makePost(20, { status: "publish_failed", content: "发布失败的原稿", error: "平台拒绝" }),
      makePost(21, {
        status: "published",
        content: "十袋米当日常？白饭刚揭盖。",
        outgoing_links: [
          "https://www.bilibili.com/video/BV1q5WZ6HEFD#reply325013871744",
          "https://www.bilibili.com/video/BV1q5WZ6HEFD#reply325013871745",
        ],
        source_comment_card: {
          page_count: 1,
          comments: [{ author: "风月星云的大肥鱼", uid: 3747587614050633, quote: "十袋米也就我一天的量吧" }],
          links: [{ bvid: "BV1q5WZ6HEFD", url: "https://www.bilibili.com/video/BV1q5WZ6HEFD#reply325013871744" }],
        },
        sources: [
          {
            id: "comment:BV1q5WZ6HEFD:321197068865:325013871744",
            type: "public_comment",
            text: "十袋米也就我一天的量吧",
            source_url: "https://www.bilibili.com/video/BV1q5WZ6HEFD#reply325013871744",
          },
        ],
        receipt: { dynamic_id: "1275098382031912982" },
      }),
    ];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const method = (init?.method || "GET").toUpperCase();
        const body = init?.body ? JSON.parse(String(init.body)) : undefined;
        if (url === "/api/v1/operations/dynamics/policy") return jsonResponse({ enabled: true });
        if (url === "/api/v1/operations/dynamics/posts") return jsonResponse(currentPosts);
        if (url === "/api/v1/operations/dynamics/decisions") return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/materials") return jsonResponse({ sources: [] });
        if (url.startsWith("/api/v1/operations/dynamics/memories")) return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/posts/21/edit" && method === "POST") {
          editRequests.push({ postId: "21", body });
          currentPosts = currentPosts.map((p) =>
            p.id === 21
              ? { ...p, content: body.caption, outgoing_links: ["https://www.bilibili.com/video/BV1q5WZ6HEFD#reply325013871744"] }
              : p
          );
          return jsonResponse({
            request_id: "edit-req-21",
            post_id: 21,
            platform_id: "1275098382031912982",
            caption: body.caption,
            outgoing: `${body.caption}\n\nhttps://www.bilibili.com/video/BV1q5WZ6HEFD#reply325013871744`,
            status: "applied",
            error: null,
          });
        }
        if (url === "/api/v1/operations/dynamics/posts/21/redraft" && method === "POST") {
          redraftRequests.push({ postId: "21", body });
          const created = makePost(22, { status: "pending_review", content: body.text });
          currentPosts = [created, ...currentPosts];
          return jsonResponse(created);
        }
        return jsonResponse({});
      })
    );

    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics")} />);

    // 1. publish_failed post is visible in 待处理 and editable
    const failedBtn = await screen.findByText(/#20 · 发布失败/);
    await user.click(failedBtn);
    const failedTextarea = container.querySelector("[data-dynamic-textarea]") as HTMLTextAreaElement;
    expect(failedTextarea.readOnly).toBe(false);
    expect(container.querySelector("[data-save-dynamic-caption]")).toBeInTheDocument();

    // 2. Switch to 历史 and open post #21 for inline edit and redraft
    await user.click(screen.getByRole("radio", { name: "历史" }));
    await user.click(await screen.findByText(/#21 · 已发布/));
    expect(Array.from(container.querySelectorAll("[data-dynamic-footer] a"), (a) => a.getAttribute("href")))
      .toEqual(currentPosts[1].outgoing_links);

    const editTextarea = container.querySelector("[data-published-edit-textarea]") as HTMLTextAreaElement;
    const linksCheckbox = container.querySelector("[data-published-include-links]") as HTMLInputElement;
    const cardCheckbox = container.querySelector("[data-published-include-card]") as HTMLInputElement;
    expect(linksCheckbox.checked).toBe(true);
    expect(cardCheckbox.checked).toBe(true);
    await user.clear(editTextarea);
    await user.type(editTextarea, "刷到视频评论区有意思的十袋米梗，我也来凑个热闹。");
    await user.click(container.querySelector("[data-submit-published-edit]") as HTMLButtonElement);

    await waitFor(() => {
      expect(editRequests).toHaveLength(1);
      expect(editRequests[0].body).toEqual({
        caption: "刷到视频评论区有意思的十袋米梗，我也来凑个热闹。",
        include_source_links: true,
        include_comment_card: true,
        apply: true,
      });
    });

    // 3. Redraft creates post #22 and switches back to 待处理 selecting #22
    await user.click(container.querySelector("[data-redraft-dynamic]") as HTMLButtonElement);
    await waitFor(() => {
      expect(redraftRequests).toHaveLength(1);
      expect(container.querySelector('[data-post-id="22"]')).toHaveAttribute("aria-current", "true");
    });
  });

  it("replaces a published dynamic's picture in place without changing caption or creating another post", async () => {
    const user = userEvent.setup();
    const replacement = { asset_id: "replacement", sha256: "a".repeat(64), title: "替换图", enabled: true, usage_scope: "all_channels" };
    let post = makePost(23, { status: "published", content: "原发布正文", meme_id: "old", receipt: { dynamic_id: "1280000000000000001" } });
    const requests: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/posts")) return jsonResponse([post]);
      if (url.includes("/api/v1/persona/memes?picker=true")) return jsonResponse({ items: [replacement] });
      if (url.endsWith("/posts/23/edit")) {
        const body = JSON.parse(String(init?.body));
        requests.push(body);
        post = { ...post, meme_id: replacement.asset_id };
        return jsonResponse({ request_id: "edit-23", status: "applied", platform_id: "1280000000000000001", replacement_image: replacement });
      }
      if (url.endsWith("/policy")) return jsonResponse({ enabled: true });
      if (url.endsWith("/materials")) return jsonResponse({ sources: [] });
      return jsonResponse([]);
    }));
    const { container } = render(<DynamicsPage route={parseHashRoute("#dynamics")} />);
    await user.click(screen.getByRole("radio", { name: "历史" }));
    await user.click(await screen.findByText(/#23 · 已发布/));
    await user.click(screen.getByRole("button", { name: "选择替换配图" }));
    await user.click(await screen.findByRole("button", { name: "选用替换图" }));
    expect(requests).toEqual([]);
    expect(container.querySelector("[data-published-edit-textarea]")).toBeDisabled();
    await user.click(container.querySelector("[data-submit-published-edit]") as HTMLButtonElement);
    await waitFor(() => expect(requests).toEqual([{
      caption: "原发布正文", replacement_image: { asset_id: replacement.asset_id, sha256: replacement.sha256 }, apply: true,
    }]));
    expect(post.id).toBe(23);
    expect(post.content).toBe("原发布正文");
  });

  it("keeps autoPublish unchecked while loading and surfaces retryable errors when policy or materials fail", async () => {
    const user = userEvent.setup();
    let policyFails = true;
    let materialsFails = true;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url === "/api/v1/operations/dynamics/policy") {
          if (policyFails) return jsonResponse({ detail: "策略服务暂不可用" }, 503);
          return jsonResponse({ enabled: true, auto_publish: false });
        }
        if (url === "/api/v1/operations/dynamics/materials") {
          if (materialsFails) return jsonResponse({ detail: "材料接口超时" }, 504);
          return jsonResponse({ sources: [] });
        }
        if (url === "/api/v1/operations/dynamics/posts") return jsonResponse([]);
        if (url === "/api/v1/operations/dynamics/decisions") return jsonResponse([]);
        if (url.startsWith("/api/v1/operations/dynamics/memories")) return jsonResponse([]);
        return jsonResponse({});
      })
    );

    render(<DynamicsPage route={parseHashRoute("#dynamics")} />);

    const autoPublishCheckbox = document.getElementById("dynamic-auto-publish") as HTMLInputElement;
    expect(autoPublishCheckbox.checked).toBe(false);

    await waitFor(() => {
      expect(document.getElementById("dynamic-mode")?.textContent).toBe("读取失败");
    });
    expect(screen.getByText(/动态策略读取失败/)).toBeInTheDocument();
    expect(screen.getByText(/近期可取材材料读取失败/)).toBeInTheDocument();

    policyFails = false;
    materialsFails = false;
    const retryButtons = screen.getAllByRole("button", { name: "重试" });
    await user.click(retryButtons[0]);

    await waitFor(() => {
      expect(document.getElementById("dynamic-mode")?.textContent).toBe("已允许动态 · 人工审核");
    });
    expect(screen.queryByText(/动态策略读取失败/)).not.toBeInTheDocument();
    expect(screen.queryByText(/近期可取材材料读取失败/)).not.toBeInTheDocument();
    expect(autoPublishCheckbox.checked).toBe(false);
  });
});
