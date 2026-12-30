import { strict as assert } from "node:assert";
import { test } from "node:test";
import { nextAlert, sessionLimit, showApiSettings, status, tileDetail, wave, type Mode, type Row } from "../desktop/islandState.ts";

test("distinguishes session exhaustion on legacy brokers from auth and request errors",()=>{
  const old={state:"error",http:400,calls:103,notice:"上游已停止本段，请检查进度和交接条件"};
  assert.ok(sessionLimit(old));
  assert.ok(sessionLimit({...old,calls:60}));
  assert.ok(sessionLimit({...old,notice:""}));
  assert.ok(!showApiSettings(old));
  assert.ok(!sessionLimit({...old,limitReached:false}));
  assert.ok(!sessionLimit({...old,state:"running",limitReached:true}));
  assert.ok(!sessionLimit({...old,calls:3,notice:"HTTP 400"}));
  assert.ok(!showApiSettings({...old,calls:3,notice:"HTTP 400"}));
  assert.ok(showApiSettings({...old,http:401,notice:"请检查密钥"}));
  assert.ok(showApiSettings({state:"waiting",notice:"尚未配置此引擎的密钥"}));
  assert.ok(!showApiSettings({...old,http:503,notice:"请稍后重试"}));
});

const base={online:true,connecting:false,items:[] as Row[],output:{},pending:0,paused:false,night:false,joined:false};
const row=(id:string,state="idle",warning=false)=>({id,title:id,state,warning});
test("live retry stays visible over output, with the file warning after the request detail",()=>{
  const task={...row("a","retrying"),inFlight:true,notice:"上次响应流中断，正在等待新回复"};
  const active={...base,items:[task],output:{a:3}};
  assert.deepEqual(status(active),{mode:"request",text:"1 路重试中"});
  assert.equal(status({...active,items:[task,row("b","error",true)]}).mode,"attention");
  const conflicts=["scene.gd"];
  assert.equal(tileDetail({...task,conflicts},""),task.notice+"  ·  共同修改 · scene.gd");
  assert.match(tileDetail({...task,conflicts,state:"error",notice:"HTTP 401"},""),/^HTTP 401/);
  assert.equal(tileDetail({...task,state:"running"},"正常"),"正常");
});
test("connection and problems take precedence over PTY noise",()=>{
  const active={...base,items:[{...row("a","waiting",true),permission:true},row("b","rolling")],output:{a:1,b:2}};
  assert.equal(status({...active,online:false}).mode,"offline");
  assert.equal(status({...active,online:false,connecting:true}).mode,"connecting");
  assert.equal(status({...active,pressure:true}).mode,"pressure");
  assert.equal(status({...active,items:[...active.items,row("c","failed",true)]}).mode,"attention");
  assert.equal(status(active).mode,"permission");
  assert.equal(status({...active,items:active.items.slice(1)}).mode,"rolling");
  assert.equal(status({...base,joined:true}).text,"交接成功");
});

test("output reflects only live ids and returns to the correct state",()=>{
  assert.equal(status(base).mode,"idle");
  assert.equal(status({...base,night:true}).text,"值守中");
  assert.equal(status({...base,items:[row("a")],output:{gone:2}}).mode,"ready");
  assert.equal(status({...base,items:[{...row("a"),inFlight:true}]}).mode,"request");
  assert.equal(status({...base,items:[row("a")],output:{a:1}}).mode,"output");
  assert.equal(status({...base,items:[row("a")],output:{a:3}}).mode,"busy");
  const items=Array.from({length:100},(_,i)=>row(String(i)));
  assert.equal(status({...base,items,output:Object.fromEntries(items.map(t=>[t.id,1]))}).text,"100 路有输出");
  assert.equal(status({...base,items:[row("a","queued")],paused:true}).text,"排队暂停");
  assert.equal(status({...base,items:[row("a","completed")]}).mode,"done");
});

test("native loops stay inside the capsule, converge at the seam and sweep left to right",()=>{
  const modes:Mode[]=["offline","connecting","idle","ready","request","output","busy","rolling",
    "permission","attention","pressure","paused","done"];
  for(const mode of modes)for(let bar=0;bar<5;bar++){
    const {duration,points}=wave(mode,bar);
    assert.ok(points.every(v=>v>=2 && v<=20));
    assert.equal(points[0],points.at(-1));
    if(duration)assert.ok(new Set(points).size>1);
    if(mode==="rolling")assert.equal(points.indexOf(19),2+bar);
    if(mode==="offline")assert.equal(duration,0);
  }
});

test("next alert cycles across every flagged terminal in display order",()=>{
  const items=[row("a","failed",true),row("b"),row("c","waiting",true),row("d","error",true)];
  assert.deepEqual(["","a","b","c","d"].map(id=>nextAlert(items,id)),["a","c","c","d","a"]);
  assert.equal(nextAlert([],"a"),"");
  assert.equal(nextAlert([row("a")],"a"),"");
});
