import type {
  LivePluginEntry,
  LivePluginSessionConfig,
  MutexValidationResult,
  RotationTrigger,
} from "./types";
import styles from "./LiveRulesScene.module.css";

const CATEGORY_LABELS: Record<string, string> = {
  game: "实机/桌面游戏",
  show: "舞台互动节目",
  music: "音乐/歌回",
  capability: "房间能力",
};

const BOUNDARY_LABELS: Record<string, string> = {
  immediate: "可立即结束",
  round_end: "等本轮结束",
  song_end: "等本首歌播完",
  step_end: "等当前步骤结束",
};

export interface LivePluginsPanelProps {
  plugins: LivePluginEntry[];
  config: LivePluginSessionConfig;
  validation: MutexValidationResult | null;
  loaded: boolean;
  loadError: string;
  dirty: boolean;
  saving: boolean;
  activatingId: string | null;
  statusText: string;
  statusError: boolean;
  onChangeConfig: (next: LivePluginSessionConfig) => void;
  onSave: (scope?: "session" | "persistent") => void;
  onReset: () => void;
  onActivatePlugin: (pluginId: string, force?: boolean) => void;
}

export function LivePluginsPanel({
  plugins,
  config,
  validation,
  loaded,
  loadError,
  dirty,
  saving,
  activatingId,
  statusText,
  statusError,
  onChangeConfig,
  onSave,
  onReset,
  onActivatePlugin,
}: LivePluginsPanelProps) {
  const togglePluginEnabled = (pluginId: string) => {
    const exists = config.enabled_plugins.includes(pluginId);
    const nextEnabled = exists
      ? config.enabled_plugins.filter((id) => id !== pluginId)
      : [...config.enabled_plugins, pluginId];
    const nextPool = exists
      ? config.rotation_pool.filter((id) => id !== pluginId)
      : config.rotation_pool;
    const nextSlots = { ...config.active_slot_plugins };
    if (exists) {
      for (const [slot, activeId] of Object.entries(nextSlots)) {
        if (activeId === pluginId) delete nextSlots[slot];
      }
    }
    onChangeConfig({
      ...config,
      enabled_plugins: nextEnabled,
      rotation_pool: nextPool,
      active_slot_plugins: nextSlots,
    });
  };

  const toggleRotationPool = (pluginId: string) => {
    const exists = config.rotation_pool.includes(pluginId);
    const nextPool = exists
      ? config.rotation_pool.filter((id) => id !== pluginId)
      : [...config.rotation_pool, pluginId];
    const nextEnabled =
      !exists && !config.enabled_plugins.includes(pluginId)
        ? [...config.enabled_plugins, pluginId]
        : config.enabled_plugins;
    onChangeConfig({
      ...config,
      enabled_plugins: nextEnabled,
      rotation_pool: nextPool,
    });
  };

  const applyPureChatPreset = () => {
    const keepIds = plugins
      .filter((p) => p.manifest.category !== "game" && p.manifest.category !== "show")
      .filter((p) => !(p.manifest.exclusive_slots || []).includes("stage_activity"))
      .map((p) => p.manifest.id);
    const nextSlots = { ...config.active_slot_plugins };
    delete nextSlots.stage_activity;
    onChangeConfig({
      ...config,
      enabled_plugins: keepIds,
      rotation_enabled: false,
      rotation_pool: [],
      active_slot_plugins: nextSlots,
    });
  };

  const applyMultiRotationPreset = () => {
    const rotatable = plugins.filter(
      (p) =>
        p.manifest.can_rotate !== false &&
        (p.manifest.category === "game" || p.manifest.category === "show")
    );
    const rotatableIds = rotatable.map((p) => p.manifest.id);
    const baseEnabled = config.enabled_plugins.filter((id) => {
      const entry = plugins.find((p) => p.manifest.id === id);
      return entry && entry.manifest.category !== "game" && entry.manifest.category !== "show";
    });
    const nextEnabled = [...new Set([...baseEnabled, ...rotatableIds])];
    onChangeConfig({
      ...config,
      enabled_plugins: nextEnabled,
      rotation_enabled: true,
      rotation_pool: rotatableIds,
    });
  };

  const rotatablePlugins = plugins.filter((p) => p.manifest.can_rotate !== false);
  const conflicts = validation?.conflicts ?? [];
  const warnings = validation?.warnings ?? [];
  const validationOk = (validation?.valid ?? validation?.ok ?? true) && conflicts.length === 0;

  return (
    <div id="live-plugins-panel" data-live-plugins-panel className={styles.tabPanel}>
      <article className="win-group-box" id="live-plugins-card">
        <div className="panel-heading">
          <div>
            <div className="win-group-title" style={{ margin: 0 }}>
              🧩 插件组合与互斥
            </div>
            <p className="hint" style={{ margin: "4px 0 0" }}>
              自由组合纯聊天、单游戏或可轮换多插件，修改时自动校验槽位共享与互斥冲突
            </p>
          </div>
          <div className="actions">
            <span className={dirty ? styles.dirtyPill : styles.cleanPill}>
              {dirty ? "插件配置未保存" : "已同步"}
            </span>
          </div>
        </div>

        <div className="actions" style={{ marginTop: 10 }}>
          <button
            type="button"
            className="win-btn"
            data-plugin-preset="pure_chat"
            disabled={saving || plugins.length === 0}
            onClick={applyPureChatPreset}
          >
            💬 设为纯聊天模式
          </button>
          <button
            type="button"
            className="win-btn"
            data-plugin-preset="multi_rotation"
            disabled={saving || rotatablePlugins.length === 0}
            onClick={applyMultiRotationPreset}
          >
            🔄 设为多游戏/节目轮播
          </button>
        </div>

        {loadError && (
          <p className="hint error-text" role="alert" style={{ marginTop: 8 }}>
            {loadError}
          </p>
        )}

        {validation && (
          <div id="live-plugins-validation" style={{ marginTop: 10 }}>
            {conflicts.length > 0 && (
              <div
                data-plugin-conflicts
                role="alert"
                style={{
                  padding: "10px 12px",
                  borderRadius: 8,
                  border: "1px solid #f59e0b",
                  background: "#fef3c7",
                  color: "#92400e",
                  marginBottom: 8,
                }}
              >
                <strong>⚠️ 检测到 {conflicts.length} 项配置冲突 / 互斥问题：</strong>
                <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
                  {conflicts.map((item, idx) => {
                    const slotOrGroup = item.slot || item.mutex_group || item.slot_or_group;
                    const msg = item.reason || item.message || "存在配置冲突";
                    const involved = item.plugins?.length
                      ? item.plugins
                      : [item.plugin_id, item.other_plugin_id].filter((v): v is string => Boolean(v));
                    return (
                      <li key={`${item.kind}-${idx}`}>
                        [{item.kind}
                        {slotOrGroup ? ` · ${slotOrGroup}` : ""}] {msg}
                        {involved.length ? `（涉及：${involved.join("、")}）` : ""}
                      </li>
                    );
                  })}
                </ul>
              </div>
            )}
            {warnings.length > 0 && (
              <div
                data-plugin-warnings
                style={{
                  padding: "8px 12px",
                  borderRadius: 8,
                  border: "1px solid #cbd5e1",
                  background: "#f8fafc",
                  color: "#475569",
                  marginBottom: 8,
                }}
              >
                <strong>提示：</strong>
                <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                  {warnings.map((w, idx) => (
                    <li key={idx}>{w}</li>
                  ))}
                </ul>
              </div>
            )}
            {validationOk && warnings.length === 0 && loaded && (
              <p className="hint" data-plugin-validation-ok style={{ margin: "4px 0" }}>
                ✓ 当前插件组合校验通过，无槽位冲突或互斥问题。
              </p>
            )}
          </div>
        )}

        {!loaded && !loadError ? (
          <p className="hint" style={{ marginTop: 10 }}>
            正在读取已注册直播插件…
          </p>
        ) : plugins.length === 0 ? (
          <p className="hint" style={{ marginTop: 10 }}>
            暂无已注册插件。
          </p>
        ) : (
          <div className={styles.gamePoolGrid} data-plugin-list style={{ marginTop: 12 }}>
            {plugins.map((entry) => {
              const { manifest } = entry;
              const isChecked = config.enabled_plugins.includes(manifest.id);
              const slots = manifest.exclusive_slots || [];
              const hasSlot = slots.some((s) => s !== "none");
              const isBusy = saving || activatingId === manifest.id;

              return (
                <div
                  key={manifest.id}
                  data-plugin-card={manifest.id}
                  className={`${styles.presetCard} ${isChecked ? styles.presetCardActive : ""}`}
                >
                  <div>
                    <div className={styles.presetHeader}>
                      <label
                        style={{
                          display: "inline-flex",
                          alignItems: "center",
                          gap: 8,
                          marginTop: 0,
                          cursor: "pointer",
                        }}
                      >
                        <input
                          type="checkbox"
                          data-plugin-toggle={manifest.id}
                          checked={isChecked}
                          disabled={saving}
                          onChange={() => togglePluginEnabled(manifest.id)}
                        />
                        <strong>{manifest.name}</strong>
                      </label>
                      <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                        <span className="badge">
                          {CATEGORY_LABELS[manifest.category] || manifest.category}
                        </span>
                        {entry.active && (
                          <span className={styles.cleanPill} data-plugin-active-badge={manifest.id}>
                            运行中
                          </span>
                        )}
                      </div>
                    </div>

                    {manifest.description && (
                      <p className="hint" style={{ margin: "6px 0 4px" }}>
                        {manifest.description}
                      </p>
                    )}

                    <div className="hint" style={{ fontSize: 12, display: "grid", gap: 2 }}>
                      <span>
                        ID: <code>{manifest.id}</code>
                        {manifest.graceful_boundary &&
                          ` · 收尾：${BOUNDARY_LABELS[manifest.graceful_boundary] || manifest.graceful_boundary}`}
                      </span>
                      {hasSlot && <span>独占槽位：{slots.join(", ")}</span>}
                      {(manifest.conflicts_with?.length ?? 0) > 0 && (
                        <span>互斥插件：{manifest.conflicts_with!.join(", ")}</span>
                      )}
                      {(manifest.config_mutex_groups?.length ?? 0) > 0 && (
                        <span>互斥组：{manifest.config_mutex_groups!.join(", ")}</span>
                      )}
                      {(manifest.requires?.length ?? 0) > 0 && (
                        <span>前置依赖：{manifest.requires!.join(", ")}</span>
                      )}
                      {(entry.has_active_task || entry.blocking) && (
                        <span style={{ color: "#b45309" }}>
                          进行中任务：
                          {entry.active_task_summary ||
                            (typeof entry.status?.summary === "string"
                              ? entry.status.summary
                              : "") ||
                            "正在执行"}
                        </span>
                      )}
                    </div>
                  </div>

                  {hasSlot && (
                    <div className="actions" style={{ marginTop: 8 }}>
                      <button
                        type="button"
                        className="win-btn"
                        data-plugin-activate={manifest.id}
                        disabled={isBusy || !isChecked || entry.active}
                        onClick={() => onActivatePlugin(manifest.id, false)}
                      >
                        {entry.active ? "已激活" : "激活到槽位"}
                      </button>
                      {!entry.active && isChecked && (
                        <button
                          type="button"
                          className="win-btn"
                          data-plugin-force-activate={manifest.id}
                          disabled={isBusy}
                          onClick={() => onActivatePlugin(manifest.id, true)}
                        >
                          强制切换
                        </button>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        <fieldset className={styles.matrixGroup} id="live-plugins-rotation" style={{ marginTop: 14 }}>
          <legend>轮换与多游戏池配置</legend>
          <div className={styles.compactFormGrid}>
            <label className="check-field" style={{ alignSelf: "center" }}>
              <input
                id="plugin-rotation-enabled"
                type="checkbox"
                checked={config.rotation_enabled}
                disabled={saving}
                onChange={(e) =>
                  onChangeConfig({
                    ...config,
                    rotation_enabled: e.target.checked,
                  })
                }
              />
              启用多插件轮换
            </label>
            <label>
              轮换触发方式
              <select
                id="plugin-rotation-trigger"
                value={config.rotation_trigger}
                disabled={saving}
                onChange={(e) =>
                  onChangeConfig({
                    ...config,
                    rotation_trigger: e.target.value as RotationTrigger,
                  })
                }
              >
                <option value="manual">手动触发 (manual)</option>
                <option value="round_end">每轮结束后轮换 (round_end)</option>
                <option value="duration">按固定时长轮换 (duration)</option>
                <option value="vote">弹幕投票轮换 (vote)</option>
              </select>
            </label>
            <label>
              轮换间隔（分钟）
              <input
                id="plugin-rotation-interval"
                type="number"
                min={1}
                max={240}
                value={config.rotation_interval_minutes}
                disabled={saving}
                onChange={(e) => {
                  const n = Number.parseInt(e.target.value, 10);
                  onChangeConfig({
                    ...config,
                    rotation_interval_minutes: Number.isNaN(n) ? 15 : Math.max(1, Math.min(240, n)),
                  });
                }}
              />
            </label>
          </div>

          {rotatablePlugins.length > 0 && (
            <div className={styles.quickActions} style={{ marginTop: 10 }}>
              <span className="hint" style={{ alignSelf: "center" }}>
                轮换池成员：
              </span>
              {rotatablePlugins.map((entry) => {
                const inPool = config.rotation_pool.includes(entry.manifest.id);
                return (
                  <label
                    key={entry.manifest.id}
                    style={{ display: "inline-flex", alignItems: "center", gap: 4, marginTop: 0 }}
                  >
                    <input
                      type="checkbox"
                      data-plugin-rotation-toggle={entry.manifest.id}
                      checked={inPool}
                      disabled={saving}
                      onChange={() => toggleRotationPool(entry.manifest.id)}
                    />
                    {entry.manifest.name}
                  </label>
                );
              })}
            </div>
          )}
        </fieldset>

        <div className={styles.saveBar} style={{ marginTop: 14 }}>
          <p
            id="plugins-save-state"
            className={statusError ? "hint error-text" : "hint"}
            role="status"
            style={{ margin: 0 }}
          >
            {statusText}
          </p>
          <div className="actions">
            <button
              type="button"
              id="plugins-reset-btn"
              className="win-btn"
              disabled={!dirty || saving}
              onClick={onReset}
            >
              撤销修改
            </button>
            <button
              type="button"
              id="plugins-save-session-btn"
              className="win-btn"
              disabled={saving}
              onClick={() => onSave("session")}
            >
              仅本场生效
            </button>
            <button
              type="button"
              id="plugins-save-btn"
              className="primary win-btn"
              disabled={saving}
              onClick={() => onSave("persistent")}
            >
              {saving ? "保存中…" : "保存插件组合"}
            </button>
          </div>
        </div>
      </article>
    </div>
  );
}
