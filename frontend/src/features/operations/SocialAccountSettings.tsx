import { useEffect, useState, type FormEvent } from "react";
import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "@/shared/api/client";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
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
  const [revision, setRevision] = useState(overview.revision);
  const saved = accessFor(overview, id);
  const access = localAccess || saved;
  const isDirty = JSON.stringify(access) !== JSON.stringify(saved);
  const available = account.capabilities;
  const declared = Array.from(new Set([...(account.profile.capabilities || []), ...available, ...access.capabilities]));
  const connected = account.state === "connected";
  const pending = account.state === "pending";
  useUnsavedGuard(`social-policy-${id}`, isDirty || Object.values(fields).some(Boolean));

  function setAccess(next: SocialAccess) {
    if (!isDirty) setRevision(overview.revision);
    setLocalAccess(next);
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
    const policy = { ...overview.policy, channels: { ...overview.policy.channels, [id]: access } };
    if (await mutate(() => apiPut("/api/v1/operations/social/policy", { body: { revision, policy } }), "权限已保存")) setLocalAccess(null);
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
                  onChange={(event) => setAccess({ ...access, capabilities: event.target.checked ? [...access.capabilities, capability] : access.capabilities.filter((item) => item !== capability), owner_commands: capability === "direct" && !event.target.checked ? false : access.owner_commands })} />
                <span>{capabilityLabel(capability)}{!supported && <small className={styles.minor}> · 不可用</small>}</span>
              </label>;
            })}
          </div>
          {declared.some((name) => name.startsWith("voice_") || name.startsWith("receive_voice_")) && (
            <p className={styles.minor}>
              语音条会转写为文字，不接听实时电话。自动回应时，若同一会话已授权收发语音，对语音来信的纯文字回复会合成为语音条。群聊仍遵循提及设置。
            </p>
          )}
          <h3>号主身份</h3>
          {account.owner_uid ? <div className={styles.line}>
            <span>已验证 · {account.owner_uid}</span>
            <button type="button" className="win-btn danger" disabled={busy} onClick={() => void mutate(() => apiDelete("/api/v1/operations/social/channels/{channel}/owner", { pathParams }), "号主授权已撤回")}>撤回号主绑定</button>
          </div> : <p className={styles.minor}>在号主的私聊会话中发起身份验证。</p>}
          <label className={styles.line} style={{ display: "flex" }}>
            <input type="checkbox" checked={access.owner_commands} disabled={busy || ((!account.owner_uid || !access.capabilities.includes("direct")) && !access.owner_commands)} onChange={(event) => setAccess({ ...access, owner_commands: event.target.checked })} /> 允许号主私聊委派并回传结果（单次授权，独立于普通自动回复）
          </label>
          <div className={styles.actions}>
            <button type="submit" className="win-btn primary" disabled={busy || !isDirty || !connected}>保存权限</button>
            {isDirty && <button type="button" className="win-btn" disabled={busy} onClick={() => { setLocalAccess(null); setRevision(overview.revision); }}>恢复已保存权限</button>}
          </div>
        </form>
      </section>
    </div>
  );
}
