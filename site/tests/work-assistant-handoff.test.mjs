import test from "node:test";
import assert from "node:assert/strict";
import {matchingHandoff,pinHandoff,attachHandoff} from "../src/lib/workAssistant.ts";

test("original form uses only the matching turn, draft and revision; no execution on prefill", async()=>{
  const values=new Map(), writes=[];
  const original=Object.fromEntries(["sessionStorage","location","fetch"].map(k=>[k,Object.getOwnPropertyDescriptor(globalThis,k)]));
  try{
    Object.defineProperty(globalThis,"sessionStorage",{configurable:true,value:{getItem:k=>values.get(k),setItem:(k,v)=>values.set(k,v),removeItem:k=>values.delete(k)}});
    Object.defineProperty(globalThis,"location",{configurable:true,value:{href:"http://localhost/zh/agent-management/?assistantTurn=turn1"}});
    globalThis.fetch=async(url,opts)=>{writes.push([url,opts]);return new Response(null,{status:204});};
    const tgt={kind:"agent",id:"a",revision:3};
    pinHandoff("sess1","turn1",tgt,{kind:"agent_trial",label:"Trial",url:"/zh/agent-management/",inputs:{company:"1710"}});
    assert.equal(matchingHandoff("sap_query"),undefined);
    assert.equal(matchingHandoff("agent_trial",{...tgt,id:"b"}),undefined);
    assert.equal(matchingHandoff("agent_trial",{...tgt,revision:4}),undefined);
    location.href="http://localhost/?assistantTurn=turn2";assert.equal(matchingHandoff("agent_trial",tgt),undefined);
    location.href="http://localhost/?assistantTurn=turn1";const originalHandoff=matchingHandoff("agent_trial",tgt);
    assert.deepEqual(originalHandoff.input,{company:"1710"});assert.equal(writes.length,0);
    await attachHandoff("",originalHandoff,"run_1");await attachHandoff("",originalHandoff,"run_1");
    assert.equal(writes.length,1);assert.match(writes[0][0],/sessions\/sess1\/turns\/turn1\/handoff$/);
    assert.deepEqual(JSON.parse(writes[0][1].body),{runId:"run_1"});
  }finally{for(const [k,desc] of Object.entries(original)){if(desc)Object.defineProperty(globalThis,k,desc);else delete globalThis[k];}}
});
