import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { apiRequest, studioPath } from "@/shared/api/client";
import { emitNotice, errorMessage } from "@/shared/lib/errors";
import styles from "./WardrobePanel.module.css";
import type {
  EmbodimentForm,
  EmbodimentOutfit,
  EmbodimentOutfitCreateInput,
  EmbodimentOutfitFormVariant,
  EmbodimentOutfitUpdateInput,
  EmbodimentSettingsResponse,
  EmbodimentStatePatch,
  EmbodimentStateResponse,
} from "./types";

export interface WardrobePanelProps {
  characterId: string | null;
  characterName?: string;
  active?: boolean;
}

const MAX_REFERENCE_BYTES = 4 * 1024 * 1024;
const ALLOWED_REFERENCE_TYPES = new Set(["image/png", "image/jpeg"]);

const FORM_OPTIONS: ReadonlyArray<{ value: EmbodimentForm; label: string }> = [
  { value: "q", label: "Q 版" },
  { value: "mature", label: "成女" },
];

const VARIANT_LABELS: Record<EmbodimentOutfitFormVariant, string> = {
  q: "Q 版",
  mature: "成女",
  both: "Q 版 / 成女",
};

const TRAIT_LABELS: Record<string, string> = {
  summary: "外貌概要",
  hair: "发色与发型",
  eyes: "瞳色",
  ears: "耳部特征",
  tail: "尾部特征",
  height: "身高",
  build: "体型",
  skin: "肤色",
  accessories: "常驻特征",
};

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function normalizeEmbodimentState(raw: unknown, fallbackCharacterId: string): EmbodimentStateResponse {
  const rec = isPlainObject(raw) ? raw : {};
  const rawTraits = isPlainObject(rec.physical_traits) ? rec.physical_traits : {};
  const physicalTraits: Record<string, string> = {};
  for (const [key, val] of Object.entries(rawTraits)) {
    if (typeof val === "string" && val.trim()) {
      physicalTraits[key] = val;
    } else if (val != null && typeof val !== "object") {
      physicalTraits[key] = String(val);
    }
  }
  const activeForm: EmbodimentForm = rec.active_form === "mature" ? "mature" : "q";
  const outfits = Array.isArray(rec.outfits) ? (rec.outfits as EmbodimentOutfit[]) : [];
  const activeOutfitId = typeof rec.active_outfit_id === "string" ? rec.active_outfit_id : "";
  const activeOutfit =
    (isPlainObject(rec.active_outfit) ? (rec.active_outfit as unknown as EmbodimentOutfit) : undefined) ||
    outfits.find((item) => item.outfit_id === activeOutfitId);

  return {
    character_id: typeof rec.character_id === "string" ? rec.character_id : fallbackCharacterId,
    physical_traits: physicalTraits,
    active_form: activeForm,
    active_outfit_id: activeOutfitId,
    active_outfit: activeOutfit,
    visual_self_anchor_enabled: Boolean(rec.visual_self_anchor_enabled),
    default_references: isPlainObject(rec.default_references)
      ? (rec.default_references as EmbodimentStateResponse["default_references"])
      : undefined,
    outfits,
  };
}

function referenceSourceLabel(outfit: EmbodimentOutfit): string {
  if (!outfit.reference_available) return "暂无参考图";
  if (outfit.reference_source === "wardrobe") return "已上传自定义参考图";
  if (outfit.reference_source === "upload") return "全局自定义参考图";
  return "默认参考图";
}

function formLabel(form: EmbodimentOutfitFormVariant): string {
  return VARIANT_LABELS[form] || form;
}

interface EditDraft {
  name: string;
  formVariant: EmbodimentOutfitFormVariant;
  description: string;
  visualGuidance: string;
}

