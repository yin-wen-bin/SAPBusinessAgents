import {useEffect,useState} from "react";
import {AnnotationButton,AnnotationPending,AssistantAnnotationOverlay,useAssistantAnnotations} from "./AssistantAnnotations";
import type {AnnotationHost,AnnotationItem,WorkflowAnnotationReference} from "../lib/assistantAnnotations";
import type {Locale} from "../lib/types";
/** Reuse validated page mappings as references, never send directly from the overlay. */
export default function WorkPageAnnotations({host,locale,enabled,open,leave}:{host:AnnotationHost<WorkflowAnnotationReference>;locale:Locale;enabled:boolean;open:(message:string)=>void;leave:{current:()=>boolean}}) {
  const [active,setActive]=useState(false),[items,setItems]=useState<AnnotationItem<WorkflowAnnotationReference>[]>([]);
  const ctrl=useAssistantAnnotations({host,locale,enabled,disabledReason:locale==="zh"?"请先核对已保存修订":"Check the saved revision first",active,onActive:setActive,items,onItems:setItems,canSend:enabled,
    onSend:()=>{setActive(false);open(items.map(item=>item.label+" ("+item.reference.path+") · "+item.comment).join("\n"));}});
  useEffect(()=>{leave.current=ctrl.confirmLeave;return()=>{leave.current=()=>true;};},[ctrl.confirmLeave,leave]);
  return <><AnnotationButton controller={ctrl}/><AnnotationPending controller={ctrl}/><AssistantAnnotationOverlay controller={ctrl}/></>;
}
