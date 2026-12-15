import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WardrobePanel } from "./WardrobePanel";
import type { EmbodimentOutfit, EmbodimentStateResponse } from "./types";

function makeOutfit(overrides: Partial<EmbodimentOutfit> = {}): EmbodimentOutfit {
  return {
    outfit_id: "default_q_maid",
    name: "深蓝女仆装",
    form_variant: "q",
    description: "深蓝女仆装搭配白色鲸鱼围裙。",
    visual_guidance: "",
    is_builtin: true,
    reference_available: true,
    reference_source: "builtin",
    reference_sha256: "abc123",
    preview_url: "/api/v1/persona/embodiment/whale/outfits/default_q_maid/reference?sha256=abc123",
    thumbnail_url: "/api/v1/persona/embodiment/whale/outfits/default_q_maid/reference?sha256=abc123&thumbnail=true",
    ...overrides,
  };
}

function makeState(overrides: Partial<EmbodimentStateResponse> = {}): EmbodimentStateResponse {
  const qOutfit = makeOutfit();
  const matureOutfit = makeOutfit({
    outfit_id: "default_mature_outfit",
    name: "成女常服与玛丽珍鞋",
    form_variant: "mature",
    description: "深蓝连衣裙搭配深蓝玛丽珍鞋与蓝鲸尾。",
    visual_guidance: "Keep distinct legs and whale tail.",
    reference_sha256: "def456",
    preview_url: "/api/v1/persona/embodiment/whale/outfits/default_mature_outfit/reference?sha256=def456",
    thumbnail_url:
      "/api/v1/persona/embodiment/whale/outfits/default_mature_outfit/reference?sha256=def456&thumbnail=true",
  });
  return {
    character_id: "whale",
    physical_traits: {
      hair: "蓝紫渐层长发",
      eyes: "海蓝色",
      ears: "鱼鳍耳",
    },
    active_form: "q",
    active_outfit_id: "default_q_maid",
    active_outfit: qOutfit,
    visual_self_anchor_enabled: true,
    outfits: [qOutfit, matureOutfit],
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("WardrobePanel", () => {
  afterEach(() => {
    document.head.innerHTML = "";
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("shows loading state, renders summary with physical traits and studioPath URLs, and recovers from load error", async () => {
    const user = userEvent.setup();
    const base = document.createElement("base");
    base.setAttribute("href", "/studio/");
    document.head.appendChild(base);

    const firstLoad = deferred<Response>();
    let callCount = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/image-adapters")) {
        return Response.json({ adapters: [] });
      }
      callCount += 1;
      if (callCount === 1) return firstLoad.promise;
      return Response.json(makeState());
    });
    vi.stubGlobal("fetch", fetchMock);

    render(<WardrobePanel characterId="whale" characterName="大肥鱼" />);

    expect(screen.getByText("正在读取形象与衣橱…")).toBeInTheDocument();

    firstLoad.resolve(
      new Response(JSON.stringify({ code: "ERR", message: "后端暂时不可用" }), {
        status: 500,
        headers: { "Content-Type": "application/json" },
      })
    );

    await screen.findByText(/读取形象与衣橱失败：后端暂时不可用/);
    await user.click(screen.getByRole("button", { name: "重试" }));

    await screen.findByText("当前形象 · 大肥鱼");
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/studio/api/v1/persona/embodiment/whale",
      expect.objectContaining({ method: "GET" })
    );

    expect(screen.getByText("固定外貌特征（来自 core.appearance，只读）")).toBeInTheDocument();
    expect(screen.getByText("蓝紫渐层长发")).toBeInTheDocument();
    expect(screen.getByText("海蓝色")).toBeInTheDocument();
    expect(screen.getByText("鱼鳍耳")).toBeInTheDocument();

    const previewImg = screen.getByAltText("深蓝女仆装 预览图") as HTMLImageElement;
    expect(previewImg.getAttribute("src")).toBe(
      "/studio/api/v1/persona/embodiment/whale/outfits/default_q_maid/reference?sha256=abc123"
    );
  });

  it("switches form, wears another outfit, and edits outfit metadata", async () => {
    const user = userEvent.setup();
    let currentState = makeState();

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method || "GET";
      if (url.endsWith("/api/v1/persona/embodiment/whale") && method === "GET") {
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/state") && method === "PATCH") {
        const body = JSON.parse(String(init?.body)) as {
          active_form?: "q" | "mature";
          active_outfit_id?: string;
        };
        const targetOutfit = body.active_outfit_id
          ? currentState.outfits.find((o) => o.outfit_id === body.active_outfit_id)
          : undefined;
        const nextForm =
          body.active_form ??
          (targetOutfit && targetOutfit.form_variant !== "both"
            ? targetOutfit.form_variant
            : currentState.active_form);
        const nextOutfitId =
          body.active_outfit_id ?? (nextForm === "mature" ? "default_mature_outfit" : "default_q_maid");
        const nextActive = currentState.outfits.find((o) => o.outfit_id === nextOutfitId)!;
        currentState = {
          ...currentState,
          active_form: nextForm,
          active_outfit_id: nextOutfitId,
          active_outfit: nextActive,
        };
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/outfits/default_q_maid") && method === "PUT") {
        const body = JSON.parse(String(init?.body)) as {
          name?: string;
          description?: string;
          visual_guidance?: string;
        };
        const updatedOutfits = currentState.outfits.map((o) =>
          o.outfit_id === "default_q_maid"
            ? {
                ...o,
                name: body.name ?? o.name,
                description: body.description ?? o.description,
                visual_guidance: body.visual_guidance ?? o.visual_guidance,
              }
            : o
        );
        currentState = {
          ...currentState,
          outfits: updatedOutfits,
          active_outfit: updatedOutfits.find((o) => o.outfit_id === currentState.active_outfit_id),
        };
        return Response.json(currentState);
      }
      return Response.json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const { container } = render(<WardrobePanel characterId="whale" />);
    await screen.findByText("当前形象");

    const qToggle = container.querySelector<HTMLButtonElement>('[data-embodiment-form="q"]')!;
    const matureToggle = container.querySelector<HTMLButtonElement>('[data-embodiment-form="mature"]')!;
    expect(qToggle).toHaveAttribute("aria-pressed", "true");
    expect(matureToggle).toHaveAttribute("aria-pressed", "false");

    // Switch to mature form
    await user.click(matureToggle);
    await waitFor(() => expect(matureToggle).toHaveAttribute("aria-pressed", "true"));
    expect(screen.getByAltText("成女常服与玛丽珍鞋 预览图")).toBeInTheDocument();

    // Wear Q maid outfit directly from grid
    const qCard = container.querySelector<HTMLElement>('[data-outfit-id="default_q_maid"]')!;
    const wearBtn = within(qCard).getByRole("button", { name: "穿这套" });
    await user.click(wearBtn);
    await waitFor(() => expect(qToggle).toHaveAttribute("aria-pressed", "true"));
    expect(within(qCard).queryByRole("button", { name: "穿这套" })).toBeNull();
    expect(within(qCard).getByText("当前穿着")).toBeInTheDocument();

    // Edit built-in outfit inline: form_variant select must stay disabled for builtin
    await user.click(within(qCard).getByRole("button", { name: "编辑" }));
    const editFormSelect = within(qCard).getByLabelText(/适用形态/) as HTMLSelectElement;
    expect(editFormSelect.disabled).toBe(true);
    const editDesc = within(qCard).getByLabelText("外观描述") as HTMLTextAreaElement;
    fireEvent.change(editDesc, { target: { value: "深蓝海军风女仆装与鲸鱼围裙。" } });
    await user.click(within(qCard).getByRole("button", { name: "保存造型" }));

    await waitFor(() => {
      expect(within(qCard).getByText("深蓝海军风女仆装与鲸鱼围裙。")).toBeInTheDocument();
    });
  });

  it("creates custom outfit, uploads and clears reference, deletes custom outfit with confirmation, and toggles A/B anchor", async () => {
    const user = userEvent.setup();
    let currentState = makeState();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method || "GET";
      if (url.endsWith("/api/v1/persona/embodiment/whale") && method === "GET") {
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/outfits") && method === "POST") {
        const body = JSON.parse(String(init?.body)) as {
          name: string;
          form_variant: "q" | "mature" | "both";
          description: string;
          visual_guidance?: string;
        };
        const created = makeOutfit({
          outfit_id: "outfit_hoodie",
          name: body.name,
          form_variant: body.form_variant,
          description: body.description,
          visual_guidance: body.visual_guidance || "",
          is_builtin: false,
          reference_available: false,
          reference_source: null,
          reference_sha256: null,
          preview_url: null,
          thumbnail_url: null,
        });
        currentState = { ...currentState, outfits: [...currentState.outfits, created] };
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/outfits/outfit_hoodie/reference") && method === "PUT") {
        const updated = currentState.outfits.map((o) =>
          o.outfit_id === "outfit_hoodie"
            ? {
                ...o,
                reference_available: true,
                reference_source: "wardrobe",
                reference_sha256: "custom123",
                preview_url: "/api/v1/persona/embodiment/whale/outfits/outfit_hoodie/reference?sha256=custom123",
                thumbnail_url:
                  "/api/v1/persona/embodiment/whale/outfits/outfit_hoodie/reference?sha256=custom123&thumbnail=true",
              }
            : o
        );
        currentState = { ...currentState, outfits: updated };
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/outfits/outfit_hoodie/reference") && method === "DELETE") {
        const updated = currentState.outfits.map((o) =>
          o.outfit_id === "outfit_hoodie"
            ? {
                ...o,
                reference_available: false,
                reference_source: null,
                reference_sha256: null,
                preview_url: null,
                thumbnail_url: null,
              }
            : o
        );
        currentState = { ...currentState, outfits: updated };
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/outfits/outfit_hoodie") && method === "DELETE") {
        currentState = {
          ...currentState,
          outfits: currentState.outfits.filter((o) => o.outfit_id !== "outfit_hoodie"),
        };
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/settings") && method === "PUT") {
        const body = JSON.parse(String(init?.body)) as { enabled: boolean };
        currentState = { ...currentState, visual_self_anchor_enabled: body.enabled };
        return Response.json({ enabled: body.enabled });
      }
      return Response.json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    const { container } = render(<WardrobePanel characterId="whale" />);
    await screen.findByText("衣橱造型");

    // Builtin outfits should NOT show delete button
    const builtinCard = container.querySelector<HTMLElement>('[data-outfit-id="default_q_maid"]')!;
    expect(within(builtinCard).queryByRole("button", { name: "删除" })).toBeNull();

    // Add custom outfit
    await user.type(document.getElementById("wardrobe-new-name")!, "浅灰连帽卫衣配牛仔短裤");
    await user.selectOptions(document.getElementById("wardrobe-new-variant")!, "both");
    await user.type(document.getElementById("wardrobe-new-description")!, "宽松浅灰卫衣与浅蓝牛仔短裤。");
    await user.type(document.getElementById("wardrobe-new-guidance")!, "保留鲸鱼鳍耳。");
    await user.click(document.getElementById("wardrobe-add-submit")!);

    const customCard = await waitFor(() => {
      const el = container.querySelector<HTMLElement>('[data-outfit-id="outfit_hoodie"]');
      expect(el).not.toBeNull();
      return el!;
    });
    expect(within(customCard).getByText("宽松浅灰卫衣与浅蓝牛仔短裤。")).toBeInTheDocument();
    expect((document.getElementById("wardrobe-new-name") as HTMLInputElement).value).toBe("");

    // Client-side validation rejects non-PNG/JPEG and > 4 MiB files without calling fetch
    const fileInput = within(customCard).getByLabelText("上传「浅灰连帽卫衣配牛仔短裤」参考图") as HTMLInputElement;
    const callsBeforeValidation = fetchMock.mock.calls.length;
    const invalidFile = new File(["hello"], "bad.txt", { type: "text/plain" });
    fireEvent.change(fileInput, { target: { files: [invalidFile] } });
    expect(screen.getByRole("alert")).toHaveTextContent("请选择不超过 4 MiB 的 PNG 或 JPEG 图片。");
    expect(fetchMock.mock.calls.length).toBe(callsBeforeValidation);

    // Valid PNG upload succeeds with raw File and Content-Type header
    const pngFile = new File([new Uint8Array([137, 80, 78, 71])], "hoodie.png", { type: "image/png" });
    fireEvent.change(fileInput, { target: { files: [pngFile] } });
    await waitFor(() => {
      expect(within(customCard).getByAltText("浅灰连帽卫衣配牛仔短裤 参考图")).toBeInTheDocument();
    });
    const putRefCall = fetchMock.mock.calls.find(
      ([u, opts]) =>
        String(u).endsWith("/outfits/outfit_hoodie/reference") && (opts as RequestInit)?.method === "PUT"
    )!;
    expect(new Headers((putRefCall[1] as RequestInit).headers).get("content-type")).toBe("image/png");
    expect((putRefCall[1] as RequestInit).body).toBe(pngFile);

    // Clear custom reference: cancelled confirm does not call DELETE
    const clearRefBtn = within(customCard).getByRole("button", { name: "恢复默认图" });
    expect(clearRefBtn).not.toBeDisabled();
    confirmSpy.mockReturnValueOnce(false);
    await user.click(clearRefBtn);
    expect(confirmSpy).toHaveBeenCalledTimes(1);
    expect(
      fetchMock.mock.calls.some(
        ([u, opts]) =>
          String(u).endsWith("/outfits/outfit_hoodie/reference") && (opts as RequestInit)?.method === "DELETE"
      )
    ).toBe(false);

    // Confirmed clear reference calls DELETE and refreshes state
    confirmSpy.mockReturnValueOnce(true);
    await user.click(clearRefBtn);
    await waitFor(() => expect(clearRefBtn).toBeDisabled());

    // Delete custom outfit: cancelled confirm keeps card; confirmed deletes card
    const deleteBtn = within(customCard).getByRole("button", { name: "删除" });
    confirmSpy.mockReturnValueOnce(false);
    await user.click(deleteBtn);
    expect(container.querySelector('[data-outfit-id="outfit_hoodie"]')).not.toBeNull();

    confirmSpy.mockReturnValueOnce(true);
    await user.click(deleteBtn);
    await waitFor(() => {
      expect(container.querySelector('[data-outfit-id="outfit_hoodie"]')).toBeNull();
    });

    // Private-chat visual anchor toggle defaults to true and updates via PUT settings
    const anchorCheckbox = screen.getByLabelText("私聊常驻视觉锚定") as HTMLInputElement;
    expect(anchorCheckbox.checked).toBe(true);
    await user.click(anchorCheckbox);
    await waitFor(() => expect(anchorCheckbox.checked).toBe(false));
    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/v1/persona/embodiment/settings",
      expect.objectContaining({
        method: "PUT",
        body: JSON.stringify({ enabled: false }),
      })
    );
  });

  it("discards stale GET responses when characterId changes rapidly", async () => {
    const slowWhale = deferred<Response>();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/v1/persona/embodiment/whale")) return slowWhale.promise;
        if (url.endsWith("/api/v1/persona/embodiment/fox")) {
          return Response.json(
            makeState({
              character_id: "fox",
              active_outfit_id: "fox_default",
              active_outfit: makeOutfit({
                outfit_id: "fox_default",
                name: "狐仙巫女服",
                form_variant: "both",
                description: "红白巫女服。",
              }),
              outfits: [
                makeOutfit({
                  outfit_id: "fox_default",
                  name: "狐仙巫女服",
                  form_variant: "both",
                  description: "红白巫女服。",
                }),
              ],
            })
          );
        }
        return Response.json({});
      })
    );

    const { rerender } = render(<WardrobePanel characterId="whale" />);
    rerender(<WardrobePanel characterId="fox" />);

    await screen.findByRole("heading", { name: "狐仙巫女服" });
    slowWhale.resolve(Response.json(makeState()));
    await new Promise((r) => setTimeout(r, 10));

    expect(screen.getByRole("heading", { name: "狐仙巫女服" })).toBeInTheDocument();
    expect(screen.queryByText("深蓝女仆装")).toBeNull();
  });

  it("shows empty LoRA fallback notice when unmounted and supports selecting LoRA adapter, scale, triggers, and reference_mode", async () => {
    const user = userEvent.setup();
    let currentState = makeState();
    let adaptersList: Array<Record<string, unknown>> = [];

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method || "GET";
      if (url.endsWith("/api/v1/persona/embodiment/image-adapters")) {
        return Response.json({
          backend_id: "flux2_klein",
          base_model: "FLUX.2-klein",
          revision: "rev1",
          supported_sizes: ["1024x1024", "896x1152"],
          max_adapters: 2,
          gateway_available: true,
          status: "ready",
          message: adaptersList.length ? "" : "未挂载 LoRA，当前自动使用参考图生图",
          adapters: adaptersList,
        });
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale") && method === "GET") {
        return Response.json(currentState);
      }
      if (url.endsWith("/api/v1/persona/embodiment/whale/outfits") && method === "POST") {
        const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
        const created = makeOutfit({
          outfit_id: "outfit_lora",
          name: String(body.name),
          form_variant: body.form_variant as "q" | "mature" | "both",
          description: String(body.description),
          adapter_id: (body.adapter_id as string | null) ?? null,
          adapter_scale: (body.adapter_scale as number | null) ?? null,
          trigger_words: String(body.trigger_words ?? ""),
          reference_mode: (body.reference_mode as "auto") ?? "auto",
          is_builtin: false,
        });
        currentState = { ...currentState, outfits: [...currentState.outfits, created] };
        return Response.json(currentState);
      }
      return Response.json({});
    });
    vi.stubGlobal("fetch", fetchMock);

    // 1. Empty adapters shows friendly fallback status.
    const { unmount } = render(<WardrobePanel characterId="whale" />);
    const notices = await screen.findAllByText(/未挂载 LoRA，当前自动使用参考图生图/);
    expect(notices.length).toBeGreaterThan(0);
    unmount();

    // 2. Populated adapters allows selecting adapter, auto-filling scale & triggers, and creating outfit.
    adaptersList = [
      {
        id: "whale_q_maid",
        base_model: "FLUX.2-klein",
        revision: "sha256:1",
        default_scale: 0.9,
        supports_reference_image: true,
        trigger_words: ["whale_chibi", "maid"],
        recommended_sizes: ["1024x1024"],
        notes: "",
        compatible: true,
      },
    ];
    const { container } = render(<WardrobePanel characterId="whale" />);
    await screen.findByText("衣橱造型");

    const adapterSelect = document.getElementById("wardrobe-new-adapter") as HTMLSelectElement;
    await waitFor(() => {
      expect(within(adapterSelect).getByRole("option", { name: "whale_q_maid" })).toBeInTheDocument();
    });
    await user.type(document.getElementById("wardrobe-new-name")!, "LoRA 女仆");
    await user.type(document.getElementById("wardrobe-new-description")!, "测试 LoRA 绑定。");
    await user.selectOptions(adapterSelect, "whale_q_maid");
    expect((document.getElementById("wardrobe-new-adapter-scale") as HTMLInputElement).value).toBe("0.9");
    expect((document.getElementById("wardrobe-new-trigger-words") as HTMLInputElement).value).toBe(
      "whale_chibi, maid"
    );
    await user.selectOptions(document.getElementById("wardrobe-new-reference-mode")!, "lora_only");
    await user.click(document.getElementById("wardrobe-add-submit")!);

    const loraCard = await waitFor(() => {
      const el = container.querySelector<HTMLElement>('[data-outfit-id="outfit_lora"]');
      expect(el).not.toBeNull();
      return el!;
    });
    expect(within(loraCard).getByText("LoRA: whale_q_maid (0.9)")).toBeInTheDocument();
  });
});
