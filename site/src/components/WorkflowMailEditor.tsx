import React, {useRef, useState} from "react";
import type {Locale, WorkflowDefinition} from "../lib/types";

type Binding = {name:string; address?:string; bindingId:string; operation:string; integrationBackendId:string};
type Props = {workflow:WorkflowDefinition; api:string; locale:Locale; mutate:(fn:(w:WorkflowDefinition)=>void)=>void; disabled:boolean};
export default function WorkflowMailEditor({workflow,api,locale,mutate,disabled}:Props){
  const t=(cn:string,en:string)=>locale==="zh"?cn:en;
  const [options,setOptions]=useState<Binding[]>([]);
  const [op,setOp]=useState("search");
  const [status,setStatus]=useState("");
  const generation=useRef(0);
  const [available,setAvailable]=useState(false);
  const labels:Record<string,string>={search:t("搜索邮件","Search mail"),read:t("读取邮件","Read mail"),
    draft:t("本地草稿","Local draft"),send:t("审批发送","Send after approval")};
  const input=op==="search"||op==="read";
  const portNames=Object.keys(workflow.inputSchema.properties);
  const entries=[...(workflow.integrationInputs??[]),...(workflow.outputActions??[])].filter(i=>i.capability==="mail.v1");
  const load=async()=>{
    const id=++generation.current;
    setAvailable(false);setOptions([]);
    setStatus(t("正在读取…","Loading…"));
    try{
      const response=await fetch(api+"/api/plugins/mail/bindings",{signal:AbortSignal.timeout(12000)});
      if(!response.ok)throw new Error();
      const result=await response.json();
      if(id===generation.current && result.service?.available===false){
        setStatus(result.service.enabled===false?t("邮件服务已停用。","Mail service is disabled."):t("邮件服务异常。","Mail service is unavailable."));return;
      }
      if(id===generation.current){setAvailable(true);setOptions(result.items);setStatus(result.items.length?"":t("请先在插件管理中配置权限。","Grant access in Plugins first."));}
    }catch{if(id===generation.current)setStatus(t("读取失败，请刷新。","Could not load accounts. Refresh to retry."));}
  };
  function add(form:HTMLFormElement){
    if (!available || disabled) return;
    const data=new FormData(form);
    const value=(k:string)=>String(data.get(k)??"").trim();
    const option=options.find(o=>o.operation===op && o.bindingId===value("account"));
    if(!option && op!=="draft")return;
    const {name,address,...snapshot}=option??{};
    const id="mail_"+crypto.randomUUID().slice(0,8);
    const item={...snapshot,id,operation:op,capability:"mail.v1"};
    const target=value("port")==="__messages"?"messages":value("port");
    const list=(s:string)=>s.split(/[,;，；]/).map(v=>v.trim()).filter(Boolean);
    if(input && (workflow.integrationInputs??[]).some(i=>i.targetPort===target)){
      setStatus(t("该输入已有绑定。","That input already has a binding."));return;
    }
    mutate(w=>{
      if(input){
        if(value("port")==="__messages")w.inputSchema.properties.messages={type:"array",items:{type:"object"}};
        (w.integrationInputs??=[]).push({...item,targetPort:target,
          arguments:op==="search"?{query:value("value")}:{message_id:value("value")},
          ...(value("pointer")?{resultPointer:value("pointer")} : {}),
          ...(op==="read" && value("body")?{includeBody:true}:{}),
          ...(op==="read" && value("po")?{extractPurchaseOrder:true}:{})});
      }else{
        (w.outputActions??=[]).push({...item,draftMapping:{to:list(value("to")),cc:list(value("cc")),
          bcc:list(value("bcc")),subject:value("subject"),body_text:value("content")}});
      }
    });
    form.reset();setStatus(t("已添加到当前设计，请保存并验证。","Added to the design. Save and validate it."));
  }
  return <details className="workflow-composition-summary" onToggle={e=>{if(e.currentTarget.open)void load();else generation.current++;}}>
    <summary>{t("工作流邮件操作","Workflow mail actions")} · {entries.length}</summary>
    <p>{t("发送需逐封审批。修改已发布的绑定时请创建新修订。","Each send requires approval. Use a new revision to change published bindings.")}</p>
    {entries.map(i=><p key={String(i.id)}>{labels[String(i.operation)]} · {options.find(o=>o.bindingId===i.bindingId)?.name || String(i.connectionId??"")}
      {i.targetPort?" → "+String(i.targetPort):""} <button type="button" disabled={disabled} onClick={()=>mutate(w=>{
        for(const k of ["integrationInputs","outputActions"] as const)if(w[k])w[k]=w[k]?.filter(v=>v.id!==i.id);
      })}>{t("移除","Remove")}</button></p>)}
    <p role="status">{status}</p>
    <button type="button" onClick={()=>void load()}>{t("刷新账号","Refresh accounts")}</button>
    <label>{t("操作","Action")} <select value={op} onChange={e=>setOp(e.target.value)}>
      {Object.entries(labels).map(([value,label])=><option value={value} key={value}>{label}</option>)}</select></label>
    <form key={op} style={{display:"grid",gap:12,marginTop:12}} onSubmit={e=>{e.preventDefault();add(e.currentTarget);}}>
      {op!=="draft"&&<select name="account" aria-label={t("邮箱账号","Mailbox")} required defaultValue="">
        <option value="">{t("选择邮箱账号","Select a mailbox")}</option>
        {options.filter(o=>o.operation===op).map(o=><option key={o.bindingId} value={o.bindingId}>{o.name} · {o.address||o.integrationBackendId}</option>)}</select>}
      {input?<><select name="port" aria-label={t("工作流输入","Workflow input")} required defaultValue="">
        <option value="">{t("选择目标输入","Select a target input")}</option>{portNames.map(p=><option key={p}>{p}</option>)}
        {op==="search"&&!portNames.includes("messages")&&<option value="__messages">{t("新建搜索结果数组 messages","New search result list (messages)")}</option>}</select>
        <label>{op==="search"?t("关键词","Search terms"):t("消息 ID","Message ID")} <input name="value" required placeholder={op==="search"?"{{input.keyword}}":"{{input.messages.0.message_id}}"}/></label>
        <label>{t("结果路径（可选）","Result pointer (optional)")} <input name="pointer" placeholder={op==="search"?"/0/message_id":"/content_summary"}/></label>
        {op==="read"&&<><label><input type="checkbox" name="po"/>{t("提取 45 开头的十位采购订单号。首个用 /purchase_order，数组用 /purchase_orders","Extract ten-digit POs starting with 45. Use /purchase_order for the first or /purchase_orders for a list.")}</label>
          <label><input type="checkbox" name="body"/>{t("允许后续节点使用完整正文，发布时再次确认","Allow full message content. Confirm again at publication.")}</label></>}
      </>:<>
        {Object.entries({to:t("收件人","To"),cc:t("抄送","Cc"),bcc:t("密送","Bcc"),subject:t("主题","Subject")}).map(([k,label])=>
          <label key={k}>{label} <input name={k} required={k==="to"||k==="subject"}/></label>)}
        <label>{t("正文","Body")} <textarea name="content" required placeholder="{{output.summary}}"/></label>
      </>}
      <button disabled={disabled || !available} type="submit">{t("添加邮件操作","Add mail action")}</button>
    </form>
  </details>;
}
