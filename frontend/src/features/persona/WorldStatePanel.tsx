import { useEffect, useState } from "react";
import { apiGet, apiPut, studioPath } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { useUnsavedGuard } from "@/shared/hooks/useUnsavedGuard";
import { errorMessage } from "@/shared/lib/errors";
import { MEMORIES_CHANGED_EVENT } from "./types";
import styles from "./WorldStatePanel.module.css";
import { HomePanel } from "./home/HomePanel";

type Schema = components["schemas"];
type World = Schema["WorldOverview"];
type Sharing = Schema["SharingOptions"];
type Grant = Schema["SharingGrant"];
type Trials = Schema["ImageTrialList"];
type Trial = Trials["items"][number];

function when(value: number, timeZone: string) {
  return new Date(value * 1000).toLocaleString("zh-CN", {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", timeZone,
  });
}

function People({ world }: { world: World }) {
  const [query, setQuery] = useState("");
  const [selected, select] = useState("");
  const people = world.people.filter((p) =>
    [p.name, p.platform, p.uid].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  const key = (person: World["people"][number]) => JSON.stringify([person.platform, person.uid]);
  const person = people.find((p) => key(p) === selected) || people[0];
  return (
    <div className={styles.stack}>
      <div className={styles.bar}>
        <h3>人物关系</h3>
        <span className="hint">关系变化不会改变系统权限</span>
      </div>
      {world.people.length > 5 && (
        <input type="search" placeholder="搜索昵称或账号" aria-label="搜索人物" value={query}
          onChange={(event) => setQuery(event.target.value)} />
      )}
      {person ? (
        <>
          <div className={styles.bar}>
            <select aria-label="查看人物关系" value={key(person)} onChange={(event) => select(event.target.value)}>
              {people.map((p) => <option key={key(p)} value={key(p)}>{p.name} · {p.platform} {p.uid}</option>)}
            </select>
            <strong>{person.stage}</strong>
            <span className="hint">已确认互动 {person.verified_sessions} 场</span>
          </div>
          <p>{person.cues.join("")}</p>
          <div className={styles.axes}>
            {([["trust", "信任"], ["familiarity", "熟悉"], ["friction", "摩擦"]] as const).map(([field, label]) =>
              <span key={field}>{label} <b>{person.axes[field]?.toFixed(2)}</b></span>)}
          </div>
          {person.sources.length > 0 && (
            <details>
              <summary>查看关系依据（{person.sources.length}）</summary>
              {person.sources.map((s) => <p key={s.source_id} className="hint">
                {when(s.occurred_at, world.timezone)} · {s.channel} · {s.event_type} · {s.source_id}
              </p>)}
            </details>
          )}
        </>
      ) : <p className="hint">{query ? "没有匹配的人物" : "暂无可读取的关系记录"}</p>}
    </div>
  );
}

const keyOf = (g: Grant) => JSON.stringify([g.platform, g.uid, g.memory_id]);

function MemorySharing({ initial }: { initial: Sharing }) {
  const [saved, setSaved] = useState(initial);
  const [grants, setGrants] = useState(saved.grants);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const active = new Set(grants.map(keyOf));
  const dirty = grants.length !== saved.grants.length || saved.grants.some((g) => !active.has(keyOf(g)));
  useUnsavedGuard("persona-sharing", dirty);
  async function save() {
    setBusy(true);
    setNotice("");
    setError("");
    try {
      const next = await apiPut("/api/v1/persona/memory-sharing", {
        body: { grants, revision: saved.revision },
      });
      setSaved(next);
      setGrants(next.grants);
      setNotice(next.grants.length ? "授权已保存" : "全部授权已撤回");
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className={styles.stack}>
      <div className={styles.bar}>
        <h3>跨渠道记忆授权</h3>
        <span className="hint">已生效 {saved.grants.length} 项</span>
      </div>
      {!saved.enabled ? <p className="hint">需核验运营账号、绑定号主身份并开启记忆。</p>
        : !saved.memories.length ? <p className="hint">暂无可共享的已保存记忆。</p>
        : <>
          <p className="hint">仅供回复所选账号的私信时使用。取消勾选并保存后，待发回复也会重新核验。</p>
          <div className={styles.memories}>
            {saved.memories.map((memory) =>
              <div className={styles.row} key={memory.id}>
                <span>{memory.content}</span>
                <div className={styles.bar}>
                  {saved.recipients.map(({ platform, uid }) => {
                    const grant = { platform, uid, memory_id: memory.id };
                    const key = keyOf(grant);
                    return <label key={key}>
                      <input type="checkbox" checked={active.has(key)} disabled={busy}
                        aria-label={memory.content + " · " + platform + " " + uid}
                        onChange={(event) => {
                          setNotice("");
                          setGrants(event.target.checked ? [...grants, grant] : grants.filter((g) => keyOf(g) !== key));
                        }} /> {platform} {uid}
                    </label>;
                  })}
                </div>
              </div>)}
          </div>
          <div className={styles.bar}>
            <button type="button" className="win-btn primary" disabled={!dirty || busy}
              onClick={() => void save()}>{busy ? "正在核验账号…" : "保存授权"}</button>
            <button type="button" className="win-btn" disabled={busy || !grants.length}
              onClick={() => { setNotice(""); setGrants([]); }}>取消全选</button>
            {dirty ? <span className="hint">更改尚未保存</span> : <span role="status">{notice}</span>}
          </div>
        </>}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

function ImageReview({ trial, trials, update, zone }: {
  trial: Trial; trials: Trials; update: (value: Trials) => void; zone: string;
}) {
  const [criterion, choose] = useState(trial.review?.criterion || trials.criteria[0]?.id || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function review(matches: boolean | null) {
    setBusy(true);
    setError("");
    try {
      update(await apiPut("/api/v1/agent/observations/image-trials/{artifact_id}/review", {
        pathParams: { artifact_id: trial.artifact_id },
        body: { criterion: matches === null ? trial.review!.criterion : criterion, matches },
      }));
    } catch (reason) {
      setError(errorMessage(reason));
    } finally {
      setBusy(false);
    }
  }
  const verdict = trial.review;
  return (
    <div className={styles.stack}>
      <img loading="lazy" src={studioPath(trial.preview_url)} alt={"试用图 " + when(trial.created_at, zone)} />
      <div className="hint">{when(trial.created_at, zone)} · {verdict
        ? (trials.criteria.find((item) => item.id === verdict.criterion)?.label || verdict.criterion) +
          (verdict.matches ? "符合" : "不符合")
        : "尚未核验"}</div>
      <div className={styles.bar}>
        <select aria-label="核验项目" value={criterion} disabled={busy} onChange={(event) => choose(event.target.value)}>
          {trials.criteria.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
        </select>
        {([true, false, null] as const).map((matches) => (
          <button className="win-btn" type="button" key={String(matches)}
            disabled={busy || (matches === null && !verdict)} onClick={() => void review(matches)}>
            {matches === null ? "撤销核验" : matches ? "符合" : "不符合"}
          </button>
        ))}
      </div>
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

function Experiences({ initial, refresh }: { initial: World; refresh: (world: World) => void }) {
  const [trials, setTrials] = useState<Trials>();
  const [selected, select] = useState("");
  const [error, setError] = useState("");
  const current = trials?.items.find((t) => t.artifact_id === selected) || trials?.items[0];
  const prior = trials?.items.find((t) => t.artifact_id === current?.prior_artifact_id);
  useEffect(() => {
    const controller = new AbortController();
    apiGet("/api/v1/agent/observations/image-trials", { signal: controller.signal }).then(setTrials)
      .catch((e) => { if (!controller.signal.aborted) setError(errorMessage(e)); });
    return () => controller.abort();
  }, []);
  function update(value: Trials) {
    setTrials(value);
    apiGet("/api/v1/persona/world-state").then(refresh).catch((e) => setError(errorMessage(e)));
  }
  return (
    <div className={styles.stack}>
      <h3>系统变化与试用</h3>
      {initial.experiences.length === 0 && <p className="hint">暂无已记录的变化或试用结果。</p>}
      {initial.experiences.map((item) => (
        <div key={item.source_id}>
          <p>{item.fact}</p>
          <small className="hint">{when(item.occurred_at, initial.timezone)} · {item.source_id}</small>
        </div>
      ))}
      {error && <p role="alert">{error}</p>}
      {current && trials && (
        <details>
          <summary>核验绘图结果（{trials.items.length}）</summary>
          <div className={styles.stack}>
            <p className="hint">只有同题的两次实际出图经过同一项目核验，才能比较画面效果。</p>
            <select aria-label="查看试用图" value={current.artifact_id} onChange={(e) => select(e.target.value)}>
              {trials.items.map((t, i) => (
                <option key={t.artifact_id} value={t.artifact_id}>
                  第 {trials.items.length - i} 次 · {when(t.created_at, initial.timezone)}{t.review ? " · 已核验" : ""}
                </option>
              ))}
            </select>
            <div className={styles.images}>
              {[prior, current].map((t) => t && <div key={t.artifact_id}>
                <h4>{t === prior ? "同题上次" : "本次"}</h4>
                <ImageReview trial={t} trials={trials} update={update} zone={initial.timezone} />
              </div>)}
            </div>
          </div>
        </details>
      )}
    </div>
  );
}

function Snapshot() {
  const [world, setWorld] = useState<World>();
  const [sharing, setSharing] = useState<Sharing>();
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    Promise.all([
      apiGet("/api/v1/persona/world-state", { signal }),
      apiGet("/api/v1/persona/memory-sharing", { signal }),
    ]).then(([state, options]) => {
      if (!signal.aborted) { setWorld(state); setSharing(options); }
    }).catch((e) => { if (!signal.aborted) setError(errorMessage(e)); });
    return () => controller.abort();
  }, []);
  if (error) return <p role="alert">{error}</p>;
  if (!world || !sharing) return <p role="status">正在读取当前角色的记录…</p>;
  return (
    <>
      <p className="hint">{world.account_id ? "运营账号 " + world.account_id : "本地工作台"} · {when(world.as_of, world.timezone)} · {world.timezone}</p>
      <People world={world} />
      <MemorySharing initial={sharing} />
      <Experiences initial={world} refresh={setWorld} />
      {world.interests && <p aria-label="兴趣进度">
        持续跟进 {world.interests.following} 项 · 已收藏 {world.interests.saved} 项 · 已搁置 {world.interests.shelved} 项
        {" "}<a href="#dynamics">管理兴趣与灵感</a>
      </p>}
      {!!world.private_reviews?.length && (
        <div className={styles.stack} aria-label="私人回顾">
          <h3>私人回顾</h3>
          {world.private_reviews.map(review => (
            <article key={review.day}>
              <strong>{review.day}{review.reflection?.feeling ? " · " + review.reflection.feeling : ""}</strong>
              <p>{review.reflection?.thought ?? (review.status === "pending" ? "正在整理" : "本次回顾未能完成")}</p>
              {review.reflection?.next_idea && <p>还想做的事 · {review.reflection.next_idea}</p>}
              {review.pending_replies > 0 && <small>回顾时有 {review.pending_replies} 项私信回复仍在处理</small>}
            </article>
          ))}
        </div>
      )}
      {world.story_enabled && <div className={styles.stack}>
        <h3>角色故事 · 虚构</h3>
        {world.stories.map((s) => <p key={s.id}>{s.text} <small className="hint">
          {when(s.observed_at, world.timezone)} · {s.public ? "可公开" : "仅私下"}
        </small></p>)}
        <p className="hint">{world.next_intent ? "下一步 · " + world.next_intent : "暂无后续计划"}</p>
      </div>}
    </>
  );
}

export function WorldStatePanel({ scopeKey, homeScope, scopeReady }: {
  scopeKey: string; homeScope: string; scopeReady: boolean;
}) {
  const [open, setOpen] = useState(() => window.location.hash === "#world-state");
  const [version, reload] = useState(0);
  useEffect(() => {
    const refresh = () => reload((v) => v + 1);
    const openAnchor = () => {
      if (window.location.hash === "#world-state") setOpen(true);
    };
    window.addEventListener(MEMORIES_CHANGED_EVENT, refresh);
    window.addEventListener("hashchange", openAnchor);
    return () => {
      window.removeEventListener(MEMORIES_CHANGED_EVENT, refresh);
      window.removeEventListener("hashchange", openAnchor);
    };
  }, []);
  return (
    <>
    <HomePanel scopeKey={homeScope} />
    <section id="world-state" data-workspace-anchor="" className={styles.panel} aria-label="世界状态">
      <div className={styles.header}>
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
          <span aria-hidden="true">{open ? "▾" : "▸"}</span> 世界状态
        </button>
        {open ? <button type="button" className="win-btn" onClick={() => reload(version + 1)}>刷新记录</button>
          : <span className="hint">人物关系、记忆授权与系统体验</span>}
      </div>
      {open && (scopeReady
        ? <Snapshot key={scopeKey + "/" + version} />
        : <p role="status">正在读取角色和记忆设置…</p>)}
    </section>
    </>
  );
}
