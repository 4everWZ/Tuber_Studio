import { useCallback, useEffect, useRef, useState } from "react";
import { apiRequest } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { errorMessage } from "@/shared/lib/errors";
import { useControlRefresh } from "@/shared/ui/SessionOverrideBanner";
import type { VideoOpportunity } from "./videoStudioTypes";
import styles from "./ArticleWorkspace.module.css";

const endpoint = "/api/v1/operations/articles";
const states: Record<string,string> = {
  draft:"草稿", changes:"需要修改", reviewed:"已通过自审", submitting:"正在提交", submitted:"平台已受理",
  reviewing:"平台审核中", rejected:"平台退回", visible:"公开可见", unknown:"待核对",
};
type Article = components["schemas"]["Article"];
type Row = { id:string; title:string; revision:number; state:string };
type Shelf = { articles:Row[]; policy:{auto_publish_enabled:boolean}; blocked:string };
type Detail = Row & { body:Article|null; blocked:string; selected_revision:number; reason?:string;
  metrics:Record<string,number>; events:Array<{event_id:string; kind:string; text?:string; root_id?:string}> };

function Illustration({path}:{path:string}) {
  const [src, setSrc] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    let url = "";
    setSrc("");
    void apiRequest<Blob>(path,{responseType:"blob",signal:abort.signal}).then(blob=>{
      if (!abort.signal.aborted) setSrc(url=URL.createObjectURL(blob));
    }).catch(()=>{});
    return ()=>{ abort.abort(); if(url) URL.revokeObjectURL(url); };
  },[path]);
  return src ? <img src={src} alt="专栏插图"/> : <span className="hint">正在核验插图</span>;
}