export function WardrobePanel({ characterId, characterName, active = true }: WardrobePanelProps) {
  const [state, setState] = useState<EmbodimentStateResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState("");
  const [actionError, setActionError] = useState("");
  const [failedImages, setFailedImages] = useState<Record<string, boolean>>({});

  const [editingOutfitId, setEditingOutfitId] = useState<string | null>(null);
  const [editDraft, setEditDraft] = useState<EditDraft>({
    name: "",
    formVariant: "both",
    description: "",
    visualGuidance: "",
  });

  const [newName, setNewName] = useState("");
  const [newVariant, setNewVariant] = useState<EmbodimentOutfitFormVariant>("both");
  const [newDescription, setNewDescription] = useState("");
  const [newGuidance, setNewGuidance] = useState("");

  const requestSeqRef = useRef(0);
  const characterIdRef = useRef<string | null>(characterId);
  const busyRef = useRef(false);
  characterIdRef.current = characterId;
  busyRef.current = busyKey !== null;

  const loadState = useCallback(async (targetId: string | null) => {
    const seq = ++requestSeqRef.current;
    if (!targetId) {
      setState(null);
      setLoading(false);
      setLoadError("");
      return;
    }

    setLoading(true);
    setLoadError("");
    try {
      const res = await apiRequest<EmbodimentStateResponse>(
        "/api/v1/persona/embodiment/{character_id}",
        {
          method: "GET",
          pathParams: { character_id: targetId },
        }
      );
      if (seq !== requestSeqRef.current || targetId !== characterIdRef.current) return;
      setState(normalizeEmbodimentState(res, targetId));
      setFailedImages({});
    } catch (error) {
      if (seq !== requestSeqRef.current || targetId !== characterIdRef.current) return;
      setLoadError(errorMessage(error));
    } finally {
      if (seq === requestSeqRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    setEditingOutfitId(null);
    setStatusMessage("");
    setActionError("");
    setState(null);
    if (!characterId || !active) return;
    void loadState(characterId);
  }, [characterId, active, loadState]);

  async function applyMutation(
    key: string,
    action: () => Promise<EmbodimentStateResponse>,
    successText: string
  ): Promise<boolean> {
    if (busyRef.current || !characterId) return false;
    const targetId = characterId;
    const seqAtStart = requestSeqRef.current;
    busyRef.current = true;
    setBusyKey(key);
    setActionError("");
    setStatusMessage("");
    try {
      const updated = await action();
      if (targetId !== characterIdRef.current || seqAtStart !== requestSeqRef.current) {
        return false;
      }
      setState(normalizeEmbodimentState(updated, targetId));
      setFailedImages({});
      setStatusMessage(successText);
      emitNotice(successText);
      return true;
    } catch (error) {
      if (targetId === characterIdRef.current) {
        const msg = errorMessage(error);
        setActionError(msg);
        emitNotice(msg, true);
      }
      return false;
    } finally {
      busyRef.current = false;
      setBusyKey(null);
    }
  }

  async function handleFormSwitch(nextForm: EmbodimentForm) {
    if (!state || !characterId || state.active_form === nextForm) return;
    await applyMutation(
      `form-${nextForm}`,
      () =>
        apiRequest<EmbodimentStateResponse, EmbodimentStatePatch>(
          "/api/v1/persona/embodiment/{character_id}/state",
          {
            method: "PATCH",
            pathParams: { character_id: characterId },
            body: { active_form: nextForm },
          }
        ),
      `已切换为${nextForm === "q" ? "Q 版" : "成女"}形态。`
    );
  }

  async function handleWearOutfit(outfit: EmbodimentOutfit) {
    if (!state || !characterId || state.active_outfit_id === outfit.outfit_id) return;
    await applyMutation(
      `wear-${outfit.outfit_id}`,
      () =>
        apiRequest<EmbodimentStateResponse, EmbodimentStatePatch>(
          "/api/v1/persona/embodiment/{character_id}/state",
          {
            method: "PATCH",
            pathParams: { character_id: characterId },
            body: { active_outfit_id: outfit.outfit_id },
          }
        ),
      `已换上「${outfit.name}」。`
    );
  }

  function startEditing(outfit: EmbodimentOutfit) {
    setActionError("");
    setEditingOutfitId(outfit.outfit_id);
    setEditDraft({
      name: outfit.name,
      formVariant: outfit.form_variant,
      description: outfit.description,
      visualGuidance: outfit.visual_guidance || "",
    });
  }

  async function handleEditSubmit(event: FormEvent, outfit: EmbodimentOutfit) {
    event.preventDefault();
    if (!characterId) return;
    const trimmedName = editDraft.name.trim();
    const trimmedDescription = editDraft.description.trim();
    if (!trimmedName || !trimmedDescription) {
      const msg = "造型名称和外观描述不能为空。";
      setActionError(msg);
      emitNotice(msg, true);
      return;
    }
    const body: EmbodimentOutfitUpdateInput = {
      name: trimmedName,
      description: trimmedDescription,
      visual_guidance: editDraft.visualGuidance.trim(),
    };
    if (!outfit.is_builtin) {
      body.form_variant = editDraft.formVariant;
    }
    const ok = await applyMutation(
      `edit-${outfit.outfit_id}`,
      () =>
        apiRequest<EmbodimentStateResponse, EmbodimentOutfitUpdateInput>(
          "/api/v1/persona/embodiment/{character_id}/outfits/{outfit_id}",
          {
            method: "PUT",
            pathParams: { character_id: characterId, outfit_id: outfit.outfit_id },
            body,
          }
        ),
      `已更新造型「${trimmedName}」。`
    );
    if (ok) {
      setEditingOutfitId(null);
    }
  }

  async function handleCreateSubmit(event: FormEvent) {
    event.preventDefault();
    if (!characterId) return;
    const trimmedName = newName.trim();
    const trimmedDescription = newDescription.trim();
    if (!trimmedName || !trimmedDescription) {
      const msg = "请填写造型名称和外观描述。";
      setActionError(msg);
      emitNotice(msg, true);
      return;
    }
    const body: EmbodimentOutfitCreateInput = {
      name: trimmedName,
      form_variant: newVariant,
      description: trimmedDescription,
      visual_guidance: newGuidance.trim(),
    };
    const ok = await applyMutation(
      "create-outfit",
      () =>
        apiRequest<EmbodimentStateResponse, EmbodimentOutfitCreateInput>(
          "/api/v1/persona/embodiment/{character_id}/outfits",
          {
            method: "POST",
            pathParams: { character_id: characterId },
            body,
          }
        ),
      `已添加造型「${trimmedName}」。`
    );
    if (ok) {
      setNewName("");
      setNewVariant("both");
      setNewDescription("");
      setNewGuidance("");
    }
  }

  async function handleUploadReference(outfit: EmbodimentOutfit, file: File) {
    if (!characterId) return;
    if (file.size === 0 || file.size > MAX_REFERENCE_BYTES || !ALLOWED_REFERENCE_TYPES.has(file.type)) {
      const msg = "请选择不超过 4 MiB 的 PNG 或 JPEG 图片。";
      setActionError(msg);
      setStatusMessage("");
      emitNotice(msg, true);
      return;
    }
    await applyMutation(
      `upload-${outfit.outfit_id}`,
      () =>
        apiRequest<EmbodimentStateResponse, File>(
          "/api/v1/persona/embodiment/{character_id}/outfits/{outfit_id}/reference",
          {
            method: "PUT",
            pathParams: { character_id: characterId, outfit_id: outfit.outfit_id },
            body: file,
            headers: { "Content-Type": file.type },
          }
        ),
      `已更新「${outfit.name}」参考图。`
    );
  }

  async function handleClearReference(outfit: EmbodimentOutfit) {
    if (!characterId) return;
    if (!window.confirm(`清除造型「${outfit.name}」的自定义参考图并恢复默认？`)) {
      return;
    }
    await applyMutation(
      `clear-ref-${outfit.outfit_id}`,
      () =>
        apiRequest<EmbodimentStateResponse>(
          "/api/v1/persona/embodiment/{character_id}/outfits/{outfit_id}/reference",
          {
            method: "DELETE",
            pathParams: { character_id: characterId, outfit_id: outfit.outfit_id },
          }
        ),
      `已恢复「${outfit.name}」默认参考图。`
    );
  }

  async function handleDeleteOutfit(outfit: EmbodimentOutfit) {
    if (!characterId || outfit.is_builtin) return;
    const isActive = state?.active_outfit_id === outfit.outfit_id;
    const suffix = isActive ? "当前正穿着此造型，删除后将自动切回默认造型。" : "";
    if (!window.confirm(`确定删除自定义造型「${outfit.name}」？${suffix}`)) {
      return;
    }
    const ok = await applyMutation(
      `delete-${outfit.outfit_id}`,
      () =>
        apiRequest<EmbodimentStateResponse>(
          "/api/v1/persona/embodiment/{character_id}/outfits/{outfit_id}",
          {
            method: "DELETE",
            pathParams: { character_id: characterId, outfit_id: outfit.outfit_id },
          }
        ),
      `已删除造型「${outfit.name}」。`
    );
    if (ok && editingOutfitId === outfit.outfit_id) {
      setEditingOutfitId(null);
    }
  }

  async function handleAnchorToggle(enabled: boolean) {
    if (busyRef.current || !characterId || !state) return;
    const targetId = characterId;
    busyRef.current = true;
    setBusyKey("anchor-toggle");
    setActionError("");
    setStatusMessage("");
    try {
      const res = await apiRequest<EmbodimentSettingsResponse, { enabled: boolean }>(
        "/api/v1/persona/embodiment/settings",
        {
          method: "PUT",
          body: { enabled },
        }
      );
      if (targetId !== characterIdRef.current) return;
      const resolvedEnabled = Boolean(res?.enabled);
      setState((prev) => (prev ? { ...prev, visual_self_anchor_enabled: resolvedEnabled } : prev));
      const msg = resolvedEnabled ? "已开启私聊常驻视觉锚定。" : "已关闭私聊常驻视觉锚定。";
      setStatusMessage(msg);
      emitNotice(msg);
    } catch (error) {
      if (targetId === characterIdRef.current) {
        const msg = errorMessage(error);
        setActionError(msg);
        emitNotice(msg, true);
      }
    } finally {
      busyRef.current = false;
      setBusyKey(null);
    }
  }

  if (!characterId) {
    return (
      <div className={styles.panel} data-testid="wardrobe-panel">
        <p className="hint">请先在左侧选择角色卡。</p>
      </div>
    );
  }

  if (loading && !state) {
    return (
      <div className={styles.panel} data-testid="wardrobe-panel">
        <p className="hint" role="status">
          正在读取形象与衣橱…
        </p>
      </div>
    );
  }

  if (loadError && !state) {
    return (
      <div className={styles.panel} data-testid="wardrobe-panel">
        <div className="win-subgroup-box">
          <p className="error-text" role="alert">
            读取形象与衣橱失败：{loadError}
          </p>
          <button
            type="button"
            className="win-btn"
            onClick={() => void loadState(characterId)}
          >
            重试
          </button>
        </div>
      </div>
    );
  }

  if (!state) {
    return null;
  }

  const busy = busyKey !== null;
  const activeOutfit =
    state.active_outfit || state.outfits.find((item) => item.outfit_id === state.active_outfit_id);
  const activePreviewRaw = activeOutfit?.preview_url || activeOutfit?.thumbnail_url || null;
  const activePreviewSrc =
    activePreviewRaw && !failedImages[`summary:${activePreviewRaw}`]
      ? studioPath(activePreviewRaw)
      : null;
  const traitEntries = Object.entries(state.physical_traits);

  return (
    <div className={styles.panel} data-testid="wardrobe-panel">
      {/* 1. Active Embodiment Summary */}
      <section className="win-subgroup-box" aria-labelledby="wardrobe-summary-title">
        <div className={styles.sectionHeader}>
          <div className="win-subgroup-title" id="wardrobe-summary-title">
            当前形象{characterName ? ` · ${characterName}` : ""}
          </div>
          <div className={styles.formToggleGroup} role="group" aria-label="切换形态">
            {FORM_OPTIONS.map((option) => {
              const selected = state.active_form === option.value;
              return (
                <button
                  key={option.value}
                  type="button"
                  data-embodiment-form={option.value}
                  aria-pressed={selected}
                  disabled={busy}
                  className={`win-btn ${styles.formToggleBtn} ${selected ? styles.formToggleBtnActive : ""}`}
                  onClick={() => void handleFormSwitch(option.value)}
                >
                  {option.label}
                </button>
              );
            })}
          </div>
        </div>

        <div className={styles.summaryBody}>
          <div className={styles.previewFrame}>
            {activePreviewSrc && activeOutfit ? (
              activeOutfit.preview_url ? (
                <a
                  href={studioPath(activeOutfit.preview_url)}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  <img
                    src={activePreviewSrc}
                    alt={`${activeOutfit.name} 预览图`}
                    onError={() =>
                      setFailedImages((prev) => ({
                        ...prev,
                        [`summary:${activePreviewRaw}`]: true,
                      }))
                    }
                  />
                </a>
              ) : (
                <img
                  src={activePreviewSrc}
                  alt={`${activeOutfit.name} 预览图`}
                  onError={() =>
                    setFailedImages((prev) => ({
                      ...prev,
                      [`summary:${activePreviewRaw}`]: true,
                    }))
                  }
                />
              )
            ) : (
              <span className="muted">暂无预览图</span>
            )}
          </div>

          <div className={styles.summaryMeta}>
            <div className={styles.summaryTitleRow}>
              <strong>{activeOutfit?.name || state.active_outfit_id || "默认形象"}</strong>
              {activeOutfit && (
                <span className="badge blue">{formLabel(activeOutfit.form_variant)}</span>
              )}
              {activeOutfit && (
                <span className="badge">{referenceSourceLabel(activeOutfit)}</span>
              )}
            </div>
            <p className={styles.summaryDescription}>
              {activeOutfit?.description || "暂无外观描述。"}
            </p>
            {activeOutfit?.visual_guidance && (
              <p className={styles.guidanceNote}>视觉引导：{activeOutfit.visual_guidance}</p>
            )}
            <p className="hint" style={{ margin: 0 }}>
              切换形态或穿搭仅更新当前外观与生图参考，不影响自主运营授权。
            </p>
          </div>
        </div>

        <div className={styles.traitsBox}>
          <h3 className={styles.traitsTitle}>固定外貌特征（来自 core.appearance，只读）</h3>
          {traitEntries.length === 0 ? (
            <p className="hint" style={{ margin: 0 }}>
              暂无固定外貌特征。
            </p>
          ) : (
            <dl className={styles.traitsList}>
              {traitEntries.map(([key, value]) => (
                <div key={key} className={styles.traitItem}>
                  <dt>{TRAIT_LABELS[key] || key}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
      </section>

      {/* 2. Wardrobe Grid */}
      <section className="win-subgroup-box" aria-labelledby="wardrobe-grid-title">
        <div className={styles.sectionHeader}>
          <div className="win-subgroup-title" id="wardrobe-grid-title">
            衣橱造型
          </div>
          <span className="badge">{state.outfits.length} 套</span>
        </div>

        {state.outfits.length === 0 ? (
          <p className="hint" style={{ margin: 0 }}>
            当前角色暂无造型记录。
          </p>
        ) : (
          <div className={styles.outfitGrid} id="wardrobe-outfit-grid">
            {state.outfits.map((outfit) => {
              const isActive = outfit.outfit_id === state.active_outfit_id;
              const isEditing = editingOutfitId === outfit.outfit_id;
              const rawThumb = outfit.thumbnail_url || outfit.preview_url || null;
              const thumbSrc =
                outfit.reference_available && rawThumb && !failedImages[`card:${outfit.outfit_id}:${rawThumb}`]
                  ? studioPath(rawThumb)
                  : null;
              const hasCustomRef = outfit.reference_source === "wardrobe";

              return (
                <article
                  key={outfit.outfit_id}
                  data-outfit-id={outfit.outfit_id}
                  className={`${styles.outfitCard} ${isActive ? styles.outfitCardActive : ""}`}
                >
                  <div className={styles.outfitThumb}>
                    {thumbSrc ? (
                      <img
                        src={thumbSrc}
                        alt={`${outfit.name} 参考图`}
                        loading="lazy"
                        onError={() =>
                          setFailedImages((prev) => ({
                            ...prev,
                            [`card:${outfit.outfit_id}:${rawThumb}`]: true,
                          }))
                        }
                      />
                    ) : (
                      <span className="muted">暂无参考图</span>
                    )}
                  </div>

                  {isEditing ? (
                    <form
                      className={styles.editForm}
                      onSubmit={(event) => void handleEditSubmit(event, outfit)}
                    >
                      <label>
                        造型名称
                        <input
                          maxLength={60}
                          required
                          disabled={busy}
                          value={editDraft.name}
                          onChange={(event) =>
                            setEditDraft((prev) => ({ ...prev, name: event.target.value }))
                          }
                        />
                      </label>
                      <label>
                        适用形态
                        <select
                          disabled={busy || outfit.is_builtin}
                          value={editDraft.formVariant}
                          onChange={(event) =>
                            setEditDraft((prev) => ({
                              ...prev,
                              formVariant: event.target.value as EmbodimentOutfitFormVariant,
                            }))
                          }
                        >
                          <option value="both">Q 版 / 成女</option>
                          <option value="q">仅 Q 版</option>
                          <option value="mature">仅成女</option>
                        </select>
                        {outfit.is_builtin && (
                          <small className="hint">内置造型的适用形态不可更改。</small>
                        )}
                      </label>
                      <label>
                        外观描述
                        <textarea
                          rows={3}
                          maxLength={400}
                          required
                          disabled={busy}
                          value={editDraft.description}
                          onChange={(event) =>
                            setEditDraft((prev) => ({ ...prev, description: event.target.value }))
                          }
                        />
                      </label>
                      <label>
                        视觉引导（可选）
                        <textarea
                          rows={2}
                          maxLength={1200}
                          disabled={busy}
                          value={editDraft.visualGuidance}
                          onChange={(event) =>
                            setEditDraft((prev) => ({ ...prev, visualGuidance: event.target.value }))
                          }
                        />
                      </label>
                      <div className={styles.cardActions}>
                        <button
                          type="submit"
                          className="primary win-btn"
                          disabled={busy}
                        >
                          保存造型
                        </button>
                        <button
                          type="button"
                          className="win-btn"
                          disabled={busy}
                          onClick={() => setEditingOutfitId(null)}
                        >
                          取消
                        </button>
                      </div>
                    </form>
                  ) : (
                    <>
                      <div className={styles.outfitHeader}>
                        <h3 className={styles.outfitName}>{outfit.name}</h3>
                        <div className={styles.badgeRow}>
                          {isActive && <span className="badge good">当前穿着</span>}
                          <span className="badge blue">{formLabel(outfit.form_variant)}</span>
                          <span className="badge">{outfit.is_builtin ? "内置" : "自定义"}</span>
                          <span className="badge">{referenceSourceLabel(outfit)}</span>
                        </div>
                      </div>
                      <p className={styles.outfitDesc}>{outfit.description}</p>
                      {outfit.visual_guidance && (
                        <p className={styles.outfitGuidance}>视觉引导：{outfit.visual_guidance}</p>
                      )}
                      <div className={styles.cardActions}>
                        {!isActive && (
                          <button
                            type="button"
                            className="primary win-btn"
                            disabled={busy}
                            onClick={() => void handleWearOutfit(outfit)}
                          >
                            穿这套
                          </button>
                        )}
                        <button
                          type="button"
                          className="win-btn"
                          disabled={busy}
                          onClick={() => startEditing(outfit)}
                        >
                          编辑
                        </button>
                        <label
                          className={`${styles.uploadLabel} ${busy ? styles.uploadLabelDisabled : ""}`}
                        >
                          上传参考图
                          <input
                            type="file"
                            accept="image/png,image/jpeg"
                            aria-label={`上传「${outfit.name}」参考图`}
                            className={styles.visuallyHiddenInput}
                            disabled={busy}
                            onChange={(event) => {
                              const file = event.target.files?.[0] || null;
                              event.target.value = "";
                              if (file) void handleUploadReference(outfit, file);
                            }}
                          />
                        </label>
                        <button
                          type="button"
                          className="win-btn"
                          disabled={busy || !hasCustomRef}
                          onClick={() => void handleClearReference(outfit)}
                        >
                          恢复默认图
                        </button>
                        {!outfit.is_builtin && (
                          <button
                            type="button"
                            className="win-btn danger"
                            disabled={busy}
                            onClick={() => void handleDeleteOutfit(outfit)}
                          >
                            删除
                          </button>
                        )}
                      </div>
                    </>
                  )}
                </article>
              );
            })}
          </div>
        )}
      </section>

      {/* 3. Add Outfit Form */}
      <section className="win-subgroup-box" aria-labelledby="wardrobe-add-title">
        <div className="win-subgroup-title" id="wardrobe-add-title">
          新增造型
        </div>
        <form
          id="wardrobe-add-outfit-form"
          className={styles.addForm}
          onSubmit={(event) => void handleCreateSubmit(event)}
        >
          <div className={styles.addFormGrid}>
            <label>
              造型名称
              <input
                id="wardrobe-new-name"
                maxLength={60}
                required
                placeholder="例如：浅灰连帽卫衣配牛仔短裤"
                disabled={busy}
                value={newName}
                onChange={(event) => setNewName(event.target.value)}
              />
            </label>
            <label>
              适用形态
              <select
                id="wardrobe-new-variant"
                disabled={busy}
                value={newVariant}
                onChange={(event) =>
                  setNewVariant(event.target.value as EmbodimentOutfitFormVariant)
                }
              >
                <option value="both">Q 版 / 成女通用</option>
                <option value="q">仅 Q 版</option>
                <option value="mature">仅成女</option>
              </select>
            </label>
          </div>
          <label>
            外观描述
            <textarea
              id="wardrobe-new-description"
              rows={2}
              maxLength={400}
              required
              placeholder="描述服装款式、配色与关键配饰（不超过 400 字）"
              disabled={busy}
              value={newDescription}
              onChange={(event) => setNewDescription(event.target.value)}
            />
          </label>
          <label>
            视觉引导（可选）
            <textarea
              id="wardrobe-new-guidance"
              rows={2}
              maxLength={1200}
              placeholder="可选：补充生图或细节一致性要求"
              disabled={busy}
              value={newGuidance}
              onChange={(event) => setNewGuidance(event.target.value)}
            />
          </label>
          <div className="actions">
            <button
              id="wardrobe-add-submit"
              type="submit"
              className="primary win-btn"
              disabled={busy}
              aria-busy={busyKey === "create-outfit" ? "true" : undefined}
            >
              添加造型
            </button>
          </div>
        </form>
      </section>

      {/* 4. Experimental A/B Slot */}
      <section className="win-subgroup-box" aria-labelledby="wardrobe-ab-title">
        <div className={styles.experimentHeader}>
          <div className="win-subgroup-title" id="wardrobe-ab-title" style={{ margin: 0 }}>
            实验性视觉锚定（A/B 对照）
          </div>
          <span className="badge amber">A/B 实验</span>
        </div>
        <label className={`check-field ${styles.experimentLabel}`}>
          <input
            id="wardrobe-visual-self-anchor"
            type="checkbox"
            disabled={busy}
            checked={state.visual_self_anchor_enabled}
            onChange={(event) => void handleAnchorToggle(event.target.checked)}
          />
          <span>私聊常驻视觉锚定（A/B 实验）</span>
        </label>
        <p className="hint" style={{ marginBottom: 0 }}>
          默认关闭。开启后会在私聊基础上下文中自动注入一张 224px 的当前形象缩略图作为常驻视觉锚点，用于对照实验（可能增加少许图像 Token 开销）。
        </p>
      </section>

      {actionError && (
        <p className={`error-text ${styles.statusBar}`} role="alert">
          {actionError}
        </p>
      )}
      {statusMessage && (
        <p className={`hint ${styles.statusBar}`} role="status">
          {statusMessage}
        </p>
      )}
    </div>
  );
}
