export type ProgressEvent = {
  seq:number; at:string; kind:string; state:string; operation?:number; completed?:number; total?:number;
};
export type Outage = {since:number; failures:number; denied?:boolean; stopped?:boolean};
export type Cursor = {turnId:string; requestId:string; seq:number; status:string; applied?:boolean};
type Row = Omit<Cursor,"seq"> & {progressEvents?:ProgressEvent[]; sessionId?:string};

export const reconnectWindow = 120_000;
export const remaining = (offline:Outage) => Math.max(0,offline.since+reconnectWindow-Date.now());
export const retryDelay = (offline:Outage) => Math.min(remaining(offline),[1000,2000][offline.failures-1] ?? 5000);
export function cursor(row:Row):Cursor {
  return {turnId:row.turnId,requestId:row.requestId,status:row.status,applied:row.applied,
    seq:row.progressEvents?.at(-1)?.seq ?? 0};
}

// Each response is a cumulative snapshot, not a delta. Reject stale/missing
// turns as a whole so an unrelated receipt can never advance this conversation.
export function currentSnapshot(session:string, rows:Row[], previous:Row[], saved?:Cursor) {
  const seen = new Map<string,Cursor>();
  for(const row of rows){
    if(!row.turnId || !row.requestId || seen.has(row.turnId) ||
      (row.sessionId && row.sessionId!==session) || !["queued","running","completed","failed","interrupted","cancelled"].includes(row.status))return false;
    let seq=0;
    for(const event of row.progressEvents ?? []){
      if(!Number.isSafeInteger(event.seq) || event.seq<=seq)return false;
      seq=event.seq;
    }
    seen.set(row.turnId,cursor(row));
  }
  const matches=(old:Cursor)=>{
    const next=seen.get(old.turnId);
    if(!next || next.requestId!==old.requestId || next.seq<old.seq || (old.applied && !next.applied))return false;
    if(old.status==="queued")return true;
    return old.status==="running" ? next.status!=="queued" : next.status===old.status;
  };
  return (!saved || matches(saved)) && previous.every(row=>matches(cursor(row)));
}