export function ArticleWorkspace({topics}:{topics:VideoOpportunity[]}) {
  const [open,setOpen] = useState(false);
  const [shelf,setShelf] = useState<Shelf>();
  const [source,setSource] = useState("");
  const [selected,setSelected] = useState<Detail>();
  const [body,setBody] = useState<Article|null>(null);
  const [notice,setNotice] = useState("");
  const [busy,setBusy] = useState(false);
  const seq = useRef(0);
  const current = selected?.selected_revision === selected?.revision;
  const editable = !!selected && current && ["draft","reviewed","changes"].includes(selected.state);
  const dirty = !!selected && JSON.stringify(body) !== JSON.stringify(selected.body);
  const path = endpoint+"/"+selected?.id;
  const load = useCallback(async()=>{
    const key = ++seq.current;
    const data = await apiRequest<Shelf>(endpoint);
    if(key !== seq.current) return;
    setShelf(data);
    setSelected(prev=>{
      if(prev && !data.articles.some(a=>a.id===prev.id)) return undefined;
      return prev;
    });
  },[]);
  const refresh = useCallback(()=>{
    if(open) void load().catch(e=>setNotice(errorMessage(e)));
  },[load,open]);
  useControlRefresh("system",refresh);
  useEffect(refresh,[refresh,topics]);
  useEffect(()=>{
    if(!selected?.body || !open) return;
    const abort = new AbortController();
    void apiRequest<Detail>(endpoint+"/"+selected.id+"?revision="+selected.selected_revision,{signal:abort.signal})
      .then(d=>{
        if(abort.signal.aborted) return;
        if(!d.body || d.revision!==selected.revision){
          setSelected(d); setBody(d.body);
        }
      }).catch(()=>{if(!abort.signal.aborted){setSelected(undefined);setBody(null);}});
    return ()=>abort.abort();
  },[selected,open,topics]);
  async function perform(work:()=>Promise<Detail|void>){
    if(busy) return;
    setBusy(true); setNotice("");
    try{
      const detail = await work();
      if(detail){setSelected(detail); setBody(detail.body);}
      await load();
    }catch(e){setNotice(errorMessage(e));}
    finally{setBusy(false);}
  }
  function read(id:string,revision?:number){
    void perform(()=>apiRequest<Detail>(endpoint+"/"+id+(revision?"?revision="+revision:"")));
  }
  const start=(compose:boolean)=>void perform(()=>apiRequest<Detail>(endpoint,{method:"POST",body:{source_id:source,compose}}));
  function action(name:string){
    void perform(()=>apiRequest<Detail>(path+name,{method:name?"POST":"PUT",body:name==="/reconcile"?undefined:
      {revision:selected!.revision,...(name?{}:{body})}}));
  }
  function updatePart(index:number, patch:Partial<Article["sections"][number]>){
    if(body) setBody({...body,sections:body.sections.map((s,i)=>i===index?{...s,...patch}:s)});
  }
  function illustrate(index:number){
    void perform(async()=>{
      const data=await apiRequest<{artifact_id?:string;status:string;error?:string}>(path+"/illustrate?index="+index,
        {method:"POST",body:{revision:selected!.revision}});
      if(data.artifact_id) updatePart(index,{image:data.artifact_id});
      else setNotice(data.error || "配图进度 "+data.status+"，稍后再次点击查看结果。");
    });
  }
  return <section className={"panel "+styles.workspace} data-article-workspace="">
    <div className="panel-heading">
      <div><strong>长图文与专栏</strong><p className="hint">从公开材料起稿，按章节编辑，保留每次修订。</p></div>
      <button type="button" aria-expanded={open} onClick={()=>setOpen(!open)}>{open?"收起专栏":"进入专栏"}</button>
    </div>
    {open && <>
      {notice && <p role="status">{notice}</p>}
      {shelf && <fieldset disabled={busy}>
        <div className="actions">
          <label><input type="checkbox" checked={shelf.policy.auto_publish_enabled} onChange={e=>{
            const enabled=e.target.checked;
            void perform(async()=>{await apiRequest(endpoint+"/policy",{method:"PUT",body:{auto_publish_enabled:enabled}});});
          }}/> 允许当前角色在此账号自主投稿专栏</label>
          <button type="button" onClick={refresh}>刷新稿件</button>
        </div>
        <p className="hint">{shelf.blocked || "开关只适用于开启后新创作并通过自审的文章。"} 不会自动补投旧稿。</p>
        <div className="actions">
          <select aria-label="专栏公开选题" value={source} onChange={e=>setSource(e.target.value)}>
            <option value="">选择公开依据</option>
            {topics.map(t=><option key={t.id} value={t.id}>{t.topic}</option>)}
          </select>
          <button disabled={!source||dirty} onClick={()=>start(true)}>让角色起稿</button>
          <button disabled={!source||dirty} onClick={()=>start(false)}>手动起稿</button>
        </div>
        <div className={styles.layout}>
          <nav aria-label="专栏稿件">{shelf.articles.map(a=><button key={a.id} type="button" disabled={dirty}
            aria-current={a.id===selected?.id} onClick={()=>read(a.id)}>
            <strong>{a.title}</strong><small>{states[a.state]} · v{a.revision}</small></button>)}</nav>
          {selected && <section>
            <div className="actions">
              <strong>{states[selected.state]} · v{selected.revision}</strong>
              <select aria-label="查看修订" disabled={dirty} value={selected.selected_revision}
                onChange={e=>read(selected.id,Number(e.target.value))}>
                {Array.from({length:selected.revision},(_,i)=>selected.revision-i).map(v=><option key={v} value={v}>查看 v{v}</option>)}
              </select>
              {dirty && <button onClick={()=>setBody(selected.body)}>放弃未保存编辑</button>}
            </div>
            {selected.reason && <p>{selected.reason}</p>}
            {selected.blocked && <p className="hint">{selected.blocked}</p>}
            {body && <>
              {editable && <details open>
                <summary>编辑稿件</summary>
                <label>文章标题<input value={body.title} onChange={e=>setBody({...body,title:e.target.value})}/></label>
                <label>摘要<textarea value={body.summary} onChange={e=>setBody({...body,summary:e.target.value})}/></label>
                <div className="actions">
                  <label>系列<input value={body.series} onChange={e=>setBody({...body,series:e.target.value})}/></label>
                  <label>平台分类编号<input type="number" min="0" value={body.category} onChange={e=>setBody({...body,category:Number(e.target.value)})}/></label>
                  <label>文集编号<input type="number" min="0" value={body.collection} onChange={e=>setBody({...body,collection:Number(e.target.value)})}/></label>
                </div>
                {body.sections.map((s,i)=><fieldset key={i}>
                  <legend>第 {i+1} 节</legend>
                  <label>章节名称<input value={s.heading} onChange={e=>updatePart(i,{heading:e.target.value})}/></label>
                  <label>正文<textarea rows={6} value={s.text} onChange={e=>updatePart(i,{text:e.target.value})}/></label>
                  <label>代码<textarea value={s.code} onChange={e=>updatePart(i,{code:e.target.value})}/></label>
                  <label>流程图节点（每行一个）<textarea value={(s.diagram||[]).join("\n")} onChange={e=>updatePart(i,{diagram:e.target.value?e.target.value.split("\n"):[]})}/></label>
                  <label>图注<input value={s.caption} onChange={e=>updatePart(i,{caption:e.target.value})}/></label>
                  <div className="actions">
                    <button disabled={dirty} onClick={()=>illustrate(i)}>使用角色垫图配图</button>
                    {s.image && <button onClick={()=>setBody({...body,cover:s.image})}>设为封面</button>}
                    {body.sections.length>1 && <button onClick={()=>setBody({...body,sections:body.sections.filter((_,j)=>j!==i)})}>移除此节</button>}
                  </div>
                </fieldset>)}
                <button onClick={()=>setBody({...body,sections:[...body.sections,{heading:"",text:"",caption:"",code:"",image:""}]})}>增加章节</button>
                <label>资料出处（每行一条）<textarea value={(body.citations||[]).join("\n")} onChange={e=>setBody({...body,citations:e.target.value.split("\n")})}/></label>
                <div className="actions">
                  <button className="primary" disabled={!dirty} onClick={()=>action("")}>保存修订</button>
                  <button disabled={dirty} onClick={()=>action("/review")}>提交自审</button>
                  <button disabled={dirty||!!selected.blocked||selected.state!=="reviewed"} onClick={()=>action("/submit")}>投稿此版</button>
                </div>
              </details>}
              <article aria-label="专栏预览">
                <small>{body.series} · {dirty?"预览未保存修改":"预览 v"+selected.selected_revision}</small>
                <h2>{body.title}</h2><p>{body.summary}</p>
                {body.cover && <Illustration path={path+"/images/"+body.cover}/>}
                {body.sections.map((s,i)=><div key={i}><h3>{s.heading}</h3><p>{s.text}</p>
                  {s.code&&<pre>{s.code}</pre>}
                  {!!s.diagram?.length && <strong>{s.diagram.join(" → ")}</strong>}
                  {s.image&&<Illustration path={path+"/images/"+s.image}/>}
                  <p className="hint">{s.caption}</p></div>)}
                <ol>{body.citations?.map((s,i)=><li key={i}>{s}</li>)}</ol>
              </article>
            </>}
            {["unknown","reviewing","submitted","visible"].includes(selected.state) && <button
              onClick={()=>action("/reconcile")}>核对投稿与反馈</button>}
            {Object.entries(selected.metrics).map(([k,v])=><p key={k}>{k} · {v}</p>)}
            {selected.events.filter(e=>e.text).map(e=><p key={e.event_id}>楼 {e.root_id} · {e.text}</p>)}
          </section>}
        </div>
      </fieldset>}
    </>}
  </section>;
}
