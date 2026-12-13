import { useEffect, useState, type FormEvent } from "react";
import { useUnsavedGuard } from "@/shared";
import { emitNotice, errorMessage, safeMessage } from "@/shared/lib/errors";
import {
  ACTIVITY_ROUTE_MODE_OPTIONS,
  ACTIVITY_ROUTING_KINDS,
  ACTIVITY_ROUTING_TIERS,
  DEFAULT_ACTIVITY_ROUTING,
  normalizeActivityRouting,
} from "./messagesCenterApi";
import styles from "./operations.module.css";
import type { ActivityRouteMode, AutomationStatus } from "./types";

const FEED_SWITCH_SPECS = [
  {
    key: "follow_draft_enabled",
    id: "m2-follow-draft-enabled",
    label: "允许生成关注草稿",
    hint: "仅生成待人工审批的关注草稿，需通过后才会关注",
    defaultValue: true,
  },
  {
    key: "like_feed_enabled",
    id: "m2-like-feed-enabled",
    label: "收到的赞通知",
    hint: "聚合点赞列表并按下方路由处理",
    defaultValue: true,
  },
  {
    key: "system_notice_enabled",
    id: "m2-system-notice-enabled",
    label: "系统通知采集",
    hint: "只读同步站内系统通知（不自动标已读）",
    defaultValue: true,
  },
  {
    key: "follower_feed_enabled",
    id: "m2-follower-feed-enabled",
    label: "新粉丝通知",
    hint: "检测新增关注者并识别熟人/亲友",
    defaultValue: true,
  },
  {
    key: "follow_feed_enabled",
    id: "m2-follow-feed-enabled",
    label: "关注动态采集",
    hint: "拉取已关注 UP 主投稿与动态更新",
    defaultValue: true,
  },
  {
    key: "work_milestone_enabled",
    id: "m2-work-milestone-enabled",
    label: "作品里程碑检测",
    hint: "记录自有投稿播放/点赞里程碑提醒",
    defaultValue: true,
  },
] as const;

type FeedSwitchKey = (typeof FEED_SWITCH_SPECS)[number]["key"];

function buildFeedSwitchesFromSettings(
  settings: AutomationStatus["settings"] | null | undefined
): Record<FeedSwitchKey, boolean> {
  const result = {} as Record<FeedSwitchKey, boolean>;
  for (const spec of FEED_SWITCH_SPECS) {
    const raw = settings?.[spec.key];
    result[spec.key] = typeof raw === "boolean" ? raw : spec.defaultValue;
  }
  return result;
}

export interface ActivityRoutingSettingsSectionProps {
  status: AutomationStatus | null;
  onSaveChange: (change: Record<string, unknown>) => Promise<unknown>;
}

