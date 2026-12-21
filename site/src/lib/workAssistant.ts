/** Page adapters describe the object, never its unsaved contents. */
export type WorkTarget = { kind: "agent" | "workflow" | "run" | "page"; id: string; revision?: number; section?:string; provider?:string };
export type WorkEntry = { prompt?: string; context?: WorkTarget; target?: WorkTarget };
export const openWorkAssistant = (entry: WorkEntry = {}) =>
  window.dispatchEvent(new CustomEvent("sapba:work-assistant", { detail: entry }));

// The editor and global composer hydrate independently. Keep the live references
// in the editor; read them again at send time, never from session storage.
export type DraftNotes = {
  target: WorkTarget; active: boolean; enabled: boolean; blocked: boolean; stale: boolean;
  editing: boolean; items: { label: string; path: string; comment: string }[];
  start: () => void; exit: () => void; acknowledge: () => void;
};
export const notesChanged = "sapba:draft-notes-changed";
export const readNotes = "sapba:read-draft-notes";
export function currentDraftNotes(): DraftNotes | undefined {
  const detail: { notes?: DraftNotes } = {};
  window.dispatchEvent(new CustomEvent(readNotes, { detail }));
  return detail.notes;
}
export function currentWorkPage(): WorkTarget {
  const el = document.querySelector<HTMLElement>("[data-work-kind][data-work-id]");
  if (el?.dataset.workId && el.dataset.workKind) {
    const revision = Number(el.dataset.workRevision);
    return {kind: el.dataset.workKind as WorkTarget["kind"], id: el.dataset.workId, ...(revision > 0 ? {revision} : {})};
  }
  const url = new URL(window.location.href), path = url.pathname;
  const name = path.split("/").filter(Boolean).at(-1);
  const draft = url.searchParams.get("draft"), run = url.searchParams.get("run");
  if (name === "run" && run) return {kind:"run", id:run};
  if (name === "agent-management" && draft) return {kind:"agent", id:draft};
  if (name === "workflows" && draft) return {kind:"workflow", id:draft};
  if(name==="settings"){
    const section=url.searchParams.get("section"), provider=url.searchParams.get("provider");
    return {kind:"page",id:path,...(section==="history"||section==="runtime"?{section}:{}),
      ...(provider==="codex"||provider==="workbuddy"?{provider}:{})};
  }
  return {kind:"page", id:path}; // Do not leak query strings or form values.
}

/** Only labels, explicit public field paths and opted-in display fields. No HTML or generic form serialization. */
export function describeWorkPage(includeLocal=false,annotation="",selected="") {
  const root=document.querySelector<HTMLElement>("[data-work-kind]") || document.querySelector("main");
  const url=new URL(location.href);
  const step=root?.dataset.workStep || url.searchParams.get("step") || url.searchParams.get("section") || "";
  const items=Array.from(root?.querySelectorAll<HTMLElement>("[data-draft-ref],[data-work-field],[data-workflow-ref]") || []);
  const refs=items.map(el=>el.dataset.draftRef || el.dataset.workField || el.dataset.workflowRef || "").filter(p=>/^\/[\w./~-]{1,175}$/.test(p));
  const local:Record<string,string>={};
  const hasLocalChanges=root?.dataset.workDirty==="true";
  if (includeLocal && hasLocalChanges && step==="purpose") {
    for (const item of items) {
      const path=item.dataset.draftRef || item.dataset.workField || "";
      if (!/^\/manifest\/(?:(?:title|summary)\/(?:en|zh)|owner|sapModules|module|slug)$/.test(path)) continue;
      const control=item.querySelector<HTMLInputElement>("input:not([type=password]),textarea,select");
      if (control && control.value.length<=4096) local[path]=control.value;
    }
  }
  const labels=(selector:string)=>Array.from(new Set(Array.from(root?.querySelectorAll<HTMLElement>(selector) || [])
    .filter(el=>el.getClientRects().length && !el.closest("dialog,[hidden],[data-sensitive]"))
    .map(el=>(el.getAttribute("aria-label") || el.textContent || "").trim())
    .filter(s=>s.length>0 && s.length<=120 && !/[\d]{5}|@|https?:|password|token|密码|密钥/i.test(s))));
  const title=(root?.querySelector("h1")?.textContent || document.title || "").trim().slice(0,160);
  return {title,step:step.slice(0,120),fields:[...new Set(refs)].slice(0,200),actions:labels("button:not(:disabled)").slice(0,20),
    issues:labels("[data-work-issue],[data-draft-annotation-kind=static_issue],[data-draft-annotation-kind=acceptance_issue]").slice(0,16),annotation,selected,hasLocalChanges,...(Object.keys(local).length?{includeLocal:true,local}:{})};
}

