import { OperationContinuationCard, StatusPill } from "@/shared";
import type { DynamicDecision, DynamicMaterials, DynamicMemory } from "./types";
import { SourceItemsList, formatDateTime } from "./DynamicSources";
import { DynamicInterests, type Interest } from "./DynamicInterests";
import styles from "./operations.module.css";

const DECISION_STATUS_LABELS: Record<string, string> = {
  completed: "已完成",
  deferred: "等待重评",
  reconsidered: "已重新评估",
  collect: "留作灵感",
  merge: "合并灵感",
  shelve: "搁置",
  posted: "已生成",
  skipped: "暂不发动态",
  failed: "失败",
  cancelled: "已取消",
  queued: "排队中",
  running: "处理中",
};

export function DynamicHistory({
  materials, materialsLoadError, decisions, memories, memoryErrors, handleToggleMemoryPublic, onRefresh,
}: {
  materials: (DynamicMaterials & { interests?: Interest[] }) | null;
  materialsLoadError: string | null;
  decisions: (DynamicDecision & { reconsider_at?: number; reconsidered_by?: number; post_error?: string })[];
  memories: DynamicMemory[];
  memoryErrors: Map<number, string>;
  handleToggleMemoryPublic: (memory: DynamicMemory, value: boolean) => Promise<void>;
  onRefresh: () => Promise<void>;
}) {
  return (
    <>
      {/* 4. Latest Materials */}
      <section className="panel" data-dynamic-materials="" style={{ marginBottom: 16 }}>
        <h2>近期可取材材料</h2>
        {materialsLoadError ? (
          <div className="feature-note" role="alert">
            <span>近期可取材材料读取失败：{materialsLoadError}</span>
            <button
              type="button"
              className="win-btn"
              style={{ marginLeft: 10 }}
              onClick={() => void onRefresh()}
            >
              重试
            </button>
          </div>
        ) : (
          <SourceItemsList sources={materials?.sources || []} />
        )}
      </section>

      {materials?.interests && <DynamicInterests items={materials.interests} refresh={onRefresh} />}
      {/* 5. Decisions History */}
      <section className="panel" data-dynamic-decisions="" style={{ marginBottom: 16 }}>
        <h2>动态评估决策历史</h2>
        {decisions.length === 0 ? (
          <p className="hint">暂无动态评估决策记录。</p>
        ) : (
          <div className={styles.tableWrap}>
            <table>
              <thead>
                <tr>
                  <th>编号</th>
                  <th>动作与状态</th>
                  <th>触发方式</th>
                  <th>原因 / 说明</th>
                  <th>续跑</th>
                </tr>
              </thead>
              <tbody>
                {decisions.map((dec) => (
                  <tr key={dec.id} data-decision-id={String(dec.id)}>
                    <td>
                      #{dec.id}
                      <span className={styles.cellSub}>{formatDateTime(dec.created_at)}</span>
                    </td>
                    <td>
                      <StatusPill
                        label={`${dec.action} · ${DECISION_STATUS_LABELS[dec.status] || dec.status}`}
                        tone={
                          dec.status === "failed"
                            ? "bad"
                            : dec.status === "completed" || dec.status === "posted"
                              ? "good"
                              : "neutral"
                        }
                      />
                    </td>
                    <td>{dec.manual ? "手动触发" : "自主巡航"}</td>
                    <td>{dec.post_error || dec.error || dec.reason || "—"}
                      {dec.status === "deferred" && <div>预计重评 {formatDateTime(dec.reconsider_at)}</div>}
                      {dec.reconsidered_by && <div>重评结果见 #{dec.reconsidered_by}</div>}
                    </td>
                    <td>
                      {dec.continuation ? (
                        <OperationContinuationCard
                          value={dec.continuation}
                          channel="dynamics"
                          localId={dec.id}
                          entityStatus={dec.status}
                          onRefresh={() => onRefresh()}
                        />
                      ) : (
                        "—"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* 6. Public Memories */}
      <section className="panel" data-dynamic-memories="">
        <h2>公开动态记忆</h2>
        {memories.length === 0 ? (
          <p className="hint">暂无动态记忆条目。</p>
        ) : (
          <div className={styles.tableWrap}>
            <table>
              <thead>
                <tr>
                  <th>允许公开提及</th>
                  <th>类型</th>
                  <th>记忆内容</th>
                </tr>
              </thead>
              <tbody>
                {memories.map((mem) => (
                  <tr key={mem.id} data-memory-id={String(mem.id)}>
                    <td>
                      <label>
                        <input
                          type="checkbox"
                          checked={Boolean(mem.public)}
                          aria-label={`记忆 #${mem.id} 允许公开提及`}
                          onChange={(e) => void handleToggleMemoryPublic(mem, e.target.checked)}
                        />
                      </label>
                    </td>
                    <td>
                      {mem.kind || "memory"}
                      {mem.fictional ? <span className={styles.cellSub}>设定</span> : null}
                    </td>
                    <td>
                      {mem.text}
                      {memoryErrors.get(mem.id) && (
                        <p className="hint err" role="alert">
                          {memoryErrors.get(mem.id)}
                        </p>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
