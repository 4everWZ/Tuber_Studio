import { useEffect, useState, type FormEvent } from "react";
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "@/shared/api/client";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { SocialApprovalPanel } from "./SocialApprovalPanel";
import { accountLabel, capabilityLabel, accessFor, socialTime, type SocialAccess, type SocialAccount, type SocialMutation, type SocialOverview } from "./socialModel";
import styles from "./SocialPage.module.css";

export function SocialAccountSettings({ account, overview, busy, mutate }: {
  account: SocialAccount;
  overview: SocialOverview;
  busy: boolean;
  mutate: SocialMutation;
}) {
  const id = account.profile.id;
  const pathParams = { channel: id };
  const [fields, setFields] = useState<Record<string, string>>({});
  const [localAccess, setLocalAccess] = useState<SocialAccess | null>(null);
  const [localPreferred, setLocalPreferred] = useState<string | null>(null);
  const [localStudioCalls, setLocalStudioCalls] = useState<boolean | null>(null);
  const [revision, setRevision] = useState(overview.revision);
  const [overrideDuration, setOverrideDuration] = useState("60");
  const [overrideField, setOverrideField] = useState("approval_confirmations");
  const [overrideValue, setOverrideValue] = useState("true");
  const [overrideReason, setOverrideReason] = useState("");
  const saved = accessFor(overview, id);
  const access = localAccess || saved;
  const savedPreferred = overview.policy.preferred_contact_channel || "";
  const savedStudioCalls = Boolean(overview.policy.studio_incoming_calls);
  const preferredChannel = localPreferred ?? savedPreferred;
  const studioIncomingCalls = localStudioCalls ?? savedStudioCalls;
  const isDirty = (
    JSON.stringify(access) !== JSON.stringify(saved)
    || preferredChannel !== savedPreferred
    || studioIncomingCalls !== savedStudioCalls
  );
  const available = account.capabilities;
  const declared = Array.from(new Set([...(account.profile.capabilities || []), ...available, ...access.capabilities]));
  const connected = account.state === "connected";
  const pending = account.state === "pending";
  const hasDirect = access.capabilities.includes("direct");
  const hasDirectMedia = ["image_direct", "gif_direct", "voice_direct"].some((cap) => access.capabilities.includes(cap));
  const preferredOptions = (overview.channels || []).filter((item) => {
    const itemAccess = item.profile.id === id ? access : accessFor(overview, item.profile.id);
    return item.state === "connected" && item.enabled && Boolean(item.owner_uid) && itemAccess.capabilities.includes("direct");
  });
  const activeOverrides = overview.overrides || [];
  useUnsavedGuard(`social-policy-${id}`, isDirty || Object.values(fields).some(Boolean));

  function setAccess(next: SocialAccess) {
    if (!isDirty) setRevision(overview.revision);
    setLocalAccess(next);
  }

  function setPreferred(next: string) {
    if (!isDirty) setRevision(overview.revision);
    setLocalPreferred(next);
  }

  function setStudioCalls(next: boolean) {
    if (!isDirty) setRevision(overview.revision);
    setLocalStudioCalls(next);
  }

  useEffect(() => {
    if (connected) setFields({});
  }, [connected]);

  async function login(event: FormEvent) {
    event.preventDefault();
    const data = Object.fromEntries(Object.entries(fields).filter(([, value]) => value.length > 0));
    const ok = await mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/login", {
      pathParams, body: { fields: data },
    }), "已更新连接状态");
    if (ok) setFields({});
  }

  async function saveAccess(event: FormEvent) {
    event.preventDefault();
    const policy = {
      ...overview.policy,
      preferred_contact_channel: preferredChannel,
      studio_incoming_calls: studioIncomingCalls,
      channels: { ...overview.policy.channels, [id]: access },
    };
    if (await mutate(() => apiPut("/api/v1/operations/social/policy", { body: { revision, policy } }), "权限已保存")) {
      setLocalAccess(null);
      setLocalPreferred(null);
      setLocalStudioCalls(null);
    }
  }

  async function addTemporaryOverride(event: FormEvent) {
    event.preventDefault();
    const minutes = Math.max(1, Math.min(1440, Number.parseInt(overrideDuration, 10) || 60));
    const isGlobal = overrideField === "studio_incoming_calls";
    const patch = overrideField === "mode"
      ? { mode: (overrideValue === "draft" ? "draft" : "manual") as "manual" | "draft" }
      : { [overrideField]: overrideValue === "true" };
    const ok = await mutate(() => apiPost("/api/v1/operations/social/overrides", {
      body: {
        channel: isGlobal ? "" : id,
        overrides: patch,
        duration_minutes: minutes,
        reason: overrideReason.trim(),
      },
    }), "临时授权覆盖已生效");
    if (ok) setOverrideReason("");
  }

  return (
    <div className={styles.settings}>
      <section className={styles.card} aria-label="渠道连接">
        <div className={styles.summary}>
          <h2>{account.profile.name}</h2>
          <span className={styles.badge} data-state={account.enabled ? account.state : undefined}>{account.enabled ? accountLabel(account.state) : "插件停用"}</span>
        </div>
        <p className={styles.minor}>{account.profile.description}</p>
        <dl className={styles.fields}>
          {account.account_id && <div><dt>当前账号</dt><dd>{account.name || account.account_id} · {account.account_id}</dd></div>}
          <div><dt>连接方式</dt><dd>{[account.profile.polling && "主动拉取", account.profile.webhook && "事件回调"].filter(Boolean).join(" · ") || "插件管理"}</dd></div>
          <div><dt>最近同步</dt><dd>{socialTime(account.last_sync)}</dd></div>
          {account.profile.webhook && account.callback_path && <div><dt>回调路径</dt><dd><code>{account.callback_path}</code></dd></div>}
        </dl>
        {account.reason && <p className={styles.warning}>{account.reason}</p>}
        {!account.enabled ? (
          <button type="button" className="win-btn primary" disabled={busy} onClick={() => void mutate(async () => {
            await apiPatch("/api/v1/system/plugins/{domain}/{plugin_id}", { pathParams: { domain: "channel", plugin_id: id }, body: { enabled: true } });
            return apiGet("/api/v1/operations/social");
          }, "渠道插件已启用")}>启用渠道插件</button>
        ) : connected ? (
          <div className={styles.actions}>
            <button type="button" className="win-btn primary" disabled={busy} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/sync", { pathParams, body: {} }), "已同步会话")}>同步会话</button>
            <button type="button" className="win-btn danger" disabled={busy} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/logout", { pathParams, body: {} }), "已断开连接")}>断开连接</button>
          </div>
        ) : (
          <form className={styles.form} onSubmit={(event) => void login(event)}>
            {pending && account.qr_image.startsWith("data:image/") && <img className={styles.qr} src={account.qr_image} alt="登录验证二维码" />}
            {(account.profile.fields || []).map((field) => (
              <label key={field.key}>{field.label}
                <input type={field.secret ? "password" : "text"} autoComplete={field.secret ? "new-password" : "off"}
                  required={!pending && field.required} placeholder={field.placeholder}
                  value={fields[field.key] || ""} disabled={busy}
                  onChange={(event) => setFields({ ...fields, [field.key]: event.target.value })} />
              </label>
            ))}
            <div className={styles.actions}>
              <button type="submit" className="win-btn primary" disabled={busy}>{pending ? "检查验证状态" : "连接账号"}</button>
              {pending && <button type="button" className="win-btn" disabled={busy} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/logout", { pathParams, body: {} }), "已取消登录")}>取消登录</button>}
              {account.state === "revoked" && <button type="button" className="win-btn" disabled={busy} onClick={() => void mutate(() => apiPost("/api/v1/operations/social/channels/{channel}/logout", { pathParams, body: {} }), "已清除原连接")}>清除原连接</button>}
            </div>
          </form>
        )}
      </section>

      <section className={styles.card} aria-label="渠道权限">
        <h2>渠道权限</h2>
        <form className={styles.form} onSubmit={(event) => void saveAccess(event)}>
          <label>互动模式
            <select value={access.mode} disabled={busy || !connected} onChange={(event) => setAccess({ ...access, mode: event.target.value as SocialAccess["mode"] })}>
              <option value="manual">手动处理</option>
              <option value="draft">自动生成草稿 · 人工审核</option>
              <option value="auto">授权自动回应</option>
            </select>
          </label>
          {access.mode === "auto" && <p className={styles.warning}>允许此渠道在下面已授权的范围内自动发送真实消息。</p>}
          <h3>消息能力</h3>
          <div className={styles.checkList}>
            {declared.map((capability) => {
              const checked = access.capabilities.includes(capability);
              const supported = connected && available.includes(capability);
              return <label key={capability}>
                <input type="checkbox" checked={checked} disabled={busy || (!supported && !checked)}
                  onChange={(event) => {
                    const nextCaps = event.target.checked
                      ? [...access.capabilities, capability]
                      : access.capabilities.filter((item) => item !== capability);
                    const nextDirect = nextCaps.includes("direct");
                    const nextMedia = ["image_direct", "gif_direct", "voice_direct"].some((cap) => nextCaps.includes(cap));
                    setAccess({
                      ...access,
                      capabilities: nextCaps,
                      owner_commands: nextDirect ? access.owner_commands : false,
                      approval_confirmations: nextDirect ? access.approval_confirmations : false,
                      incoming_calls: nextDirect ? access.incoming_calls : false,
                      proactive_media: nextDirect && nextMedia ? access.proactive_media : false,
                    });
                  }} />
                <span>{capabilityLabel(capability)}{!supported && <small className={styles.minor}> · 不可用</small>}</span>
              </label>;
            })}
          </div>
          {declared.some((name) => name.startsWith("voice_") || name.startsWith("receive_voice_")) && (
            <p className={styles.minor}>
              语音条会转写为文字，不接听实时电话。自动回应时，若同一会话已授权收发语音，对语音来信的纯文字回复会合成为语音条。群聊仍遵循提及设置。
            </p>
          )}
          <h3>号主身份与分离授权</h3>
          {account.owner_uid ? <div className={styles.line}>
            <span>已验证 · {account.owner_uid}</span>
            <button type="button" className="win-btn danger" disabled={busy} onClick={() => void mutate(() => apiDelete("/api/v1/operations/social/channels/{channel}/owner", { pathParams }), "号主授权已撤回")}>撤回号主绑定</button>
          </div> : <p className={styles.minor}>在号主的私聊会话中发起身份验证。</p>}
          <label className={styles.line} style={{ display: "flex" }}>
            <input type="checkbox" checked={access.owner_commands} disabled={busy || ((!account.owner_uid || !hasDirect) && !access.owner_commands)} onChange={(event) => setAccess({ ...access, owner_commands: event.target.checked })} /> 允许号主私聊委派并回传结果（单次授权，独立于普通自动回复）
          </label>
          <label className={styles.line} style={{ display: "flex" }}>
            <input type="checkbox" checked={access.approval_confirmations} disabled={busy || ((!account.owner_uid || !hasDirect) && !access.approval_confirmations)} onChange={(event) => setAccess({ ...access, approval_confirmations: event.target.checked })} /> 允许号主在本渠道进行外部高危确认（含 T1 及受限 T2 自动发布/私信自动发送开关；不含登录、凭据、换绑、清库或修改自身授权）
          </label>
          <label className={styles.line} style={{ display: "flex" }}>
            <input type="checkbox" checked={access.proactive_media} disabled={busy || ((!hasDirect || !hasDirectMedia) && !access.proactive_media)} onChange={(event) => setAccess({ ...access, proactive_media: event.target.checked })} /> 允许主动联系发送图片与语音媒体
          </label>
          <label className={styles.line} style={{ display: "flex" }}>
            <input type="checkbox" checked={access.incoming_calls} disabled={busy || ((!account.owner_uid || !hasDirect) && !access.incoming_calls)} onChange={(event) => setAccess({ ...access, incoming_calls: event.target.checked })} /> 允许向已验证号主发送渠道来电通知
          </label>
          <h3>首选联系与工坊来电</h3>
          <label>首选联系渠道
            <select value={preferredChannel} disabled={busy} onChange={(event) => setPreferred(event.target.value)}>
              <option value="">未指定</option>
              {preferredOptions.map((item) => (
                <option key={item.profile.id} value={item.profile.id}>{item.profile.name}</option>
              ))}
            </select>
          </label>
          <label className={styles.line} style={{ display: "flex" }}>
            <input type="checkbox" checked={studioIncomingCalls} disabled={busy} onChange={(event) => setStudioCalls(event.target.checked)} /> 允许工坊主动来电（F 通话入口授权）
          </label>
          <div className={styles.actions}>
            <button type="submit" className="win-btn primary" disabled={busy || !isDirty || !connected}>保存权限</button>
            {isDirty && <button type="button" className="win-btn" disabled={busy} onClick={() => { setLocalAccess(null); setLocalPreferred(null); setLocalStudioCalls(null); setRevision(overview.revision); }}>恢复已保存权限</button>}
          </div>
        </form>
      </section>

      <section className={styles.card} aria-label="临时授权覆盖">
        <div className={styles.summary}>
          <h2>临时授权覆盖</h2>
          {activeOverrides.length > 0 && (
            <button type="button" className="win-btn danger" disabled={busy} onClick={() => void mutate(() => apiDelete("/api/v1/operations/social/overrides"), "已清空全部临时覆盖")}>
              清空全部
            </button>
          )}
        </div>
        <p className={styles.minor}>临时覆盖受有效期约束，换号、撤权、解绑或到期后自动失效。</p>
        {activeOverrides.length > 0 ? (
          <div className={styles.form}>
            {activeOverrides.map((ov) => (
              <div key={ov.id} className={styles.line}>
                <span>
                  {ov.channel || "全局"} · {JSON.stringify(ov.overrides)} · 至 {socialTime(ov.expires_at)}
                  {ov.reason ? `（${ov.reason}）` : ""}
                </span>
                <button type="button" className="win-btn danger" disabled={busy} onClick={() => void mutate(() => apiDelete("/api/v1/operations/social/overrides/{override_id}", { pathParams: { override_id: ov.id } }), "已撤销临时授权")}>
                  撤销
                </button>
              </div>
            ))}
          </div>
        ) : <p className={styles.minor}>当前无生效中的临时授权覆盖。</p>}
        <form className={styles.form} onSubmit={(event) => void addTemporaryOverride(event)}>
          <div className={styles.line}>
            <select aria-label="临时覆盖权限项" value={overrideField} disabled={busy || !connected} onChange={(event) => setOverrideField(event.target.value)}>
              <option value="approval_confirmations">外部审批确认</option>
              <option value="owner_commands">私聊委派</option>
              <option value="proactive_media">主动媒体</option>
              <option value="incoming_calls">渠道来电通知</option>
              <option value="mode">临时降级互动模式</option>
              <option value="studio_incoming_calls">工坊来电权限（全局）</option>
            </select>
            <select aria-label="临时覆盖取值" value={overrideValue} disabled={busy || !connected} onChange={(event) => setOverrideValue(event.target.value)}>
              {overrideField === "mode" ? (
                <>
                  <option value="manual">手动处理</option>
                  <option value="draft">仅生成草稿</option>
                </>
              ) : (
                <>
                  <option value="true">开启</option>
                  <option value="false">关闭</option>
                </>
              )}
            </select>
            <input type="number" aria-label="临时覆盖分钟数" min={1} max={1440} value={overrideDuration} disabled={busy || !connected} onChange={(event) => setOverrideDuration(event.target.value)} style={{ width: "5.5rem" }} />
            <input type="text" aria-label="临时覆盖原因" placeholder="原因（可选）" value={overrideReason} disabled={busy || !connected} onChange={(event) => setOverrideReason(event.target.value)} />
            <button type="submit" className="win-btn" disabled={busy || !connected}>添加临时覆盖</button>
          </div>
        </form>
      </section>

      <SocialApprovalPanel overview={overview} busy={busy} />
    </div>
  );
}