export function ActivityRoutingSettingsSection({
  status,
  onSaveChange,
}: ActivityRoutingSettingsSectionProps) {
  const settings = status?.settings;
  const [switches, setSwitches] = useState<Record<FeedSwitchKey, boolean>>(() =>
    buildFeedSwitchesFromSettings(settings)
  );
  const [routing, setRouting] = useState<Record<string, Record<string, ActivityRouteMode>>>(() =>
    normalizeActivityRouting(settings?.activity_routing)
  );
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [saveError, setSaveError] = useState(false);

  useUnsavedGuard("activity-routing-settings", dirty);

  useEffect(() => {
    if (dirty || !settings) return;
    setSwitches(buildFeedSwitchesFromSettings(settings));
    setRouting(normalizeActivityRouting(settings.activity_routing));
  }, [settings, dirty]);

  function handleToggleSwitch(key: FeedSwitchKey, checked: boolean) {
    setSwitches((prev) => ({ ...prev, [key]: checked }));
    setDirty(true);
    setSaveError(false);
    setFeedback("有未保存的消息中心与路由修改。");
  }

  function handleChangeRouteCell(
    kindKey: string,
    tierKey: string,
    mode: ActivityRouteMode
  ) {
    setRouting((prev) => ({
      ...prev,
      [kindKey]: {
        ...(prev[kindKey] || {}),
        [tierKey]: mode,
      },
    }));
    setDirty(true);
    setSaveError(false);
    setFeedback("有未保存的消息中心与路由修改。");
  }

  function handleResetDefaults() {
    setRouting(normalizeActivityRouting(DEFAULT_ACTIVITY_ROUTING));
    setDirty(true);
    setSaveError(false);
    setFeedback("已重置为默认路由方案（尚未保存）。");
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!settings || saving) return;
    setSaving(true);
    setSaveError(false);
    setFeedback("正在保存消息中心与路由策略…");
    try {
      await onSaveChange({
        ...switches,
        activity_routing: routing,
      });
      setDirty(false);
      setFeedback("消息中心与事件路由设置已保存。");
      emitNotice("消息中心与事件路由设置已保存。");
    } catch (err) {
      setSaveError(true);
      setFeedback(`保存失败：${safeMessage(errorMessage(err))}`);
    } finally {
      setSaving(false);
    }
  }

  return (
    <section
      className="win-group-box"
      id="activity-routing-settings"
      data-workspace-anchor=""
      aria-label="消息中心采集与事件路由"
    >
      <div className="panel-heading">
        <div>
          <h2 className="win-group-title" style={{ marginBottom: 4 }}>
            消息中心采集与事件路由
          </h2>
          <p className="hint" style={{ margin: 0 }}>
            控制各类通知采集与「事件类型 × 社交身份」二维触发策略；普通点赞与路人新粉默认仅归档，不唤醒模型。
          </p>
        </div>
      </div>

      <form id="m2-activity-routing-form" onSubmit={handleSubmit}>
        <fieldset className={styles.settingsFormGroup} disabled={!settings || saving}>
          <legend>消息与社交延伸开关</legend>
          <div className={styles.feedSwitchesGrid}>
            {FEED_SWITCH_SPECS.map((spec) => (
              <label key={spec.key} className={styles.feedSwitchCard}>
                <span className={styles.feedSwitchTop}>
                  <input
                    id={spec.id}
                    type="checkbox"
                    checked={switches[spec.key]}
                    onChange={(e) => handleToggleSwitch(spec.key, e.target.checked)}
                  />
                  <strong>{spec.label}</strong>
                </span>
                <small className="hint">{spec.hint}</small>
              </label>
            ))}
          </div>
        </fieldset>

        <fieldset className={styles.settingsFormGroup} disabled={!settings || saving}>
          <legend>事件 × 身份二维路由矩阵（activity_routing）</legend>
          <div className="table-scroll">
            <table className={styles.routingMatrixTable} aria-label="事件与身份路由矩阵">
              <thead>
                <tr>
                  <th>事件类型</th>
                  {ACTIVITY_ROUTING_TIERS.map((tier) => (
                    <th key={tier.key}>{tier.label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {ACTIVITY_ROUTING_KINDS.map((kind) => (
                  <tr key={kind.key}>
                    <td>
                      <strong>{kind.label}</strong>
                      <small className={styles.cellSub}>{kind.hint}</small>
                    </td>
                    {ACTIVITY_ROUTING_TIERS.map((tier) => {
                      const cellValue =
                        routing[kind.key]?.[tier.key] || "archive_only";
                      return (
                        <td key={tier.key}>
                          <select
                            aria-label={`${kind.label} - ${tier.label}`}
                            data-routing-cell={`${kind.key}:${tier.key}`}
                            value={cellValue}
                            onChange={(e) =>
                              handleChangeRouteCell(
                                kind.key,
                                tier.key,
                                e.target.value as ActivityRouteMode
                              )
                            }
                          >
                            {ACTIVITY_ROUTE_MODE_OPTIONS.map((opt) => (
                              <option key={opt.value} value={opt.value}>
                                {opt.label}
                              </option>
                            ))}
                          </select>
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </fieldset>

        <div className="actions" style={{ marginTop: 12 }}>
          <button
            id="save-activity-routing-settings"
            type="submit"
            className="primary"
            disabled={!settings || saving || !dirty}
          >
            保存消息中心与路由设置
          </button>
          <button
            id="reset-activity-routing-defaults"
            type="button"
            className="win-btn"
            disabled={!settings || saving}
            onClick={handleResetDefaults}
          >
            恢复默认路由
          </button>
          <p
            id="activity-routing-note"
            className={saveError ? "error-text" : "hint"}
            role="status"
            style={{ margin: 0 }}
          >
            {feedback}
          </p>
        </div>
      </form>
    </section>
  );
}
