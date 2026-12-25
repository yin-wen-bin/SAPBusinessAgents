import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Locale } from "../lib/types";
import { feedbackContextFailureText } from "../lib/agentDraft";
import { describeWorkPage, currentWorkPage, sameWorkObject, pinHandoff, acceptedHandoff, type WorkAction, type WorkEntry, type WorkTarget } from "../lib/workAssistant";
import SafeMarkdown from "./SafeMarkdown";
import WorkProgress from "./WorkProgress";
import { currentSnapshot, cursor, remaining, retryDelay, type Cursor, type Outage, type ProgressEvent } from "../lib/workProgress";
import { currentDraftNotes, draftSync, sameWorkRevision, notesChanged, type DraftNotes } from "../lib/workAssistant";
import { AssistantResize, useAssistantWidth } from "./AssistantResize";
import "../styles/work-assistant.css";

type Issue={error?:string;tool?:string;validation?:unknown;basis?:string;revision?:number;source?:string;unresolved?:boolean;field?:(string|number)[]};
type Turn = {turnId:string; requestId:string; message:string; status:string; target?:WorkTarget;
  progressEvents?:ProgressEvent[];createdAt?:string;
  editIssue?:string;revisionConflict?:{role:"target"|"reference";requested:number;actual:number};
  autoApply?:boolean;framework?:string;savePolicy?:"manual"|"auto";
  assistantResponse?:string; recommendations?:Record<string,string>; identityConfirmed?:string;
  answer?:string; progress?:string; error?:string; contextDiagnostic?:unknown; applied?:boolean; sourceTurnId?:string; resultRevision?:number; runId?:string; runStatus?:string;
  nativeCapabilities?:string[];continuedSession?:boolean;
  investigationNotes?:Issue[];nativePhase?:string;canSteer?:boolean;supplements?:{requestId:string;message:string;status:string}[];
  firstIssue?:Issue;lastIssue?:Issue;failedAtStage?:string;interruptedAtStage?:string;references?:{label:string; ref:string; url?:string;readStatus?:string}[]; actions?:WorkAction[];
  repeatBlocker?:{tool:string;stage:string;cause:string};
  resumable?:boolean;resumeTurnId?:string;stepCount?:number;model?:string;provider?:string;
  readback?:"matched"|"mismatch"|"unavailable";
  imageStatus?:"included"|"unsupported";
  coverage?:{review:string;issues:string[];advice?:string[];items:{path:string;zh?:string;en?:string;status:"changed"|"untouched"|"needs_correction"|"retained"|"separate"|"recommend"|"needs_confirmation"|"blocked";reason?:string;suggested?:string;current?:string;required?:boolean;before?:unknown;after?:unknown}[]};
  canSaveIncomplete?:boolean; savedIncomplete?:boolean; remainingIssues?:string[];
  pendingCandidate?:{digest?:string;changes?:unknown}; followUps?:string[];usage?:{
    calls:number;tools:number;researchCalls?:number;tokens?:number|null;elapsedMs?:number;
    modelCalls?:number|null;inputTokens?:number;cachedInputTokens?:number;outputTokens?:number;sdkTurns?:number;cacheWriteTokens?:number;
    prepareMs?:number;admissionMs?:number;dispatchMs?:number;reusedReads?:number;
    promptBytes?:number;contextBytes?:number;toolSchemaBytes?:number;toolResultBytes?:number;
    toolStats?:Record<string,{calls:number;errors:number;bytes:number;elapsedMs:number;formatErrors?:number;notVerified?:number;verified?:number}>;
  };
  editOutcome?:"awaiting_action"|"inspected"|"awaiting_input"|"unresolved"|"verification_incomplete"|"unchanged"|"candidate_ready"|"saved";
  localResume?:boolean; verification?:{total:number;completed:number;currentIndex?:number|null;phase:string;itemSeconds?:number;remainingSeconds?:number};
  dispatching?:{provider:string; model?:string; step:number};
  providerHistory?:{provider:string;model?:string;fromStep:number;throughStep:number}[];
  engineeringCandidate?:{id:string;digest:string;paths?:string[];test?:{runner:string;exit_code:number}};
  candidate?:{digest?:string;summary?:string; changes?:unknown; validation?:unknown}; };
