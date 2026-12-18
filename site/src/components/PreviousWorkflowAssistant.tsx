import {useState} from "react";
import type {Locale} from "../lib/types";
import SafeMarkdown from "./SafeMarkdown";
type Round = {request_id:string;message:string;answer?:string;question?:string;status:string;failure_code?:string};
export default function PreviousWorkflowAssistant({draftId,apiBase,locale}:{draftId:string;apiBase:string;locale:Locale}){
  const [rounds,setRounds]=useState<Round[]>(),[error,setError]=useState(false);const zh=locale==="zh";
  const load=async()=>{setError(false);try{
    const res=await fetch(`${apiBase}/api/authoring/workflows/${encodeURIComponent(draftId)}/assistant`,{cache:"no-store"});
    if(!res.ok)throw new Error();setRounds((await res.json()).rounds);
  }catch{setError(true);}};
  return <details onToggle={e=>{if(e.currentTarget.open)void load();}}><summary>{zh?"原工作流助手记录":"Previous workflow assistant history"}</summary>
    {error?<p role="alert">{zh?"读取失败":"Unable to load history"} <button onClick={load}>{zh?"重新读取":"Read again"}</button></p>:!rounds?<p role="status">…</p>:!rounds.length?<p>{zh?"暂无历史记录":"No previous turns"}</p>:
      rounds.map(row=><details key={row.request_id}><summary>{row.message} · {row.status}</summary>{row.answer&&<SafeMarkdown text={row.answer}/>}<p>{row.question || row.failure_code}</p></details>)}
  </details>;
}
