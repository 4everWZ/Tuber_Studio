import { useEffect, useState } from "react";
import styles from "./LiveRulesScene.module.css";
import type { GiftCatalogData, GiftEffectKind, GiftSemanticRule, LivePluginEntry } from "./types";

const EFFECT_KIND_LABELS: Record<string, string> = {
  sentiment: "情感/互动回应",
  overtime_extend: "直接延长加班时间",
  overtime_energy: "充能加班能量条",
  plugin_action: "触发插件动作",
  custom: "自定义语义",
};

function GiftNamesInput({
  ruleId,
  names,
  disabled,
  onChange,
}: {
  ruleId: string;
  names: string[];
  disabled: boolean;
  onChange: (nextNames: string[]) => void;
}) {
  const joined = names.join(", ");
  const [text, setText] = useState(joined);

  useEffect(() => {
    const parsedLocal = text
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (parsedLocal.join("|") !== names.join("|")) {
      setText(joined);
    }
    // Only resync from upstream when rule list resets or changes externally
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [joined]);

  return (
    <input
      type="text"
      data-gift-rule-names={ruleId}
      placeholder="例如：小心心, 花束"
      value={text}
      disabled={disabled}
      onChange={(e) => {
        const nextText = e.target.value;
        setText(nextText);
        onChange(
          nextText
            .split(/[,，]/)
            .map((s) => s.trim())
            .filter(Boolean)
        );
      }}
    />
  );
}

export interface GiftCatalogEditorProps {
  catalog: GiftCatalogData;
  plugins: LivePluginEntry[];
  loaded: boolean;
  loadError: string;
  dirty: boolean;
  saving: boolean;
  statusText: string;
  statusError: boolean;
  onChangeCatalog: (next: GiftCatalogData) => void;
  onSave: () => void;
}

export function GiftCatalogEditor({
  catalog,
  plugins,
  loaded,
  loadError,
  dirty,
  saving,
  statusText,
  statusError,
  onChangeCatalog,
  onSave,
}: GiftCatalogEditorProps) {
  const addRule = () => {
    const id =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? `rule_${crypto.randomUUID().slice(0, 8)}`
        : `rule_${Date.now()}`;
    const newRule: GiftSemanticRule = {
      id,
      gift_names: [],
      min_coin: 0,
      max_coin: null,
      meaning: "感谢观众礼物支持",
      effect_kind: "sentiment",
      target_plugin_id: null,
      action: null,
      action_params: {},
      energy_bonus: 0,
      extend_minutes: 0,
      require_plugin_enabled: true,
      enabled: true,
      priority: (catalog.rules.length + 1) * 10,
    };
    onChangeCatalog({
      ...catalog,
      rules: [...catalog.rules, newRule],
    });
  };

  const updateRule = (index: number, patch: Partial<GiftSemanticRule>) => {
    const nextRules = catalog.rules.map((r, idx) => (idx === index ? { ...r, ...patch } : r));
    onChangeCatalog({ ...catalog, rules: nextRules });
  };

  const deleteRule = (index: number) => {
    onChangeCatalog({
      ...catalog,
      rules: catalog.rules.filter((_, idx) => idx !== index),
    });
  };

  return (
    <article
      className="win-group-box"
      id="gift-catalog-card"
      data-gift-catalog-editor
      style={{ marginTop: 16 }}
    >
      <div className="panel-heading">
        <div>
          <div className="win-group-title" style={{ margin: 0 }}>
            💎 礼物与语义规则目录
          </div>
          <p className="hint" style={{ margin: "4px 0 0" }}>
            定义不同礼物名称与最低电池门槛对应的语义解释及确定性触发效果（如充能加班、延长时间或触发插件动作）
          </p>
        </div>
        <div className="actions">
          <span className={dirty ? styles.dirtyPill : styles.cleanPill}>
            {dirty ? "礼物目录未保存" : "已同步"}
          </span>
          <button
            type="button"
            id="gift-rule-add-btn"
            className="win-btn"
            disabled={saving}
            onClick={addRule}
          >
            ＋ 新增礼物规则
          </button>
        </div>
      </div>

      {loadError && (
        <p className="hint error-text" role="alert" style={{ marginTop: 8 }}>
          {loadError}
        </p>
      )}

      <div className={styles.compactFormGrid} style={{ marginTop: 10 }}>
        <label style={{ gridColumn: "1 / -1" }}>
          未匹配礼物默认语义（当礼物不命中以下任何规则时传给模型）
          <input
            id="gift-unmatched-meaning"
            type="text"
            placeholder="例如：普通支持与鼓励心意"
            value={catalog.unmatched_default_meaning}
            disabled={saving}
            onChange={(e) =>
              onChangeCatalog({
                ...catalog,
                unmatched_default_meaning: e.target.value,
              })
            }
          />
        </label>
      </div>

      {!loaded && !loadError ? (
        <p className="hint" style={{ marginTop: 10 }}>
          正在读取礼物语义目录…
        </p>
      ) : catalog.rules.length === 0 ? (
        <p className="hint" style={{ marginTop: 10 }}>
          暂未配置自定义礼物规则，点击右上角「＋ 新增礼物规则」添加。
        </p>
      ) : (
        <div className={styles.segmentList} data-gift-rules-list>
          {catalog.rules.map((rule, idx) => {
            const targetPluginId = rule.target_plugin_id ?? rule.target_plugin ?? "";
            const effectAction = rule.action ?? rule.effect_action ?? "";
            const targetPluginEntry = plugins.find(
              (p) => p.manifest.id === targetPluginId
            );
            const giftActions = (targetPluginEntry?.manifest.actions || []).filter(
              (a) => a.supports_live !== false && a.allowed_in_gift !== false
            );

            return (
              <div key={idx} className={styles.segmentCard} data-gift-rule={rule.id}>
                <div className={styles.segmentHeader}>
                  <div className={styles.segmentTitleBadge}>
                    <span className={styles.segmentIndex}>{idx + 1}</span>
                    <span>{rule.label || rule.meaning || rule.id}</span>
                    <span className="badge">
                      {EFFECT_KIND_LABELS[rule.effect_kind] || rule.effect_kind}
                    </span>
                  </div>
                  <div className={styles.rowActions}>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: 4, marginTop: 0 }}>
                      <input
                        type="checkbox"
                        data-gift-rule-enabled={rule.id}
                        checked={rule.enabled}
                        disabled={saving}
                        onChange={(e) => updateRule(idx, { enabled: e.target.checked })}
                      />
                      启用
                    </label>
                    <button
                      type="button"
                      className="danger"
                      data-gift-rule-delete={rule.id}
                      disabled={saving}
                      onClick={() => deleteRule(idx)}
                    >
                      删除
                    </button>
                  </div>
                </div>

                <div className={styles.compactFormGrid}>
                  <label>
                    规则 ID
                    <input
                      type="text"
                      data-gift-rule-label={rule.id}
                      value={rule.id}
                      disabled={saving}
                      onChange={(e) => updateRule(idx, { id: e.target.value })}
                    />
                  </label>
                  <label>
                    礼物名称（逗号分隔，留空按电池门槛匹配）
                    <GiftNamesInput
                      ruleId={rule.id}
                      names={rule.gift_names}
                      disabled={saving}
                      onChange={(gift_names) => updateRule(idx, { gift_names })}
                    />
                  </label>
                  <label>
                    最低电池
                    <input
                      type="number"
                      min={0}
                      data-gift-rule-coin={rule.id}
                      value={rule.min_coin}
                      disabled={saving}
                      onChange={(e) => {
                        const n = Number.parseInt(e.target.value, 10);
                        updateRule(idx, { min_coin: Number.isNaN(n) ? 0 : Math.max(0, n) });
                      }}
                    />
                  </label>
                  <label>
                    优先级（越大越先匹配）
                    <input
                      type="number"
                      min={0}
                      data-gift-rule-priority={rule.id}
                      value={rule.priority}
                      disabled={saving}
                      onChange={(e) => {
                        const n = Number.parseInt(e.target.value, 10);
                        updateRule(idx, { priority: Number.isNaN(n) ? 0 : Math.max(0, n) });
                      }}
                    />
                  </label>
                  <label>
                    效果类型
                    <select
                      data-gift-rule-effect={rule.id}
                      value={rule.effect_kind}
                      disabled={saving}
                      onChange={(e) =>
                        updateRule(idx, { effect_kind: e.target.value as GiftEffectKind })
                      }
                    >
                      <option value="sentiment">情感/互动回应 (sentiment)</option>
                      <option value="overtime_energy">充能加班条 (overtime_energy)</option>
                      <option value="overtime_extend">直接延长时间 (overtime_extend)</option>
                      <option value="plugin_action">触发插件动作 (plugin_action)</option>
                      <option value="custom">自定义语义 (custom)</option>
                    </select>
                  </label>
                  <label>
                    礼物语义说明（给主播理解的含义）
                    <input
                      type="text"
                      data-gift-rule-meaning={rule.id}
                      placeholder="例如：支持主播继续当前挑战"
                      value={rule.meaning}
                      disabled={saving}
                      onChange={(e) => updateRule(idx, { meaning: e.target.value })}
                    />
                  </label>

                  {rule.effect_kind === "overtime_energy" && (
                    <label>
                      额外能量值（可选）
                      <input
                        type="number"
                        min={0}
                        step="0.5"
                        data-gift-rule-energy={rule.id}
                        value={rule.energy_bonus ?? 0}
                        disabled={saving}
                        onChange={(e) => {
                          const n = Number(e.target.value);
                          updateRule(idx, { energy_bonus: Number.isFinite(n) ? Math.max(0, n) : 0 });
                        }}
                      />
                    </label>
                  )}

                  {rule.effect_kind === "overtime_extend" && (
                    <label>
                      延长分钟数
                      <input
                        type="number"
                        min={0}
                        max={240}
                        data-gift-rule-extend={rule.id}
                        value={rule.extend_minutes ?? 0}
                        disabled={saving}
                        onChange={(e) => {
                          const n = Number.parseInt(e.target.value, 10);
                          updateRule(idx, {
                            extend_minutes: Number.isNaN(n) ? 0 : Math.max(0, Math.min(240, n)),
                          });
                        }}
                      />
                    </label>
                  )}

                  {rule.effect_kind === "plugin_action" && (
                    <>
                      <label>
                        目标插件
                        {plugins.length > 0 ? (
                          <select
                            data-gift-rule-plugin={rule.id}
                            value={targetPluginId}
                            disabled={saving}
                            onChange={(e) =>
                              updateRule(idx, {
                                target_plugin_id: e.target.value || null,
                                target_plugin: e.target.value || null,
                                action: null,
                                effect_action: null,
                              })
                            }
                          >
                            <option value="">请选择插件…</option>
                            {plugins.map((p) => (
                              <option key={p.manifest.id} value={p.manifest.id}>
                                {p.manifest.name} ({p.manifest.id})
                              </option>
                            ))}
                          </select>
                        ) : (
                          <input
                            type="text"
                            data-gift-rule-plugin={rule.id}
                            placeholder="插件 ID"
                            value={targetPluginId}
                            disabled={saving}
                            onChange={(e) =>
                              updateRule(idx, {
                                target_plugin_id: e.target.value || null,
                                target_plugin: e.target.value || null,
                              })
                            }
                          />
                        )}
                      </label>
                      <label>
                        触发动作
                        {giftActions.length > 0 ? (
                          <select
                            data-gift-rule-action={rule.id}
                            value={effectAction}
                            disabled={saving}
                            onChange={(e) =>
                              updateRule(idx, {
                                action: e.target.value || null,
                                effect_action: e.target.value || null,
                              })
                            }
                          >
                            <option value="">请选择动作…</option>
                            {giftActions.map((act) => {
                              const actName = act.action || act.name || "";
                              return (
                                <option key={actName} value={actName}>
                                  {act.label} ({actName})
                                </option>
                              );
                            })}
                          </select>
                        ) : (
                          <input
                            type="text"
                            data-gift-rule-action={rule.id}
                            placeholder="动作名，如 start / hint"
                            value={effectAction}
                            disabled={saving}
                            onChange={(e) =>
                              updateRule(idx, {
                                action: e.target.value || null,
                                effect_action: e.target.value || null,
                              })
                            }
                          />
                        )}
                      </label>
                    </>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {(catalog.plugin_defaults?.length ?? 0) > 0 && (
        <details style={{ marginTop: 12 }}>
          <summary className="hint" style={{ cursor: "pointer" }}>
            查看插件内置默认礼物映射（{catalog.plugin_defaults!.length} 条）
          </summary>
          <ul className="hint" style={{ marginTop: 6, paddingLeft: 18 }}>
            {catalog.plugin_defaults!.map((d) => {
              const pluginId = d.target_plugin_id ?? d.target_plugin;
              const actName = d.action ?? d.effect_action ?? "";
              return (
                <li key={d.id}>
                  <strong>{d.label || d.id}</strong> (
                  {d.gift_names.join(" / ") || `>=${d.min_coin}币`}) → {d.meaning} [{d.effect_kind}
                  {pluginId ? ` · ${pluginId}:${actName}` : ""}]
                </li>
              );
            })}
          </ul>
        </details>
      )}

      <div className={styles.saveBar} style={{ marginTop: 14 }}>
        <p
          id="gift-catalog-state"
          className={statusError ? "hint error-text" : "hint"}
          role="status"
          style={{ margin: 0 }}
        >
          {statusText}
        </p>
        <div className="actions">
          <button
            type="button"
            id="gift-catalog-save-btn"
            className="primary win-btn"
            disabled={saving}
            onClick={onSave}
          >
            {saving ? "保存中…" : "保存礼物语义目录"}
          </button>
        </div>
      </div>
    </article>
  );
}
