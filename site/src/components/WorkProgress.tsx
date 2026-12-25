import { useEffect, useState } from "react";
import type { ProgressEvent } from "../lib/workProgress";

const stages:Record<string,[string,string]> = {
  queued:["接收请求","Request received"], context:["读取任务背景","Reading task context"],
  binding:["核对运行环境","Checking runtime"], working:["处理请求","Working on request"],
  connected:["已连接助手","Assistant connected"], waiting:["等待回复","Waiting for response"],
  reading:["查阅相关资料","Reviewing records"], catalog:["查阅正式目录","Checking the catalog"],
  evidence:["核对执行记录和证据","Checking runs and evidence"], source:["查阅代码","Reading source"],
  browser:["操作隔离测试页面","Using isolated test page"], editing:["修改工作副本","Editing work copy"],
  candidate:["准备候选修改","Preparing draft changes"], verification:["核对修改","Checking changes"],
  web:["检索公开资料","Researching public sources"], reply:["收到回复，核对结果","Response received for review"],
  saving:["保存草稿修订","Saving draft revision"], readback:["核对保存回执","Checking saved revision"],
};

function Elapsed({from,zh}:{from:string;zh:boolean}){
  const [now,setNow]=useState(Date.now);
  useEffect(()=>{
    const timer=window.setInterval(()=>setNow(Date.now()),1000);
    return ()=>window.clearInterval(timer);
  },[]);
  const seconds=Math.floor((now-Date.parse(from))/1000);
  if(!Number.isFinite(seconds) || seconds<0)return null;
  return <small aria-live="off" role="timer">{zh?"已用时 ":"Elapsed "}{Math.floor(seconds/60)}:{String(seconds%60).padStart(2,"0")}</small>;
}

type Part={turnId:string;progressEvents?:ProgressEvent[];createdAt?:string};
export default function WorkProgress({row,save,running,offline,zh}:{row:Part;save?:Part;running:boolean;offline?:boolean;zh:boolean}){
  const [open,setOpen]=useState(running);
  useEffect(()=>setOpen(running),[running]);
  const parts=save && save.turnId!==row.turnId ? [row,save]:[row];
  const nodes=parts.flatMap(part=>{
    const events=part.progressEvents ?? [];
    const finished=new Set(events.filter(e=>e.state!=="running" && e.operation!=null).map(e=>e.operation));
    return events.filter(e=>Object.hasOwn(stages,e.kind) && !(e.state==="running" && finished.has(e.operation)) &&
        (part===row || !["queued","context"].includes(e.kind)))
      .map(event=>({event,key:part.turnId+":"+event.seq}));
  });
  if(!nodes.length)return null;
  const label=(e:ProgressEvent)=>{
    let title=stages[e.kind][zh?0:1];
    if(e.kind==="verification" && e.total && e.completed!=null && e.completed<=e.total){
      title+=zh?" · 已完成 "+e.completed+" 项，共 "+e.total+" 项":" · "+e.completed+" of "+e.total+" complete";
    }
    if(e.state==="attention")title+=zh?" · 有待核对项":" · Needs review";
    return title;
  };
  const latest=nodes[nodes.length-1].event;
  const waiting=running && !offline && (latest.state!=="running" || latest.kind==="connected");
  const current=offline ? (zh?"上次读取的进度":"Last known progress"):
    waiting ? (zh?"等待后续进展":"Waiting for the next update"):label(latest);
  return <details className="work-process" open={open} onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>
      <span>{zh?"工作过程":"Work progress"}</span>
      {running && <span role="status" aria-atomic="true" className={open && !offline?"work-sr":"work-progress"}> · {current}</span>}
      {running && !offline && <Elapsed from={row.createdAt || nodes[0].event.at} zh={zh}/>}
    </summary>
    <ol>{nodes.map(({event,key},index)=>
      <li key={key} className={index===nodes.length-1 && running && !offline && !waiting?"current":event.state}>
        {label(event)}
      </li>)}
      {waiting && <li className="current">{zh?"等待后续进展":"Waiting for the next update"}</li>}
    </ol>
  </details>;
}