export const sameWorkObject = (a?: WorkTarget | null, b?: WorkTarget | null) =>
  !!a && !!b && a.kind === b.kind && a.id === b.id;

export const sameWorkRevision = (a?: WorkTarget, b?: WorkTarget) =>
  sameWorkObject(a,b) && a?.revision === b?.revision;

export function draftSync(target: WorkTarget | undefined, page: WorkTarget | undefined,
                          dirty: boolean, pinned: boolean) {
  if (!page || (page.kind !== "agent" && page.kind !== "workflow")) return "other";
  if (!page.revision || page.revision < 1 || !Number.isSafeInteger(page.revision)) return "loading";
  if (!target || !sameWorkObject(target,page)) return "other";
  if (sameWorkRevision(target,page)) return "current";
  if ((target.revision ?? 0) > page.revision) return "behind";
  if (dirty) return "dirty";
  return pinned ? "review" : "advance";
}

export type WorkAction = {kind?:string;label:string;url:string;question?:string;inputs?:Record<string,unknown>};
type Handoff = {turnId:string;sessionId:string;kind:string;target?:WorkTarget;question?:string;input?:Record<string,unknown>};
const handoffKey = "sapba:work-assistant:handoff";
const linkKey=(s:string,t:string)=>"sapba:work-assistant:accepted:"+s+":"+t;
export function acceptedHandoff(session:string,turn:string) {
  try{return sessionStorage.getItem(linkKey(session,turn)) || undefined;}catch{return;}
}
export function pinHandoff(sessionId:string,turnId:string,target:WorkTarget|undefined,action:WorkAction) {
  if (action.kind !== "sap_query" && action.kind !== "agent_trial")return;
  const h:Handoff={sessionId,turnId,target,kind:action.kind,question:action.question,input:action.inputs};
  try {sessionStorage.setItem(handoffKey, JSON.stringify(h));} catch { /* no fallback attribution */ }
}
export function matchingHandoff(kind:string,target?:WorkTarget):Handoff|undefined {
  try {const h:Handoff=JSON.parse(sessionStorage.getItem(handoffKey)||"null");
    if(!h || new URL(location.href).searchParams.get("assistantTurn")!==h.turnId || kind!==h.kind)return;
    if(target && (!sameWorkObject(target,h.target) || h.target?.revision && h.target.revision!==target.revision))return;
    return h;
  } catch {return;}
}
export async function attachHandoff(apiBase:string,h:Handoff|undefined,runId:unknown) {
  if (!h || typeof runId!=="string" || !runId)return;
  try {
    // Consume the explicit original-form click once; no retry of the underlying action.
    const current=matchingHandoff(h.kind,h.kind==="agent_trial"?h.target:undefined);
    if(current?.turnId!==h.turnId)return;
    // The business run already exists. A lost link response must not invite a second execution.
    sessionStorage.setItem(linkKey(h.sessionId,h.turnId),runId);
    sessionStorage.removeItem(handoffKey);
    await fetch(`${apiBase}/api/work-assistant/sessions/${encodeURIComponent(h.sessionId)}/turns/${encodeURIComponent(h.turnId)}/handoff`,{
      method:"POST",keepalive:true, headers:{"Content-Type":"application/json"},body:JSON.stringify({runId})});
  } catch { /* original form remains the authority for its accepted run */ }
}
