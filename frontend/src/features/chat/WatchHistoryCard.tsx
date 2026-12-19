interface WatchRecord {
  bvid: string;
  round_id?: string;
  status: string;
  coverage?: string;
  full?: boolean;
  read?: boolean;
  current_state?: string;
}

const coverage: Record<string, string> = {
  all_available_cc: "可用字幕", sampled_visual: "抽样画面", sampled_audio: "抽样音频",
  title_only: "只看标题", comments_only: "只看评论",
};

function WatchRecordRow({ record, status }: { record: WatchRecord; status: string }) {
  const { round_id: round, bvid } = record;
  const link = round ? (
    <a href={`#automation/round/${encodeURIComponent(round)}`}>{bvid}</a>
  ) : /^BV[0-9A-Za-z]{10}$/.test(bvid) ? (
    <a href={`https://www.bilibili.com/video/${bvid}`} target="_blank" rel="noopener noreferrer">{bvid}</a>
  ) : <strong>{bvid}</strong>;
  return (
    <li>
      {link} · {status}
      {record.coverage && ` · ${coverage[record.coverage] || "已记录材料范围"}`}
      {record.read === true && (record.full ? " · 当次读完" : " · 当次部分阅读")}
      {record.current_state === "complete" && !record.full && " · 当前材料已读完"}
    </li>
  );
}

export function WatchHistoryCard({ data, statusLabel }: {
  data: Record<string, unknown>;
  statusLabel: (value: unknown) => string;
}) {
  const records = (data.records || []) as WatchRecord[];
  return (
    <>
      <h2>视频阅读记录</h2>
      <p className="hint">{String(data.day || "")} · {String(data.timezone || "")}</p>
      {!data.available ? <p>当前账号的观看记录不可用。</p> : (
        <>
          <p>当日开始 {Number(data.started ?? 0)} 条 · 读到内容 {Number(data.completed ?? 0)} 条 · 读完当次材料 {Number(data.fully_read ?? 0)} 条</p>
          {typeof data.current_fully_read === "number" && (
            <p className="hint">这些视频目前已读完可用材料 {data.current_fully_read} 条。按视频去重，完整阅读不代表整段播放。</p>
          )}
          {records.length > 0 && (
            <details>
              <summary>查看观看记录</summary>
              <ul>{records.map((record, index) => (
                <WatchRecordRow key={`${record.bvid}-${index}`} record={record} status={statusLabel(record.status)} />
              ))}</ul>
            </details>
          )}
          <a href="#automation/video">查看运营活动</a>
        </>
      )}
    </>
  );
}
