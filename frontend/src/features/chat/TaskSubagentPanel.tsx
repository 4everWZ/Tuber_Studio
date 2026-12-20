import { useState, type FormEvent } from "react";
import { apiPost } from "@/shared/api/client";
import { errorMessage } from "@/shared/lib/errors";
import { createRequestId, type AgentTask, type TaskBudget } from "./types";

const LIMITS = [
  ["model_calls", "模型调用"], ["input_tokens", "输入 Token"], ["output_tokens", "输出 Token"],
] as const;
const EMPTY = { model_calls: 0, input_tokens: 0, output_tokens: 0 };
const STATES: Record<string, string> = { scheduled: "已预约", queued: "等待执行", running: "执行中", waiting: "等待", paused: "暂停", completed: "完成", failed: "未完成", cancelled: "已停止" };

function BudgetFields({ value, onChange }: { value: TaskBudget; onChange: (value: TaskBudget) => void }) {
  return <div className="form-grid">
    {LIMITS.map(([field, label]) => <label key={field}>{label}
      <input type="number" min={1} required value={value[field] || ""}
        onChange={(event) => onChange({ ...value, [field]: Number(event.target.value) })} />
    </label>)}
  </div>;
}

export function TaskSubagentPanel({ task, onUpdated, onOpenTask }: {
  task: AgentTask;
  onUpdated: (task: AgentTask) => void;
  onOpenTask: (id: string) => void;
}) {
  const state = task.subagent_budget;
  const [budget, setBudget] = useState<TaskBudget>(state?.caps || EMPTY);
  const [allocation, setAllocation] = useState<TaskBudget>(EMPTY);
  const [goal, setGoal] = useState("");
  const [tools, setTools] = useState<string[]>([]);
  const [sources, setSources] = useState<string[]>([]);
  const [editing, setEditing] = useState(false);
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [requestId, setRequestId] = useState(createRequestId);
  const canChange = task.can_control !== false && !["completed", "failed", "cancelled"].includes(task.status);
  if (task.parent_task) return <button onClick={() => onOpenTask(task.parent_task!.id)}>返回父任务</button>;
  if (!state && !canChange && !task.earlier_subagents?.length) return null;

  async function configure(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    try {
      const updated = await apiPost<"/api/v1/agent/tasks/{identity}/subagent-budget", AgentTask>(
        "/api/v1/agent/tasks/{identity}/subagent-budget", { pathParams: { identity: task.id }, body: { revision: task.revision, budget } });
      onUpdated(updated);
      setEditing(false);
      setNotice("");
    } catch (error) { setNotice(errorMessage(error)); }
    finally { setBusy(false); }
  }

  async function spawn(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    try {
      const updated = await apiPost<"/api/v1/agent/tasks/{identity}/subagents", AgentTask>(
        "/api/v1/agent/tasks/{identity}/subagents", { pathParams: { identity: task.id }, body: {
          revision: task.revision, request_id: requestId,
          child: { goal, budget: allocation, read_tools: tools, source_steps: sources },
        } });
      onUpdated(updated);
      setAdding(false);
      setGoal("");
      setAllocation(EMPTY);
      setTools([]);
      setSources([]);
      setRequestId(createRequestId());
      setNotice("");
    } catch (error) { setNotice(errorMessage(error)); }
    finally { setBusy(false); }
  }

  return <section className="chat-task-steer">
    <h3>子代理与父任务预算</h3>
    {state && <dl>
      {LIMITS.map(([field, name]) => <div key={field}><dt>{name}</dt>
        <dd>已计入 {state.used[field].toLocaleString()} · 预留 {state.reserved[field].toLocaleString()} · 剩余 {state.available[field].toLocaleString()} / {state.caps[field].toLocaleString()}</dd></div>)}
    </dl>}
    {!!state?.unconfirmed_usage?.requests && <p className="hint">{state.unconfirmed_usage.requests} 次请求用量尚未完全确认，保留其计量预算。</p>}
    {state?.children.map((child) => <div key={child.id}>
      <button type="button" onClick={() => onOpenTask(child.id)}>{child.goal} · {STATES[child.status] || child.status}</button>
      <p className="hint">{child.released ? "剩余额度已释放" : "资源已预留"} · 模型调用 {child.used.model_calls}/{child.budget.model_calls}</p>
    </div>)}
    {!!task.earlier_subagents?.length && <details><summary>过去修订的子代理</summary>
      {task.earlier_subagents.map((child) => <p key={child.id}>
        <button type="button" onClick={() => onOpenTask(child.id)}>{child.goal} · 父任务 r{child.parent_revision} · {STATES[child.status] || child.status}</button>
      </p>)}
    </details>}
    {canChange && (editing ? <form onSubmit={(event) => void configure(event)}>
      <BudgetFields value={budget} onChange={setBudget} />
      <button type="submit" disabled={busy}>保存父任务总预算</button>
      <button type="button" onClick={() => setEditing(false)}>关闭</button>
    </form> : <button type="button" onClick={() => { setBudget(state?.caps || EMPTY); setEditing(true); }}>{state ? "调整总预算" : "分配子代理预算"}</button>)}
    {canChange && state && !editing && (adding ? <form onSubmit={(event) => void spawn(event)}>
      <label>子任务目标<textarea required maxLength={2000} value={goal} onChange={(event) => setGoal(event.target.value)} /></label>
      <BudgetFields value={allocation} onChange={setAllocation} />
      {!!state.read_tools.length && <fieldset><legend>获准只读工具</legend>
        {state.read_tools.map((name) => <label key={name}><input type="checkbox" checked={tools.includes(name)}
          onChange={(event) => setTools(event.target.checked ? [...tools, name] : tools.filter((tool) => tool !== name))} />{name}</label>)}
      </fieldset>}
      {!!state.source_steps.length && <fieldset><legend>父任务来源回执</legend>
        {state.source_steps.map((source) => <label key={source.id}><input type="checkbox" checked={sources.includes(source.id)}
          onChange={(event) => setSources(event.target.checked ? [...sources, source.id] : sources.filter((id) => id !== source.id))} />{source.label}</label>)}
      </fieldset>}
      <button type="submit" disabled={busy || LIMITS.some(([field]) => allocation[field] > state.available[field])}>创建子代理</button>
      <button type="button" onClick={() => setAdding(false)}>取消</button>
    </form> : <button type="button" onClick={() => setAdding(true)} disabled={LIMITS.some(([field]) => state.available[field] <= 0)}>新增子代理</button>)}
    {notice && <p role="alert">{notice}</p>}
  </section>;
}