type Local = {sessionId:string; text:string; open:boolean; target?:WorkTarget; reference?:WorkTarget; pending?:string;pendingSave?:string;autoRequest?:string; outage?:Outage; lastSeen?:Cursor};
type Conversation = Pick<Local,"sessionId"|"target"> & { started: number };
const storeKey = "sapba:work-assistant:v1";
const initial = (): Local => ({sessionId:"", text:"", open:false});
const active = (t:Turn) => t.status === "queued" || t.status === "running";
const detailText = (v:unknown) => typeof v === "string" ? v : JSON.stringify(v, null, 2);
const fieldText = (v:unknown) => Array.isArray(v) && v.every(e=>typeof e==="string") ? v.join(", ") : detailText(v) ?? "—";
function Comparison({before,after,zh}:{before:unknown;after:unknown;zh:boolean}){
  const left=fieldText(before),right=fieldText(after);
  if(left.length+right.length<100)return <p>{left} → {right}</p>;
  return <details className="work-compare"><summary>{zh?"对比修改前后":"Compare values"}</summary>
    <p>{zh?"修改前":"Before"}</p><pre>{left}</pre><p>{zh?"修改后":"After"}</p><pre>{right}</pre>
    {(left.endsWith("…") || right.endsWith("…")) && <small>{zh?"仅显示已返回的预览。":"Showing the returned preview only."}</small>}
  </details>;
}
function Values({value,zh}:{value:unknown;zh:boolean}) {
  if(value==null)return <>—</>;
  if(Array.isArray(value))return <ul>{value.map((v,i)=><li key={i}>{v && typeof v==="object" ? <details><summary>{String(v.path || v.name || v.check || i+1)}</summary><pre>{detailText(v)}</pre></details> : String(v)}</li>)}</ul>;
  if(typeof value==="object"){
    const labels:Record<string,string>=zh?{status:"验证状态",fixture_checks:"模拟检查",live_run:"真实运行",business_acceptance:"业务验收",path:"位置",constraint:"约束",changed:"变更"}:{status:"Verification status",fixture_checks:"Fixture checks",live_run:"Live run",business_acceptance:"Business acceptance",path:"Path",constraint:"Constraint",changed:"Changed"};
    const val=(v:unknown)=>typeof v==="boolean"?(v?(zh?"是":"Yes"):(zh?"否":"No")):v==="validated_offline"?(zh?"离线验证通过":"Validated offline"):v==="unchanged"?(zh?"无改动":"Unchanged"):String(v);
    return <dl>{Object.entries(value).map(([k,v])=><div key={k}><dt>{labels[k]||k}</dt><dd>{typeof v==="object"?<pre>{detailText(v)}</pre>:val(v)}</dd></div>)}</dl>;
  }
  return <>{String(value)}</>;
}
function secureLink(value:string|undefined, action=false,locale?:Locale) {
  if (!value) return;
  try { const u = new URL(value, location.origin);
    if(locale && u.origin===location.origin && /^\/(zh|en)\//.test(u.pathname)){
      const base=location.pathname.match(/^(.*?)\/(?:zh|en)(?:\/|$)/)?.[1] || "";
      u.pathname=base+u.pathname.replace(/^\/(zh|en)\//,"/"+locale+"/");
    }
    if (u.origin === location.origin && /^https?:$/.test(u.protocol)) return u.href;
    if (!action && u.protocol === "https:" && !u.username && !u.password) return u.href;
  } catch { /* Opaque references are displayed as text. */ }
}
export default function WorkAssistant({locale, apiBase}: {locale:Locale;apiBase:string}) {
  const zh = locale === "zh", t = (z:string,e:string) => zh ? z : e;
  const input = useRef<HTMLTextAreaElement>(null), opener = useRef<HTMLElement | null>(null);
  const pane = useAssistantWidth("work",400), feed = useRef<HTMLDivElement>(null);
  const atEnd = useRef(true), menu = useRef<HTMLDetailsElement>(null);
  const [away,setAway]=useState(false);
  const [recent,setRecent] = useState<Conversation[]>([]);
  const state = useRef<Local>(initial()), [local, setLocal] = useState(initial);
  const [page,setPage] = useState<WorkTarget>(), [turns,setTurns] = useState<Turn[]>([]), turnsRef = useRef<Turn[]>([]);
  const [notice,setNotice] = useState(""), [reading,setReading] = useState(false), [unread,setUnread] = useState(false);
  const [sources,setSources]=useState<Record<string,string>>({});
  const [cancelling,setCancelling]=useState<string>(),posting=useRef(false);
  const lastApplied = useRef(new Set<string>()), getSerial = useRef(0), life = useRef(0);
  const historySession = useRef("");
  const inFlight = useRef<AbortController | null>(null);
  const hasAttachments = useRef(false);
  const [pageDirty,setPageDirty] = useState(false);
  const [notes, setNotes] = useState<DraftNotes>();
  const submittedNotes = useRef<{ requestId: string; acknowledge: () => void } | null>(null);
  useEffect(() => {
    const sync = () => setNotes(currentDraftNotes());
    window.addEventListener(notesChanged, sync);
    sync();
    return () => window.removeEventListener(notesChanged, sync);
  }, []);
  const put = useCallback((patch: Partial<Local>) => {
    const next = {...state.current,...patch};
    state.current = next; setLocal(next);
    // An auto-save is a live page grant, not a durable side effect of loading history.
    try {sessionStorage.setItem(storeKey, JSON.stringify({...next,autoRequest:undefined}));} catch { /* still works for this page */ }
  },[]);
  const disconnect = useCallback((denied=false) => {
    const old=state.current.outage;
    setUnread(true);
    put({autoRequest:undefined,outage:{since:old?.since ?? Date.now(),failures:(old?.failures ?? 0)+1,
      denied,stopped:denied || !!old?.stopped || (!!old && !remaining(old))}});
  },[put]);
  const read = useCallback(async (mode:"auto"|"manual"|"afterPost"="auto") => {
    const offline=state.current.outage;
    if(mode==="auto" && (document.hidden || posting.current || offline?.stopped))return;
    if(mode==="auto" && offline && !remaining(offline)){
      put({outage:{...offline,stopped:true}});return;
    }
    if(inFlight.current){
      if(mode!=="afterPost")return;
      inFlight.current.abort();
    }
    const session = state.current.sessionId, epoch = ++getSerial.current;
    if (!session) return;
    const controller=new AbortController();
    inFlight.current=controller;
    const timeout=window.setTimeout(()=>controller.abort(),offline && mode==="auto" ? Math.min(15000,remaining(offline)):15000);
    setReading(true);
    try {
      const res = await fetch(`${apiBase}/api/work-assistant/sessions/${encodeURIComponent(session)}`,{cache:"no-store",signal:controller.signal});
      if(!res.ok)throw res;
      const payload = await res.json();
      if (epoch !== getSerial.current || session !== state.current.sessionId) return;
      const list:Turn[] = payload.turns;
      if(controller.signal.aborted || !Array.isArray(list) || payload.sessionId!==session ||
        !currentSnapshot(session,list,turnsRef.current,state.current.lastSeen))throw new Error("invalid_session");
      const pending=state.current.pending;
      const supplement=pending ? list.flatMap(row=>row.supplements || []).find(row=>row.requestId===pending):undefined;
      const confirmed = list.find(row=>row.requestId===pending);
      if(pending && (!confirmed && !supplement || (state.current.pendingSave &&
          confirmed?.sourceTurnId && confirmed.sourceTurnId!==state.current.pendingSave)))throw new Error("original_not_found");
      historySession.current = session;
      turnsRef.current=list; setTurns(list); setUnread(false);
      const lastSeen=list.length ? cursor(list[list.length-1]):undefined;
      if(state.current.outage || JSON.stringify(lastSeen)!==JSON.stringify(state.current.lastSeen))put({outage:undefined,lastSeen});
      if(supplement?.status==="delivered")put({pending:undefined,...(supplement.message===state.current.text.trim()?{text:""}:{})});
      if(supplement?.status==="unknown" && !list.some(active)){
        put({pending:undefined});
      }
      if (confirmed) {
        const withNotes = submittedNotes.current?.requestId === confirmed.requestId;
        if (withNotes) {
          submittedNotes.current?.acknowledge();
          submittedNotes.current = null;
          setScreenshots([]); setSelected(""); setAnnotation("");
        }
        put({pending:undefined,pendingSave:undefined,...(withNotes || confirmed.message===state.current.text.trim()?{text:"",reference:undefined}:{})});
      }
      if (state.current.pending) setNotice(state.current.pendingSave ? (zh ? "保存结果待核对。请读取原操作，勿重复保存。" : "Save unconfirmed. Check the original operation; do not save again.") : zh ? "尚未核对到原请求；请重新读取，不要重复发送。" : "Request not yet confirmed. Read its status; do not resend.");
      else setNotice(supplement?.status==="unknown"?(zh?"未确认补充要求是否送达，文字已保留，未自动重发。":"Delivery unconfirmed. Text retained, not resent."):"");
      for (const row of list) if (row.applied && row.readback==="matched" && !lastApplied.current.has(row.turnId)) {
        lastApplied.current.add(row.turnId);
        const anchor=state.current.target;
        const pinned = state.current.text || state.current.reference || state.current.pending || hasAttachments.current ||
          list.some(active) || (sameWorkObject(currentWorkPage(),anchor) && describeWorkPage().hasLocalChanges);
        if(!pinned && anchor && sameWorkRevision(anchor,row.target) && row.resultRevision && row.resultRevision>(anchor.revision || 0)){
          put({target:{...anchor,revision:row.resultRevision}});
        }
        window.dispatchEvent(new CustomEvent("sapba:work-assistant-applied",{detail:row.target}));
      }
    } catch(error) {
      if(epoch===getSerial.current && session===state.current.sessionId){
        disconnect(error instanceof Response && (error.status===401 || error.status===403));
        setNotice("");
      }
    } finally {
      window.clearTimeout(timeout);
      if(inFlight.current===controller)inFlight.current=null;
      if(epoch===getSerial.current)setReading(false);
    }
  },[apiBase,put,zh,disconnect]);
  useEffect(() => {
    ++life.current;
    try {const s=JSON.parse(sessionStorage.getItem(storeKey)||"null"); if(s && typeof s.sessionId==="string" && s.sessionId) state.current=s;} catch { /* new tab */ }
    try {
      const entries=JSON.parse(sessionStorage.getItem(storeKey+":history") || "[]");
      if(Array.isArray(entries)) setRecent(entries.filter(c=>c && typeof c.sessionId==="string" && Number.isFinite(c.started)));
    } catch { /* history is optional */ }
    put({sessionId:state.current.sessionId || crypto.randomUUID(),autoRequest:undefined});
    setUnread(!!state.current.outage);
    function observePage() {
      const p=currentWorkPage();
      setPageDirty(document.querySelector<HTMLElement>("[data-work-kind]")?.dataset.workDirty==="true");
      setPage(prev=>sameWorkRevision(prev,p) && prev?.section===p.section && prev?.provider===p.provider ? prev : p);
    }
    observePage();
    function open(entry:WorkEntry) {
      opener.current=document.activeElement instanceof HTMLElement ? document.activeElement : null;
      observePage();
      const previous=state.current;
      if (!previous.open) historySession.current="";
      const patch:Partial<Local>={open:true};
      // Opening the drawer never replaces unsent input or an existing task.
      if (entry.prompt && !previous.pending) patch.text=previous.text ? previous.text+"\n"+entry.prompt : entry.prompt;
      if (!previous.target) patch.target=entry.target || currentWorkPage();
      if (entry.context) patch.reference=entry.context;
      else if (entry.target && previous.target && !sameWorkObject(entry.target,previous.target)) patch.reference=entry.target;
      put(patch); if (previous.open) {void read(); input.current?.focus();}
    }
    function external(e:Event){ open((e as CustomEvent<WorkEntry>).detail || {}); }
    function globalClick(e:MouseEvent){
      if (!(e.target as Element)?.closest?.("[data-open-work-assistant]")) return;
      const draft = currentDraftNotes();
      if (draft?.active) draft.exit();
      else if (state.current.open) put({open:false});
      else open({});
    }
    function onVisible(){if (!document.hidden && (state.current.open || state.current.autoRequest)) void read();}
    const observer=new MutationObserver(observePage);
    observer.observe(document.body,{subtree:true,attributes:true,attributeFilter:["data-work-id","data-work-kind","data-work-revision","data-work-dirty","data-work-step"],childList:true});
    window.addEventListener("sapba:work-assistant",external); document.addEventListener("click",globalClick);
    document.addEventListener("visibilitychange",onVisible); window.addEventListener("popstate",observePage);
    return () => {++life.current;++getSerial.current;inFlight.current?.abort();inFlight.current=null;observer.disconnect();window.removeEventListener("sapba:work-assistant",external);document.removeEventListener("click",globalClick);
      document.removeEventListener("visibilitychange",onVisible);window.removeEventListener("popstate",observePage);};
  },[put,read]);
  const visible=local.open && !notes?.active;
  // Release inertness before the first frame in which the annotator can receive focus.
  useLayoutEffect(()=>{
    if (!visible) return;
    const root=document.documentElement, workspace=document.querySelector<HTMLElement>("[data-site-workspace]");
    const launcher=document.querySelector<HTMLElement>("[data-open-work-assistant]");
    const label=launcher?.getAttribute("aria-label");
    root.dataset.workLayout=pane.singlePane ? "single":"split";
    if (workspace && pane.singlePane) workspace.inert=true;
    // A just-finished operation can remove its focused button. Escape must
    // still work then, without swallowing Escape from another editor/dialog.
    const closeUnfocused=(event:KeyboardEvent)=>{
      if (event.key==="Escape" && !event.defaultPrevented && event.target===document.body && !document.querySelector("dialog[open]"))
        put({open:false});
    };
    document.addEventListener("keydown", closeUnfocused);
    launcher?.setAttribute("aria-expanded","true");
    if(label) launcher?.setAttribute("aria-label",zh?"收起工作助手":"Close work assistant");
    return ()=>{
      delete root.dataset.workLayout;
      document.removeEventListener("keydown",closeUnfocused);
      if (workspace && pane.singlePane) workspace.inert=false;
      launcher?.setAttribute("aria-expanded","false");
      if(label) launcher?.setAttribute("aria-label",label);
    };
  },[visible,pane.singlePane,zh,put]);
  useLayoutEffect(()=>{
    if(!visible) return;
    const style=document.documentElement.style;
    style.setProperty("--work-pane",pane.size.width+"px");
    return ()=>{style.removeProperty("--work-pane");};
  },[visible,pane.size.width]);
  const wasOpen=useRef(false);
  useEffect(()=>{
    if (visible) {
      wasOpen.current=true;
      input.current?.focus({preventScroll:true});
      void read();
    } else if (!local.open && wasOpen.current) {
      wasOpen.current=false;
      const entry=opener.current;
      (entry?.isConnected && entry.getClientRects().length ? entry : document.querySelector<HTMLElement>("[data-open-work-assistant]"))?.focus({preventScroll:true});
    }
  },[visible,local.open,read]);
  useLayoutEffect(()=>{
    if (visible && atEnd.current && feed.current) {
      feed.current.scrollTop=feed.current.scrollHeight;
      setAway(false);
    }
  },[visible,turns]);
  useEffect(()=>{
    if((!local.open && !local.autoRequest) || reading || local.outage?.stopped ||
        (!local.outage && !turns.some(active) && !local.pending))return;
    const timer=window.setTimeout(()=>{if(!document.hidden)void read();},local.outage ? retryDelay(local.outage):local.pending ? 5000 : 1800);
    return ()=>window.clearTimeout(timer);
  },[local.open,local.autoRequest,local.pending,turns,read,reading,local.outage]);
  const [screenshots,setScreenshots]=useState<string[]>([]), [imageBusy,setImageBusy]=useState(false);
  const imageSequence=useRef(0);
  const loadImages=async (files:File[])=>{
    if(!files.length || imageBusy)return;
    const n=++imageSequence.current;
    setImageBusy(true);
    try {
      const next:string[]=[];
      for (const file of files) {
        if(!["image/jpeg","image/png"].includes(file.type)) throw Error();
        let blob:Blob=file;
        if(blob.size>1000000){
          const bitmap=await createImageBitmap(file);
          try {
            const canvas=document.createElement("canvas");
            const scale=Math.min(1,2560/Math.max(bitmap.width,bitmap.height));
            for(let ratio=scale;ratio>=scale*.25 && blob.size>1000000;ratio*=.75){
              canvas.width=Math.max(1,Math.round(bitmap.width*ratio));
              canvas.height=Math.max(1,Math.round(bitmap.height*ratio));
              const ctx=canvas.getContext("2d")!;
              ctx.fillStyle="white";ctx.fillRect(0,0,canvas.width,canvas.height);
              ctx.drawImage(bitmap,0,0,canvas.width,canvas.height);
              blob=await new Promise<Blob>((ok,fail)=>canvas.toBlob(b=>b?ok(b):fail(),"image/jpeg",.86));
            }
          } finally {bitmap.close();}
          if(blob.size>1000000)throw Error();
        }
        next.push(await new Promise<string>((ok,fail)=>{
          const reader=new FileReader();
          reader.onload=()=>ok(String(reader.result));reader.onerror=fail;reader.readAsDataURL(blob);
        }));
      }
      if(n===imageSequence.current)setScreenshots(prev=>[...prev,...next]);
    } catch {
      if(n===imageSequence.current)setNotice(t("截图无法读取或压缩，请选择较小的 PNG 或 JPEG。","Cannot read or compress the image. Choose a smaller PNG or JPEG."));
    } finally {if(n===imageSequence.current)setImageBusy(false);}
  };
  const last=turns.at(-1);
  const question=last?.editOutcome==="awaiting_input" && sameWorkRevision(last.target,local.target) ? last : undefined;
  const [includeLocal,setIncludeLocal]=useState(false), [annotation,setAnnotation]=useState(""), [selected,setSelected]=useState("");
  const descriptor=local.open && typeof document!=="undefined" ? describeWorkPage() : undefined;
  useEffect(()=>{setIncludeLocal(false); setSelected(""); setAnnotation("");
    imageSequence.current++;setScreenshots([]);setImageBusy(false);
  },[local.target?.kind,local.target?.id,page?.kind,page?.id]);
  const anchored = !!(selected || annotation || includeLocal || screenshots.length || imageBusy ||
    notes?.items.length || notes?.editing || notes?.active);
  hasAttachments.current=anchored;
  const syncState = (curr:Local, current?:WorkTarget, dirty=false) => {
    const prior=turnsRef.current.findLast(row=>sameWorkObject(row.target,curr.target));
    const unfinished=prior && sameWorkRevision(prior.target,curr.target) && !prior.applied &&
      (prior.resumable || prior.candidate || prior.pendingCandidate ||
       prior.editOutcome==="awaiting_input" || prior.editOutcome==="awaiting_action");
    return draftSync(curr.target,current,dirty,!!(anchored || curr.text || curr.reference || unfinished ||
      curr.pending || curr.autoRequest || posting.current || turnsRef.current.some(active)));
  };
  const sync=syncState(local,page,pageDirty);
  useEffect(()=>{
    if (!local.open || unread || reading || historySession.current!==local.sessionId || sync!=="advance") return;
    const current=currentWorkPage();
    if(syncState(state.current,current,describeWorkPage().hasLocalChanges)==="advance") put({target:current});
  },[sync,local,page,unread,reading,turns,put]);
  const stale = (row:Turn) => [page,local.target].some(anchor=>sameWorkObject(anchor,row.target) &&
    !!row.target?.revision && (!anchor?.revision || anchor.revision>row.target.revision));
  const syncHint = (reason:ReturnType<typeof draftSync>) => {
    if (reason==="behind") return t("页面仍是旧修订，请刷新页面后继续。","Refresh the page to load the latest revision.");
    if (reason==="loading") return t("正在等待页面取得草稿修订。","Waiting for the saved draft revision.");
    if (reason==="dirty") return t("请先核对并保存页面上的修改。","Review and save local edits first.");
    if (reason==="review") return t("修订已变化。请核对保留的内容，再选择处理当前修订。","Revision changed. Review retained input before selecting the current revision.");
    return "";
  };
  const issueLabel=(issue:string)=>{
    const [code,path]=issue.split(":");
    const label:Record<string,string>={outside_scope:t("超出本次范围","Outside scope"),page_scope_unknown:t("请打开需要修改的页面","Open the intended page"),
      unresolved_placeholder:t("缺少必要内容","Required value missing"),runtime_input_in_name:t("请确认是否需要保留样例参数","Confirm whether this sample input belongs here"),
      review_default:t("建议核对默认内容","Consider reviewing the default"),
      keep_value_required:t("此字段要求保持原值","Keep the original value"),
      summary_scope_missing:t("请核对英文说明是否包含中英文名称和中文说明中的范围限制","Check that the English description includes the scope stated in both titles and the Chinese description"),
      question_as_name:t("名称采用问句，可考虑改为描述性名称","Consider a descriptive name instead of a question"),not_addressed:t("尚未核对","Not checked"),
      separate_action_required:t("请在专用入口完成修改","Use the dedicated control"),separate_suggestion_missing:t("尚缺建议","Recommendation missing"),
      requested_value_mismatch:t("未按指定值修改","Requested value not matched"),inspection_only:t("本次仅检查","Inspection only"),
      no_effect:t("未产生所需修改","No effective change")};
    return [label[code] || code,path].filter(Boolean).join(" · ");
  };
  const matchesDraft = (draft: DraftNotes, curr: Local) => {
    const target = curr.target || page;
    return sameWorkObject(target, draft.target) && target?.revision === draft.target.revision &&
      (!curr.reference || sameWorkObject(curr.reference, draft.target) && curr.reference.revision === draft.target.revision);
  };
  const notesError = (draft: DraftNotes, curr: Local) => {
    if (!matchesDraft(draft,curr)) return t("请先将工作对象和引用切换到当前草稿。","Select this draft as the work target and remove unrelated references.");
    if (draft.stale) return t("标注已过期，请重新选择。","Stale annotations. Select the targets again.");
    if (draft.editing) return t("请先保存或取消正在编辑的标注。","Save or cancel the open annotation first.");
    if (!draft.enabled) return t("请先保存页面修改，并等待当前任务结束。","Save page edits and wait for the current task to finish.");
    return "";
  };
  const supplement=async (row:Turn)=>{
    const curr=state.current, message=curr.text.trim();
    if(!row.canSteer || !row.target || posting.current || !message || curr.pending || unread || reading)return;
    const requestId=crypto.randomUUID();
    posting.current=true;
    put({pending:requestId});
    try {
      const response=await fetch(`${apiBase}/api/work-assistant/turns`,{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({sessionId:curr.sessionId,requestId,message,context:row.target,target:row.target,steerTurnId:row.turnId})});
      if(curr.sessionId!==state.current.sessionId)return;
      if(response.status>=400 && response.status<500){
        put({pending:undefined});setNotice(t("本轮已无法追加，文字已保留。","Cannot add to this turn; text retained."));return;
      }
      if(!response.ok)throw Error();
      await read("afterPost");
    }catch{
      if(curr.sessionId!==state.current.sessionId)return;
      disconnect();setNotice(t("补充内容送达状态待核对，未重复发送。","Delivery unknown. Check status; no resend."));
    }finally{posting.current=false;}
  };
  const send=async (source?:Turn,resume=false)=>{
    const curr=state.current;
    const draft = !source ? currentDraftNotes() : undefined;
    if (draft?.active || (!source && notes?.items.length && !draft)) return;
    const withNotes = draft && (draft.items.length || draft.editing);
    if (withNotes && notesError(draft,curr)) { setNotice(notesError(draft,curr)); return; }
    const recheck=source?.editOutcome==="awaiting_action" && !resume;
    const msg=recheck?t("确认技术 ID 后核对并保存剩余修改","Recheck and save changes after ID confirmation"):
      resume?t("继续原任务","Continue the original task"):source?.canSaveIncomplete?t("存为待完善草稿","Save unfinished draft"):source ? (zh?"保存这次已验证的候选修订":"Save this validated candidate revision") :
      [curr.text.trim(), ...(draft?.items || []).map(n => n.label+" ("+n.path+") · "+n.comment)].filter(Boolean).join("\n");
    if (imageBusy || !msg || curr.pending || unread || reading || posting.current || turnsRef.current.some(active))return;
    const current=currentWorkPage();
    const guard=describeWorkPage();
    const reason=syncState(curr,current,guard.hasLocalChanges);
    if (!source && syncHint(reason)) {setNotice(syncHint(reason));return;}
    if (source && !recheck && stale(source)) {setNotice(syncHint("review")); return;}
    const context=curr.reference || current, target=recheck ? current : source?.target || (reason==="advance" ? current : curr.target) || context;
    if(recheck && !sameWorkObject(source?.target,target))return;
    if(source && sameWorkObject(source.target,current) && ((!recheck && !sameWorkRevision(source.target,current)) || guard.hasLocalChanges)){
      setNotice(t("页面有未保存的输入，请先核对。","Check unsaved edits before saving."));
      return;
    }
    const requestId=(source?.autoApply || source?.canSaveIncomplete) && !resume ? "save:"+source.turnId : crypto.randomUUID(), epoch=life.current;
    const pageContext=!source && sameWorkObject(context,currentWorkPage()) ? describeWorkPage(includeLocal,annotation,selected) : undefined;
    const replyToTurnId=!source ? question?.turnId : undefined;
    setIncludeLocal(false);
    if (withNotes) submittedNotes.current = {requestId, acknowledge:draft.acknowledge};
    atEnd.current=true;
    posting.current=true;put({pending:requestId,pendingSave:source && !resume ? source.turnId : undefined,target,autoRequest:!source || resume ? requestId : undefined}); setNotice(t("正在提交…","Submitting…"));
    try {
      const res=await fetch(`${apiBase}/api/work-assistant/turns`,{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({sessionId:curr.sessionId,requestId,message:msg,context,target,pageContext:source && !resume && sameWorkObject(target,currentWorkPage()) ? guard : pageContext,
          ...(!source || resume ? {savePolicy:"auto",pageGuard:true}:{}),replyToTurnId,screenshot:!source && screenshots.length===1?screenshots[0]:undefined,screenshots:!source && screenshots.length>1?screenshots:undefined,...(source?(resume?{resumeTurnId:source.turnId}:{applyTurnId:source.turnId,saveIncomplete:source.canSaveIncomplete || undefined,expectedCandidateDigest:source.candidate?.digest ?? source.pendingCandidate?.digest}):{})})});
      if (epoch !== life.current)return;
      if (!res.ok && res.status >=400 && res.status<500) {
        submittedNotes.current = null;
        const err=await res.json().catch(()=>null);
        put({pending:undefined,pendingSave:undefined,autoRequest:undefined});setNotice(t("请求未受理：","Request not accepted: ")+(err?.detail?.code || err?.detail?.message || (typeof err?.detail==="string"?err.detail:res.status))); return;
      }
      if (!res.ok)throw new Error();
      if(!source){
        submittedNotes.current?.acknowledge(); submittedNotes.current=null;
        setScreenshots([]);setAnnotation("");setSelected("");put({text:"",reference:undefined});
      }
      await read("afterPost");
    } catch {
      if(epoch!==life.current)return;
      disconnect(); setNotice(state.current.pendingSave
        ? t("保存结果待核对。请读取原操作，勿重复保存。","Save unconfirmed. Check the original operation; do not save again.")
        : t("发送结果未知。仅重新读取原请求，不会重发。","Submission unconfirmed. Read the original request; it will not be resent."));
    } finally {posting.current=false;}
  };
  // Only a send from this tab can prompt an automatic commit. History reads,
  // restored manual candidates and an unknown POST result never grant permission.
  useEffect(()=>{
    if(!local.autoRequest || local.pending || unread || reading || !last ||
        last.requestId!==local.autoRequest || active(last))return;
    if(!last.autoApply || !last.candidate?.digest || last.applied || !last.target ||
        last.status!=="completed" || last.editOutcome!=="candidate_ready"){
      put({autoRequest:undefined});
      return;
    }
    const timer=window.setTimeout(()=>{
      if(state.current.autoRequest!==last.requestId || state.current.pending || posting.current)return;
      const current=currentWorkPage();
      put({autoRequest:undefined});
      if(!sameWorkObject(last.target,current) || !current.revision ||
          current.revision!==last.target?.revision || describeWorkPage().hasLocalChanges){
        setNotice(t("页面有未保存的修改或对象已变化，已暂停保存。","Save paused: unsaved edits or a different draft."));
        return;
      }
      void send(last);
    },0);
    return ()=>window.clearTimeout(timer);
  },[last,local.autoRequest,local.pending,reading,unread]);
  const sourceRead=async(row:Turn,i:number)=>{
    const key=row.turnId+":"+i;
    try {
      const res=await fetch(`${apiBase}/api/work-assistant/sessions/${encodeURIComponent(state.current.sessionId)}/turns/${encodeURIComponent(row.turnId)}/sources/${i}`,{cache:"no-store"});
      if(!res.ok)throw new Error();const value=await res.json();
      if(value.ref!==row.references?.[i]?.ref || typeof value.text!=="string")throw new Error();
      setSources(all=>({...all,[key]:value.text || t("无已保存摘录","No saved excerpt")}));
    }catch{setSources(all=>({...all,[key]:t("这项依据暂时无法读取。","This source is unavailable.")}));}
  };
  const cancel=async(row:Turn)=>{
    if(cancelling || !active(row))return;
    put({autoRequest:undefined});
    setCancelling(row.turnId);
    try{const res=await fetch(`${apiBase}/api/work-assistant/sessions/${encodeURIComponent(state.current.sessionId)}/turns/${encodeURIComponent(row.turnId)}/cancel`,{method:"POST"});
      if(!res.ok)throw res;await read("afterPost");
    }catch(error){disconnect(error instanceof Response && [401,403].includes(error.status));setNotice(t("停止结果尚未确认，请重新读取原任务。","Stop unconfirmed; read the original turn."));}
    finally{setCancelling(undefined);}
  };
  const display = (v?:WorkTarget) => v ? `${v.id}${v.revision? t(" · 修订 "," · rev. ")+v.revision:""}` : "—";
  // A page-guarded save is a separate turn. Link only to the actual domain receipt.
  const receipts=new Map<string,Turn>();
  for(const turn of turns) if((turn.applied || active(turn)) && turn.sourceTurnId)receipts.set(turn.sourceTurnId,turn);
  const status = (row:Turn) => {
    const receipt=receipts.get(row.turnId) || row;
    if(local.pendingSave===row.turnId)return unread ? t("保存结果待核对","Save unconfirmed") : t("正在核对保存结果","Checking save status");
    if(receipt.applied)return receipt.readback!=="matched" ?
      t("已收到回执，内容待核对","Receipt received · verify content") : receipt.savedIncomplete?t("已保存，仍需完善","Saved · incomplete"):t("已保存","Saved");
    if(row.editOutcome==="awaiting_action")return turns.some(x=>x.sourceTurnId===row.turnId && x.identityConfirmed) ?
      t("已核对技术 ID","ID verified") : t("等待确认技术 ID","Awaiting ID confirmation");
    if(row.editOutcome==="verification_incomplete" && !active(row))return t("未完成","Incomplete");
    if(row.editOutcome==="unchanged")return t("本轮未修改","No changes this turn");
    if(row.editOutcome==="inspected")return t("已检查，未修改","Reviewed · no edits");
    if(row.editOutcome==="awaiting_input")return t("等待用户确认","Waiting for your answer");
    if(row.editOutcome==="unresolved")return t("未完成","Unresolved");
    if(row.candidate)return row.progressEvents ? t("修改已验证，尚未保存","Verified · not saved") : t("修改已验证，待保存","Verified · awaiting save");
    return ({queued:t("排队中","Queued"),running:t("正在处理","Working"),completed:t("已结束","Completed"),failed:t("失败","Failed"),interrupted:t("已中断","Interrupted"),cancelled:t("已取消","Cancelled")}[row.status] ?? row.status);
  };
  const stage=(raw:string)=>({reviewing:t("正在核对需求","Reviewing coverage"),editing:t("正在修改","Editing"),working:t("正在调查","Investigating"),reading_context:t("正在读取本轮材料","Reading turn context"),saving_revision:t("正在保存修订","Saving revision"),
    checking_default:t("核对当前默认运行环境","Checking the current default runtime"),browser_cleanup:t("清理隔离浏览器","Cleaning up the test browser"),
    preparing_candidate:t("正在准备候选修改","Preparing candidate"),validating:t("正在验证","Validating"),queued:t("等待执行","Queued")}[raw] || (raw.startsWith("reading:")?t("正在调查：","Investigating: ")+raw.slice(8):raw));
  const busy=!!local.pending || turns.some(active);
  const pendingNotes = !!notes && (!!notes.items.length || notes.editing);
  const noteHint = notes && notesError(notes, local);
  const supplementTarget=turns.find(row=>active(row) && row.canSteer && row.target);
  const canAdd=!!supplementTarget && !pendingNotes && !screenshots.length && !annotation && !selected && !local.reference && !includeLocal && !local.pending;
  const issueReason=(code?:string)=>code==="work_official_source_not_verified" ? t("尚未取得所要求的官方正文。","Required official source not verified.")
    : code==="work_target_revision_changed" ? t("修订已变化，请刷新对应页面并重新核对。","Revision changed. Refresh the affected page and review again.")
    : code==="work_edit_account_changed" ? t("原账号或服务站点已变化，请确认账号并重新处理原要求。","The original account or service site changed. Check the account and reprocess the request.")
    : code==="work_candidate_target_changed" ? t("原任务绑定的草稿或修订已变化，请重新核对。","The original draft or revision has changed. Review the request again.")
    : code==="work_tool_invalid_arguments" ? t("模型提交的参数格式不符合要求，请核对标出的字段。","Invalid tool arguments. Review the indicated field.")
    : code==="work_proposal_unavailable" ? t("当时还没有可读取的候选。","No candidate was available at that point.")
    : code==="work_user_request_unread" ? t("尚未读完本次要求。","Request not read in full.")
    : code==="work_supplement_scope_review" ? t("补充要求尚未完成核对，候选未保存。","Additional scope not yet verified. Candidate not saved.")
    : code==="work_supplement_unconfirmed" ? t("尚未确认补充指令是否送达。","Additional instructions not confirmed.")
    : code==="official_document_unavailable" ? t("该次未能读取资料。","The source could not be read on that attempt.")
    : code==="work_capability_kind_required" ? t("旧版工具未指定要查询的目录。","The earlier lookup did not specify a catalog.")
    : code==="work_search_not_observed" ? t("未收到原生检索回执。","No native search receipt.")
    : code==="work_search_no_traceable_sources" ? t("未取得可追溯的来源。","No traceable source returned.")
    : code==="work_search_not_verified" ? t("该环境的隔离检索尚待验证。","Isolated search not verified for this environment.")
    : code==="official_document_empty_body" ? t("未取得有效正文。","No readable body.")
    : code==="official_document_timeout" ? t("读取超时。","Read timed out.")
    : code==="official_document_connection_failed" ? t("资料站点连接失败。","Source connection failed.")
    : code==="official_document_denied" ? t("资料站点拒绝访问。","Source denied access.")
    : code==="official_document_not_text" ? t("正文格式不支持。","Unsupported body format.")
    : code==="work_search_public_concepts_only" ? t("仅允许通用公开检索词。","Use generic public concepts only.")
    : code==="work_assistant_check_requirement_conflict" ? t("临时检查与指定值或保留要求冲突，请纠正检查。","Correct the test conflicting with a required or retained value.")
    : code==="work_assistant_separate_control" ? t("该字段需在专用入口操作，助手只能提供建议。","Use the dedicated control. The assistant can only suggest a value.")
    : code==="work_assistant_identity_pending" ? t("尚未确认所建议的技术 ID，请先在草稿中核对。","Confirm the proposed ID in the draft first.")
    : code==="work_assistant_revision_conflict" ? t("草稿还有其他变化，请重新核对修订。","The draft has other changes. Review the latest revision.")
    : code==="work_assistant_empty_edit" ? t("未提供修改或核对结果。请指明保留的字段或建议值。","No change or review supplied. Specify retained fields or suggestions.")
    : code==="work_assistant_suggestion_invalid" ? t("建议值的格式或分类不符合要求，请核对。","Check the format or category of the suggestion.")
    : code==="work_assistant_suggestion_conflict" ? t("建议值与要求或其他建议冲突，请确认。","The suggestions conflict with each other or the requested value.")
    : code==="work_repeated_step_without_progress" ? t("先前操作被判为重复，已停止。请核对记录。","An earlier operation was stopped as repetitive. Check the record.")
    : code==="work_goal_incomplete" ? t("仍有未满足的要求，未保存。","Requirements remain unmet. Nothing saved.")
    : code==="work_project_test_failed" ? t("隔离测试未通过，请核对输出和退出码。","Isolated test failed. Check the output and exit code.")
    : code==="work_project_command_failed" ? t("工程命令执行失败，请核对输出。","Project command failed. Check the output.")
    : code==="work_static_check_failed" ? t("文件检查未通过。","File validation failed.")
    : code && /resource_limit|edit_budget|too_large|output_limit/.test(code) ? t("资源容量不足，请分段处理。","Resource capacity exceeded. Split the work into smaller parts.")
    : code==="work_assistant_provider_native_disabled" ? t("当前 SDK 的原生工作助手尚未启用。","Native assistant not enabled for this SDK.")
    : code==="work_unsaved_local_changes" ? t("请先核对未保存的页面输入。","Review your unsaved changes first.")
    : code==="work_isolation_root_read_required"
    ? t("本机隔离器要求读取工作区外的文件，已阻止运行命令。仍可检查文件、修改候选及核对语法。","The local sandbox requires broader file access. No command ran. File inspection, candidate edits and syntax checks remain available.")
    : code==="work_assistant_rule_timeout"
    ? t("这一项规则运行达到 30 秒上限。请检查这项规则或测试输入的耗时，不必原样重交。","This rule reached its 30-second limit. Investigate the rule or its test input rather than resubmitting unchanged.")
    : code==="work_assistant_task_budget_exhausted"
    ? t("原任务的时间已用完。提案和已核对项已保留；请针对未完成项调整方案后另开任务。","The original task budget is exhausted. The proposal and progress are retained. Address the remaining checks in a new task.")
    : code==="work_assistant_original_checks_required"
    ? t("缺少必要检查。调整临时测试时需说明原因并重新验证。","Required checks are missing. Explain and revalidate changes to temporary tests.")
    : code==="work_assistant_candidate_check_failed"
    ? t("检查结果与预期不符，请核对下方的预期值和实际值。","A check did not match. Compare the expected and actual values below.")
    : code?.startsWith("work_isolation_browser_")
    ? t("隔离环境未能启动并验证真实浏览器，浏览器脚本没有执行。","A real browser could not be verified inside the isolated environment. The browser script did not run.")
    : code?.includes("cleanup_unconfirmed")
    ? t("隔离任务的清理尚未确认，不能把本次执行计为通过。","Isolated task cleanup was not confirmed. This execution is not a pass.")
    : code==="agent_harness_sandbox_preflight_failed" || code?.startsWith("work_isolation_preflight_")
    ? t("未能证明命令与主机和网络隔离，本次没有执行测试。","Host and network isolation could not be verified. No test ran.") : code;
  const other=!!(page && local.target && !sameWorkObject(local.target,page));
  const labelFor=(v?:WorkTarget)=>v?.kind==="agent"?t("Agent 草稿","Agent draft"):
    v?.kind==="workflow"?t("工作流草稿","Workflow draft"):v?.kind==="run"?t("查询结果","Query results"):t("业务页面","Business page");
  const heading=visible && !other && typeof document!=="undefined"
    ? document.querySelector<HTMLElement>("[data-work-name]")?.dataset.workName || document.querySelector("main h1")?.textContent?.trim() : "";
  const title=heading || labelFor(local.target || page);
  // Index only conversations opened in this tab. Messages and receipts always come from the session GET.
  const switchBlocked=busy || reading || !!local.autoRequest || !!local.text || pendingNotes || !!local.reference ||
    !!selected || !!annotation || !!screenshots.length || imageBusy || includeLocal;
  const switchSession=(next?:Conversation)=>{
    if (switchBlocked || posting.current) return;
    const entry={sessionId:local.sessionId,target:local.target,started:Date.now()};
    const history=recent.filter(c=>c.sessionId!==next?.sessionId && c.sessionId!==local.sessionId);
    if(turns.length || unread) history.unshift(entry);
    setRecent(history);
    try { sessionStorage.setItem(storeKey+":history",JSON.stringify(history)); } catch { /* tab memory only */ }
    ++getSerial.current;
    atEnd.current=true;
    historySession.current="";
    turnsRef.current=[]; setTurns([]); setNotice("");setUnread(false);setSources({});
    if(menu.current) menu.current.open=false;
    put({sessionId:next?.sessionId || crypto.randomUUID(),target:next?.target || currentWorkPage(),reference:undefined,outage:undefined,lastSeen:undefined,autoRequest:undefined});
    void read();input.current?.focus({preventScroll:true});
  };
  const progress=(row:Turn)=>{
    const phase=({web:t("正在检索公开资料","Researching public sources"),waiting:t("等待回复","Waiting for response"),
      tool:t("正在使用工具","Using tools"),reply:t("已收到回复","Reply received")} as Record<string,string>)[row.nativePhase || ""];
    const current=row.progress && !row.progress.startsWith("reading:") && stage(row.progress);
    return (current && current!==row.progress ? current : phase || status(row)) +
      (row.verification?.phase==="checking" ? ` · ${row.verification.completed}/${row.verification.total}` : "");
  };
  const reason=(code?:string)=>{
    const explanation=issueReason(code);
    return explanation!==code ? explanation : t("未能完成这一步，请展开“更多”查看原因。","This step did not complete. Open More for details.");
  };
  return <aside ref={pane.ref} id="work-assistant" hidden={!visible} className="work-assistant-panel" aria-labelledby="work-assistant-title"
    onKeyDown={event=>{
      if(event.key!=="Escape" || event.defaultPrevented || event.nativeEvent.isComposing || event.target instanceof HTMLSelectElement)return;
      event.stopPropagation();
      if(menu.current?.open){menu.current.open=false;menu.current.querySelector("summary")?.focus();}
      else put({open:false});
    }}>
    <AssistantResize control={pane} locale={locale}/>
    <header>
      <div><h2 id="work-assistant-title">{t("工作助手","Work assistant")}</h2>
        <small title={title}>{title}</small></div>
      <details ref={menu} className="work-history">
        <summary aria-label={t("对话菜单","Conversation menu")}>•••</summary>
        <nav aria-label={t("当前标签页中的会话","Conversations in this tab")}>
          <button type="button" disabled={switchBlocked} onClick={()=>switchSession()}>{t("新对话","New chat")}</button>
          {switchBlocked && <small>{t("本轮结束并处理待发送内容后可切换对话。","Finish this turn and handle unsent content before switching.")}</small>}
          {!!recent.length && <b>{t("本标签页的历史会话","Recent chats in this tab")}</b>}
          {recent.map(c=><button type="button" key={c.sessionId} disabled={switchBlocked} onClick={()=>switchSession(c)}>{labelFor(c.target)} · {new Date(c.started).toLocaleString(locale)}</button>)}
          <small>{t("当前页面：","Page: ")}{display(page)}</small>
          <small>{t("工作对象：","Target: ")}{display(local.target || page)}</small>
        </nav>
      </details>
      <button type="button" onClick={()=>put({open:false})}>{pane.singlePane?t("返回页面","Back to page"):t("收起","Close")}</button>
    </header>
    <div className="work-assistant-body" ref={feed} onScroll={event=>{
      const el=event.currentTarget;
      atEnd.current=el.scrollHeight-el.scrollTop-el.clientHeight<40;
      setAway(!atEnd.current);
    }}>
      {!turns.length && !unread && <p className="work-welcome">{reading?t("正在读取对话…","Loading conversation…"):t("可以问我当前页面的问题，或告诉我想改什么。","Ask about this page or tell me what to change.")}</p>}
      {turns.map((row,index)=>{
        if(row.sourceTurnId && row.sourceTurnId!==row.turnId && receipts.get(row.sourceTurnId)===row && turns.some(src=>src.turnId===row.sourceTurnId))return null;
        const receipt=receipts.get(row.turnId) || row;
        const running=active(receipt);
        const saved=receipt.status==="completed" && receipt.applied && receipt.readback==="matched" && !!receipt.resultRevision;
        const natural=row.status==="completed" && !row.candidate && !row.applied && !row.pendingCandidate &&
          (!row.editOutcome || row.editOutcome==="inspected" || row.editOutcome==="awaiting_input");
        const blocker=row.lastIssue && (row.lastIssue.unresolved || ["failed","interrupted"].includes(row.status)) ? row.lastIssue : null;
        const changed=row.coverage?.items.filter(f=>f.status==="changed" && !f.suggested) || [];
        const summary=changed.map(f=>{
          const label=(zh?f.zh:f.en) || f.path;
          const value=f.after==null ? "":fieldText(f.after);
          return changed.length<=3 && value && value.length<=42 && !value.endsWith("…") ?
            label+t("改为「",": ")+value+t("」",""):label;
        });
        const compact=saved && !!row.progressEvents?.length && !receipt.savedIncomplete;
        const changeCount=changed.length || (Array.isArray(row.candidate?.changes)?row.candidate.changes.length:0);
        const remaining=receipt.remainingIssues || row.remainingIssues;
        return <article key={row.turnId} className="work-assistant-turn">
        <p className="work-question">{row.message}</p>
        {row.supplements?.map(entry=><p key={entry.requestId}>{entry.status==="delivered"?t("已追加","Added"):t("追加待核对","Delivery unconfirmed")} · {entry.message}</p>)}
        <div className="work-result" role="status">
          {running ? !receipt.progressEvents?.length && <span className="work-progress">{progress(receipt)}</span> : receipt.applied ?
            compact ? <strong className="work-saved">{changeCount ?
              t("已保存 "+changeCount+" 项修改","Saved "+changeCount+(changeCount===1?" change":" changes")):t("草稿已保存","Draft saved")}
              {t(" · 草稿修订 "," · Draft revision ")}{receipt.resultRevision}{t("，未发布",", not published")}</strong> :
            saved ? <strong>{receipt.savedIncomplete?t("待完善草稿已保存，仍有未解决事项。","Unfinished draft saved. Open items remain."):t("已保存修订，尚未发布。","Revision saved, not published.")}{receipt.resultRevision!=null && <> · {t("修订","Revision")} {receipt.resultRevision}</>}</strong> :
            <strong>{receipt.readback==="mismatch" ? t("已收到保存回执，但读回内容不同，请核对修订。","A receipt was received but fields differ. Review this revision.") : t("已收到保存回执，内容仍待核对。","Receipt received. Saved content not yet verified.")}</strong> :
            row.status!=="completed" || row.editOutcome || row.candidate ? <strong>{status(row)}</strong> : null}
        </div>
        {saved && !!summary.length && <p>{!compact && t("已修改：","Changed: ")}{summary.slice(0,3).join(t("；","; "))}
          {summary.length>3 && t(" 等"," and more")}</p>}
        {running && <WorkProgress row={row} save={receipt} running offline={unread} zh={zh}/>}
        {active(row) && <button type="button" disabled={!!cancelling} onClick={()=>void cancel(row)}>{t("停止本轮","Stop this turn")}</button>}
        {row.imageStatus==="unsupported" && <p role="status">{t("本轮模型未读取截图，使用页面结构和标注。","Image input unavailable; only page structure and notes were provided.")}</p>}
        {row.editOutcome==="unchanged" && !row.identityConfirmed && <p>
          <strong>{t("未创建新修订。","No revision was created.")}</strong>
          {row.verification?.total===0 && t(" 本轮最终方案没有逐项测试。"," No individual assertions ran for the final proposal.")}
          {(row.usage?.toolStats?.prepare?.errors || row.firstIssue?.tool==="prepare") ?
            t(" 此前修改尝试未通过，保留原值是助手建议。"," An earlier attempt failed. Keeping the current values is advice only.") : null}
        </p>}
        {row.editOutcome==="verification_incomplete" && !active(row) && !receipt.applied && <strong>{t("验证未完成，草稿未修改。","Verification incomplete. The draft was not changed.")}</strong>}

        {!running && (natural ? <SafeMarkdown text={row.answer || row.assistantResponse || ""} locale={locale}/> :
          row.assistantResponse || row.candidate || row.status==="failed" || row.status==="interrupted" || row.editOutcome==="verification_incomplete" || row.editOutcome==="unresolved" ?
          <>
            {row.answer && row.assistantResponse && row.answer!==row.assistantResponse && row.status==="completed" && !row.candidate && !receipt.applied && <p>{row.answer}</p>}
            {(row.assistantResponse || row.answer) && <details open={row.editOutcome==="unchanged" || undefined}><summary>{t("助手分析与建议（非操作回执）","Assistant analysis and advice · not a receipt")}</summary>
              <SafeMarkdown text={row.assistantResponse || row.answer || ""} locale={locale}/></details>}
          </> : row.answer && <SafeMarkdown text={row.answer} locale={locale}/>)}
        {row.repeatBlocker ? <p role="alert">{row.repeatBlocker.stage==="editing" ? t("同一修改连续两次失败，内容和错误都未改变。请调整修改内容。","The same edit failed twice with the same error. Revise the edit.") : t("相同内容和检查连续两次失败，请根据下方原因调整后再验证。","The same verification failed twice on unchanged content. Address the cause below before checking again.")}</p> : row.error && <p role="alert">{feedbackContextFailureText(row.error,locale,row.contextDiagnostic) || reason(row.error)}</p>}
        {blocker && blocker.error!==row.error && <p role="alert">{reason(blocker.error)}</p>}
        {row.verification && row.verification.total>0 && !active(row) && row.verification.completed<row.verification.total &&
          <p>{t("已完成检查：","Checks completed: ")}{row.verification.completed}/{row.verification.total}</p>}
        {row.progress==="waiting_for_default" && <p role="status">{t("当前默认运行环境不可用，已保留工作现场。修正设置后可继续。","The current default is unavailable. Your checkpoint is retained; correct the settings to continue.")}</p>}
        {row.revisionConflict && <p>{row.revisionConflict.role==="reference"?t("引用对象","Reference"):t("工作对象","Work target")} · {row.revisionConflict.requested} → {row.revisionConflict.actual}</p>}
        {row.resumable && !turns.slice(index+1).some(x=>x.resumeTurnId===row.turnId || sameWorkObject(x.target,row.target)) && <button type="button" disabled={busy || unread || stale(row)} onClick={()=>void send(row,true)}>{t("从检查点继续","Continue from checkpoint")}</button>}
        {row.message && !row.applied && !receipts.has(row.turnId) && sameWorkObject(row.target,page) &&
          (row.editIssue || row.revisionConflict || (stale(row) && (row.candidate || row.resumable))) &&
          <button type="button" disabled={busy || unread || !!local.text || anchored || !!local.reference || pageDirty || !page?.revision || sync==="behind"}
            onClick={()=>{put({target:page,text:row.message});setNotice("");input.current?.focus();}}>{t("重新处理（先核对原要求）","Review original request again")}</button>}
        {row.followUps?.includes("technical_outputs_only") && <p>{t("后续待办：原修订只定义了技术状态，需核对业务结果输出。","Follow-up: the original revision defines only technical status fields. Check its business output.")}</p>}
        {row.recommendations && Object.entries(row.recommendations).map(([path,value])=>
          <p key={path}>{path.endsWith("/slug")?t("技术 ID 建议","Suggested technical ID"):t("目录归类建议","Suggested catalog group")}：{value} · {t("未写入","Not applied")}</p>)}
        {row.identityConfirmed && <p>{t("已核对技术 ID：","Verified ID: ")}{row.identityConfirmed}</p>}
        {row.coverage?.items.filter(item=>item.suggested && !row.recommendations?.[item.path]).map(item=>
          <p key={item.path}>{zh?item.zh:item.en} · {t("建议值：","Suggested: ")}<strong>{item.suggested}</strong> · {t("未写入","Not applied")}</p>)}
        {row.coverage && (row.coverage.items.length>0 || !!row.coverage.advice?.length) && <details className="work-goal" aria-label={t("需求核对","Requirements")}>
          <summary>{t("查看字段与改动","Review fields and changes")}</summary>
          <ul>{row.coverage.items.map(item=><li key={item.path}>
            <b>{(zh ? item.zh : item.en) || item.path}</b>
            <span>{({changed:saved ? t("已修改","Changed") : t("候选已修改","Changed in candidate"),retained:row.framework || item.reason ? t("建议保留原值","Keep current value (suggested)") : t("尚未修改","Not changed"),untouched:t("尚未修改","Not changed"),needs_correction:t("需要纠正","Needs correction"),separate:item.suggested && !item.required ? t("建议单独处理","Recommendation") : t("需单独操作","Separate action"),recommend:t("建议调整","Change suggested"),needs_confirmation:t("待确认","Needs confirmation"),blocked:t("无法完成","Blocked")})[item.status]}</span>
            {item.after!=null && <Comparison before={item.before} after={item.after} zh={zh}/>}
            {item.suggested ? <p>{t("建议值：","Suggested: ")}<b>{item.suggested}</b>
              <small>{t("本轮未修改，原值：","Unchanged this turn: ")}{item.current}
              {item.path==="/manifest/slug" && t("。可用性需在专用入口核对。",". Check availability in the dedicated control.")}</small>
            </p> : item.reason && <p>{item.reason}</p>}
            {item.status==="separate" && row.target?.kind==="agent" && <a onClick={event=>{
              const control=sameWorkObject(page,row.target) && document.getElementById(event.currentTarget.hash.slice(1));
              if(!control && describeWorkPage().hasLocalChanges){
                event.preventDefault();setNotice(t("请先处理当前页未保存的输入。","Review unsaved input before leaving."));return;
              }
              put({open:false});
              if(control){
                event.preventDefault();
                requestAnimationFrame(()=>{
                  control.scrollIntoView({block:"center"});
                  control.querySelector<HTMLElement>("input:enabled,select:enabled,button:enabled")?.focus();
                });
              }
            }} href={`/${locale}/agent-management/?draft=${encodeURIComponent(row.target.id)}&step=purpose#${item.path.endsWith("slug")?"draft-technical-identity":"draft-catalog"}`}>{t("前往原入口","Open control")}</a>}
          </li>)}</ul>
          {row.coverage.advice?.map(note=><small key={note}>{t("建议：","Suggestion: ")}{issueLabel(note)}</small>)}
        </details>}
          {row.coverage?.issues.map(issue=>{
            const [code,path]=issue.split(":");
            const field=row.coverage?.items.find(x=>x.path===path);
            const label=zh?field?.zh:field?.en;
            return <p key={issue}>{label ? label+" · "+issueLabel(code) : issueLabel(issue)}</p>;
          })}
        {row.status==="completed" && row.editOutcome==="awaiting_action" && row.pendingCandidate?.digest &&
          !turns.some(other=>other.sourceTurnId===row.turnId && other.identityConfirmed) &&
          <button type="button" disabled={busy || unread || !sameWorkObject(row.target,page)} onClick={()=>void send(row)}>
            {t("已确认技术 ID，重新核对并保存","ID confirmed · recheck and save")}</button>}
        {row.pendingCandidate && !receipt.applied && !row.candidate && <details><summary>{row.canSaveIncomplete?t("待完善候选 · 查看修改","Unfinished draft · view changes"):t("保留的候选 · 尚不可保存","Retained candidate · not ready to save")}</summary><pre>{detailText(row.pendingCandidate.changes)}</pre></details>}
        {row.canSaveIncomplete && row.pendingCandidate && !receipts.has(row.turnId) && row.status==="completed" &&
          <div><p>{t("本次要求未完成。保存进度不代表已通过验证。","This request is incomplete. Saving progress does not validate it.")}</p>
          <button type="button" disabled={busy || unread || stale(row) || !sameWorkObject(row.target,page)} onClick={()=>void send(row)}>{t("存为待完善草稿","Save unfinished draft")}</button></div>}
        {row.engineeringCandidate && <details><summary>{t("工程候选待独立审核，尚未上线。","Engineering changes await independent review; not deployed.")}</summary>
          <code>{row.engineeringCandidate.id}</code><ul>{row.engineeringCandidate.paths?.map(p=><li key={p}><code>{p}</code></li>)}</ul>
          <p>{row.engineeringCandidate.test ? row.engineeringCandidate.test.runner+" · exit "+row.engineeringCandidate.test.exit_code : t("此版本还没有关联测试结果。","No test result for this version.")}</p></details>}
        {row.references?.length ? <details><summary>{t("依据与出处","Sources")} ({row.references.length})</summary><ul>{row.references.map((ref,i)=><li key={i}>{ref.readStatus && <small>{ref.readStatus==="body"?t("已取得正文","Body received"):ref.readStatus==="opened"?t("已打开，正文未核实","Opened · unverified"):t("搜索命中","Search hit")} · </small>}{secureLink(ref.url,false,locale) ? <a href={secureLink(ref.url,false,locale)} target="_blank" rel="noopener noreferrer">{ref.label || ref.ref}</a> : <button type="button" onClick={()=>void sourceRead(row,i)}>{ref.label || ref.ref}</button>}{sources[row.turnId+":"+i] && <pre>{sources[row.turnId+":"+i]}</pre>}</li>)}</ul></details>:null}
        {row.candidate && <div>
          {!row.applied && !receipts.has(row.turnId) && <p>{t("草稿可保存，尚未发布。","Ready to save as a draft, not published.")}</p>}
          {!row.progressEvents && !receipt.applied && row.candidate.summary!==row.answer && <p>{row.candidate.summary}</p>}
          {(!!row.candidate.validation || !!row.candidate.summary || (Array.isArray(row.candidate.changes) && row.candidate.changes.length>0)) &&
          <details><summary>{t("查看差异与验证","View changes and checks")}</summary>
            {row.progressEvents && row.candidate.summary!==row.answer && row.candidate.summary!==row.assistantResponse && <p>{row.candidate.summary}</p>}
            {Array.isArray(row.candidate.changes) && row.candidate.changes.length>0 && <><h4>{t("修改差异","Changes")}</h4><Values value={row.candidate.changes} zh={zh}/></>}
            {!!row.candidate.validation && <><h4>{t("离线验证","Offline checks")}</h4><Values value={row.candidate.validation} zh={zh}/></>}
          </details>}
          {!row.applied && !receipts.has(row.turnId) && !local.pendingSave && row.status==="completed" && <button type="button" disabled={busy || unread || stale(row)} onClick={()=>void send(row)}>{t("保存修订","Save revision")}</button>}</div>}
        {remaining?.length ? <details><summary>{t("待完善事项","Outstanding items")}</summary><ul>{remaining.map((item,i)=><li key={i}>{item.startsWith("unmapped_input:")?t("尚未核对条件是否生效：","Filter not verified: ")+item.split(":")[1]:item}</li>)}</ul></details>:null}
        {row.runId ? <a href={secureLink("/"+locale+"/run/?run="+encodeURIComponent(row.runId),true,locale)}>{t("查看原执行记录","View original run")} · {row.runStatus || t('已受理','Accepted')}</a> : acceptedHandoff(local.sessionId,row.turnId) ?
          <p>{t("原页面已取得运行编号，助手关联尚待核对；不要再次执行。","The original form received a run ID; its link is not confirmed. Do not run it again.")} <a href={secureLink("/"+locale+"/run/?run="+encodeURIComponent(acceptedHandoff(local.sessionId,row.turnId)!),true,locale)}>{t("查看原运行","View original run")}</a></p> :
          (receipt.actions || row.actions)?.map((action,i)=>secureLink(action.url,true,locale) && <a key={i} href={secureLink(action.url,true,locale)} onClick={()=>{pinHandoff(state.current.sessionId,row.turnId,row.target,action);put({open:false});}}>{action.label}</a>)}
        {!running && <WorkProgress row={row} save={receipt} running={false} zh={zh}/>}
        {!running && <details className="work-diagnostics"><summary>{t("更多 · 技术详情","More · technical details")}</summary>
          <small>{display(row.target)} · {row.turnId}</small>
          {row.error && <code>{row.error}</code>}
          {blocker && <div><code>{[blocker.tool,blocker.error,...(blocker.field || [])].filter(Boolean).join(" · ")}</code>
            {blocker.validation!=null && <Values value={blocker.validation} zh={zh}/>}</div>}
        {row.provider && <small>{row.provider} · {row.model || "—"}{row.framework ? " · "+t("原生任务","Native task") : row.stepCount ? " · "+t("已执行步骤 ","Steps ")+row.stepCount : ""}</small>}
        {!row.framework && row.dispatching && <small>{active(row)?t("本次派发：","Dispatch: "):t("最后派发的步骤：","Last dispatched step: ")}{row.dispatching.step} · {row.dispatching.provider} · {row.dispatching.model}</small>}
        {(row.providerHistory?.length || 0)>1 && <details><summary>{t("模型交接记录","Model handoffs")}</summary><ol>{row.providerHistory?.map(s=><li key={s.fromStep}>{s.fromStep}–{s.throughStep} · {s.provider} · {s.model}</li>)}</ol></details>}
        {(row.failedAtStage || row.interruptedAtStage) && <small>{t("停止时的阶段：","Stage when stopped: ")}{stage((row.failedAtStage || row.interruptedAtStage)!)}</small>}
        {!!row.investigationNotes?.length && <details><summary>{t("调查记录","Investigation log")} ({row.investigationNotes.length})</summary>
          <ul>{row.investigationNotes.map((entry,i)=><li key={i}>{entry.tool} · {issueReason(entry.error)} · {entry.source}</li>)}</ul></details>}
        {row.firstIssue && (row.status!=="completed" || row.lastIssue?.unresolved || row.editOutcome==="unresolved" || row.editOutcome==="verification_incomplete") && <details><summary>{t("首个失败检查","First failed check")} · {row.firstIssue.basis==="saved_revision"?t("原修订","Saved revision"):row.firstIssue.basis==="candidate"?t("候选","Candidate"):t("工作工具","Work tool")}</summary><p>{row.firstIssue.error} · {row.firstIssue.source}</p><Values value={row.firstIssue.validation} zh={zh}/></details>}
        {row.usage && <details><summary>{t("执行详情","Execution details")}</summary>
          <p>{row.framework?t("SDK 任务","SDK runs"):t("模型调用","Calls")} {row.usage.calls} · {t("工具调用","Tool calls")} {row.usage.tools}
            {row.usage.elapsedMs!=null && <> · {t("总耗时","Elapsed")} {(row.usage.elapsedMs/1000).toFixed(1)} s</>}</p>
          {row.usage.prepareMs!=null && <p>{t("准备","Preparation")} {row.usage.prepareMs} ms · {t("准入","Admission")} {row.usage.admissionMs} ms
            {row.usage.dispatchMs!=null && <> · {t("执行（含工具）","Execution incl. tools")} {row.usage.dispatchMs} ms</>}</p>}
          <p>{row.framework && <>{t("实际模型请求","Model requests")} {row.usage.modelCalls ?? t("未返回","Not reported")} · </>}
            Token: {row.usage.tokens ?? t("未返回","Not reported")}
            {row.usage.inputTokens!=null && <> · {t("输入","Input")} {row.usage.inputTokens}</>}
            {row.usage.cachedInputTokens!=null && <> · {t("缓存命中","Cached")} {row.usage.cachedInputTokens}</>}
            {row.usage.cacheWriteTokens!=null && <> · {t("写入缓存","Cache writes")} {row.usage.cacheWriteTokens}</>}
            {row.usage.sdkTurns!=null && <> · {t("SDK 轮次","SDK turns")} {row.usage.sdkTurns}</>}
            {row.usage.outputTokens!=null && <> · {t("输出","Output")} {row.usage.outputTokens}</>}</p>
          {row.usage.promptBytes!=null && <p>{t("提示（含上下文）","Prompt incl. context")} {row.usage.promptBytes} B · {t("工具定义","Schemas")} {row.usage.toolSchemaBytes} B
            {row.usage.toolResultBytes!=null && <> · {t("工具返回","Tool results")} {row.usage.toolResultBytes} B</>}
            {!!row.usage.reusedReads && <> · {t("重复读取复用","Reused reads")} {row.usage.reusedReads}</>}</p>}
          {row.usage.toolStats && <ul>{Object.entries(row.usage.toolStats).map(([op,stat])=><li key={op}>
            <code>{op}</code> × {stat.calls} · {stat.elapsedMs} ms · {stat.bytes} B
            {op==="prepare" ? <small>{t("格式问题","Format errors")} {stat.formatErrors ?? 0} · {t("未通过","Not verified")} {stat.notVerified ?? 0} · {t("通过","Verified")} {stat.verified ?? 0}</small>
              : stat.errors>0 && <> · {t("错误","Errors")} {stat.errors}</>}
          </li>)}</ul>}
          {row.nativeCapabilities && <small>{row.nativeCapabilities.includes("native_search")
            ? t("独立检索次数：","Separate searches: ")+(row.usage.researchCalls ?? 0)
            : t("当前环境的原生检索尚待验证。","Native search pending verification for this environment.")}
            {row.continuedSession && t(" · 已续接原生会话"," · Native session resumed")}</small>}
        </details>}
        </details>}
      </article>})}
    </div>
    {away && <button type="button" className="work-latest" onClick={()=>{
      if(feed.current)feed.current.scrollTop=feed.current.scrollHeight;
      atEnd.current=true;setAway(false);input.current?.focus({preventScroll:true});
    }}>{t("↓ 返回最新内容","↓ Jump to latest")}</button>}
    {(other || syncHint(sync)) && <div className="work-assistant-context">
        {other && <strong>{t("仍在处理原对象，尚未切换到当前页面。","Still working on the original target, not the current page.")}</strong>}
        {syncHint(sync) && <p role="status">{syncHint(sync)}</p>}
        {other && page && <div><button type="button" disabled={busy} onClick={()=>put({reference:page})}>{t("引用当前页","Reference this page")}</button>
          <button type="button" disabled={busy || sync==="loading"} onClick={()=>put({target:page,reference:undefined})}>{t("改为处理当前页","Work on this page instead")}</button></div>}
        {sync==="review" && <button type="button" disabled={busy || reading || unread || !!notes?.items.length || notes?.editing}
          onClick={()=>{put({target:page,reference:undefined});setNotice("");}}>{t("核对后处理当前修订","Use current revision after review")}</button>}</div>}
    <form onSubmit={e=>{e.preventDefault();if(canAdd && supplementTarget)void supplement(supplementTarget);else if(!busy)void send();}}>
      {local.reference && <small>{t("随消息引用：","Message reference: ")}{display(local.reference)} <button type="button" disabled={busy} onClick={()=>put({reference:undefined})}>{t("移除","Remove")}</button></small>}
      <div className="work-message-heading">
        <label htmlFor="work-assistant-message">{t("消息","Message")}</label>
        {notes && <button type="button" className="work-pick-notes"
          disabled={busy || notes.blocked || (!pendingNotes && (!notes.enabled || !matchesDraft(notes,local)))}
          onClick={()=>currentDraftNotes()?.start()}>
          {pendingNotes ? t("继续标注","Edit annotations") : t("页面标注","Annotate page")}
        </button>}
      </div>
      {noteHint && <small role="status">{noteHint}</small>}
      {!!notes?.items.length && <details className="work-draft-notes">
        <summary>{t("待发送标注","Annotations to send")} ({notes.items.length})</summary>
        <ol>{notes.items.map((n,i)=><li key={i}><strong>{n.label}</strong> · {n.comment}</li>)}</ol>
      </details>}
      {question && <strong>{t("回复上面的问题，继续原任务","Reply to continue the same task")}</strong>}
      {descriptor?.hasLocalChanges && descriptor.step==="purpose" && <label><input type="checkbox" checked={includeLocal} onChange={e=>setIncludeLocal(e.target.checked)} />{t("仅本次参考未保存的用途字段","Include unsaved purpose fields this send only")}</label>}
      {screenshots.length>0 && <div><span>{t("已附截图，请先遮盖敏感信息。","Screenshots attached. Redact sensitive details.")}</span>
        {screenshots.map((_,i)=><button key={i} type="button" onClick={()=>setScreenshots(files=>files.filter((_,j)=>j!==i))}>{t("移除截图","Remove image")} {i+1}</button>)}</div>}
      <details><summary>{t("引用页面内容或截图","Reference page or image")}</summary>
        {!!descriptor?.fields.length && <label>{t("指定字段","Field")}<select value={selected} onChange={e=>setSelected(e.target.value)}><option value="">{t("不限定","No restriction")}</option>{descriptor.fields.map(p=><option key={p} value={p}>{p==="/manifest/owner"?t("业务域","Business domain"):p}</option>)}</select></label>}
        <label>{t("截图（也可粘贴）","Screenshot or paste")}<input type="file" multiple accept="image/png,image/jpeg" disabled={busy || imageBusy} onChange={e=>{void loadImages(Array.from(e.target.files||[]));e.target.value="";}} /></label>
        <label>{t("页面备注","Page note")}<input maxLength={180} value={annotation} onChange={e=>setAnnotation(e.target.value)} /></label>
        <small>{t("默认只提供页面摘要和已保存信息，不读取整页。","Only a page summary and saved records are included by default.")}</small>
      </details>
      {(local.target?.kind==="agent" || local.target?.kind==="workflow") && <small className="work-instructions">{t("明确要求修改草稿时，全部完成并核对后自动保存。也可以指定暂不保存。","Requested draft edits save automatically after all checks. Ask for a preview to skip saving.")}</small>}
      <textarea onPaste={event=>{const files=Array.from(event.clipboardData.files);if(files.length && !busy){event.preventDefault();void loadImages(files);}}} id="work-assistant-message" ref={input} rows={2} value={local.text} disabled={!!local.pending} onChange={e=>put({text:e.target.value})} />
      {local.outage && <small className="work-outage" role="status">{local.outage.denied ?
        t("没有读取权限，请核对登录和权限后手动重连。","Check sign-in and access before reconnecting.") : local.outage.stopped ?
        t("已停止自动重连。原任务状态待核对，请手动重连。","Automatic retries paused. Reconnect to check the original task.") :
        t("连接中断，正在自动重连。仅核对原任务，不会重复提交。","Reconnecting. Checking the original task without resubmitting.")}</small>}
      <div className="work-assistant-submit"><span role="status">{notice || ""}</span>
        {(notice || unread || local.pending) && <button type="button" disabled={reading || posting.current} onClick={()=>void read("manual")}>{local.outage?.stopped?t("手动重连","Reconnect"):local.pendingSave?t("核对保存结果","Check save"):t("重新读取","Read status")}</button>}
        {busy && !canAdd && !!local.text && <small>{t("文字已保留，本轮结束后可发送。","Text retained. Send after this turn ends.")}</small>}
        <button type="submit" disabled={(busy && !canAdd) || imageBusy || unread || reading || (!local.text.trim() && !pendingNotes) || (pendingNotes && !!noteHint)}>{canAdd?t("追加要求","Add instructions"):t("发送","Send")}</button></div>
    </form>
  </aside>;
}
