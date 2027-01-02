import { Activity, type Feed } from "./Activity";
import { Workflow } from "./Workflow";
import { BatchEditor, BatchBar, type GroupInfo } from "./BatchEditor";
import { aiEngine, buildBatch, emptyPlan, taskCount } from "./batchPlan";
import { Acceptance, type Review } from "./Acceptance";
import { Night, type Report } from "./Night";
import { Palette, Shortcuts, Finder, commands, keys, type Hit } from "./Tools";
import { Backdrop, Button, Badge, Choice, glass, Mark, Nav, SidebarHandle, spring } from "./Flow";
import { Clipboard, Image, LayoutAnimation, Animated, AnimatedValue, Canvas, cleanup, computed, createMotion, effect, keymap, mount, Scroll, signal, Text, untracked, View } from "nsh";
import { Input, Terminal, type TerminalRef } from "nsh/base";
import { Application, FileDialog, Window } from "nsh/desktop";
import process from "process";
import { Wall, type Tile } from "./Wall";
import { taskFeed } from "./taskFeed";
import { nextAlert, sessionLimit, showApiSettings, tileDetail, type Output } from "./islandState";
import { Island, type Memory } from "./Island";
import { Groups, Recovery, type Candidate, type SavedLayout } from "./Workspace";
import { islandLeft, railWidth, reorder } from "./layout";
import { Pirten, type ReadSite } from "./Pirten";
import { Connections, type Connection, type Probe } from "./Connections";
import { History, type HistoryPage } from "./History";

import { Continuation, draftOf, parseDraft, type Settings } from "./Continuation";

type Task = Settings & {
  childCalls?:number;childInput?:number;childOutput?:number;
  turnReviewPending?:boolean;turnProgress?:{logged?:boolean;target:number;remaining:number;enabled:boolean};
  pendingInstruction?:{actor:string;chars:number;expires:number};instructionError?:string;
  revision?:number;creator?:string;lastActor?:string;agentTurns?:number;
  reviewId?:string;reviewOf?:string;budgetKey?:string;budgetSummary?:string;budgetStep?:number;http?:number;limitReached?:boolean;loop?:boolean;cost?:number;errors?:number;attempts?:number;cpu?:number;children?:number;programs?:string[];ready?:boolean;
  reviewUsed?:number; checkState?:string; checkNote?:string; repairsUsed?:number; verifiedHead?:string;
  inheritError?:string; plan?:{batch?:string;ref?:string;reviewer?:string; strict?:boolean;workflow?:string;repairs?:number;inherited?:{head:string}[];mode?:string;port?:number;after?:string[];root?:string};branch?:string;conflicts?:string[];changed?:number;gitError?:string;
  id: string; sid?: string; engine: string; title: string; label: string; cwd: string;
  state: string; notice?: string; attention?:boolean; retry?:boolean; retrySwap?:boolean; pid?: number; rss?:number; part: number; used: number;
  calls: number; tokens: number; caps?:{calls:number;tokens:number}; cachedTokens?:number|null; cacheRate?:number|null; replies: number; tools: number; automatic: number;
  manual: number; users: number; model: string; effort: string;
};
type Page = "activity" | "new" | "studio" | "terminal" | "history" | "record" | "settings" | "recovery" | "groups" | "keys" | "find" | "night" | "acceptance" | "pirten";
const engines = [
  ["codex", "Codex"], ["claude", "Claude Code"],
  ["gemini", "OpenCode (Gemini)"], ["powershell", "PowerShell"],
  ["cmd", "CMD"], ["wsl", "WSL"],
];
const states: Record<string,string> = { checking:"验收中",completed:"已完成",waiting: "待处理", running: "工作中", idle: "就绪", rolling: "正在交接",
  starting: "启动中", queued: "排队中", failed: "启动失败", error: "请求异常", cooldown: "等待重试", retrying: "重试中" };
const engineInfo = (e: string) => engines.find(r => r[0] === e) || [e,e];
const isAI = (t: Task) => ["codex", "claude", "gemini"].includes(t.engine);
const title = (t: Task) => t.label || (t.title === "新会话" ? t.cwd.split(/[\\/]/).pop() : t.title) || t.engine;
const color = (t: Task) => ["error","failed"].includes(t.state) ? "#bf4039" :
  t.state === "running" ? "#111111" : t.state === "idle" ? "#535353" : "#535353";
const tokenCount = (n:number) => n<1000?String(n):Math.round(n/100)/10+"K";
const pct = (t: Task) => Math.min(100, Math.round((t.tokens || 0) * 100 / (t.caps?.tokens || 250000)));
const panel = "rounded-[26px] border border-[#ffffffbb] bg-[#ffffff99]";
const sub = "text-[12px] text-[#535353]";
const input = "h-[46px] rounded-[18px] px-4 text-[14px] text-[#111111] bg-[#ffffffba] border border-[#ffffffac]";

function Gauge(p: { value: number }) {
  const level=new AnimatedValue(0), drift=new AnimatedValue(0);
  const y=level.interpolate({inputRange:[0,100],outputRange:[85,3]});
  const crest=level.interpolate({inputRange:[0,8,92,100],outputRange:[0,4,4,0]});
  const high=y.sub(crest), low=y.add(crest);
  const end=level.mul(Math.PI/50).sub(Math.PI/2);
  // A full wavelength per loop keeps the join invisible, entirely on the native driver.
  const wave=Animated.loop(Animated.timing(drift,{toValue:-88,duration:4200,easing:"linear",frameRate:30}));
  const moving=computed(()=>p.value>0 && p.value<100);
  effect(()=>{void level.timing(p.value,{duration:620,easing:"easeInOut"});});
  effect(()=>{if(moving())void wave.start();else wave.reset();});
  cleanup(()=>{wave.stop();void level.stop();});
  return <View class="items-center justify-center w-[88px] h-[88px]">
    <Canvas class="absolute w-[88px] h-[88px]" draw={c=>{
      const near=p.value>85;
      c.beginPath(); c.arc(44,44,41,0,Math.PI*2); c.fillStyle="#ededed"; c.fill();
      c.strokeStyle="#ffffff"; c.lineWidth=1; c.stroke(); c.save(); c.clip();
      for(const back of [true,false]){
        c.save(); c.translate(back?drift.mul(-1).sub(88):drift,0);
        c.fillStyle=back?"#d8d8d8":near?"#ffd696":"#bfbfbf";
        c.beginPath(); c.moveTo(0,y);
        for(const x of [0,88]){
          c.bezierCurveTo(x+14,high,x+30,high,x+44,y);
          c.bezierCurveTo(x+58,low,x+74,low,x+88,y);
        }
        c.lineTo(176,89); c.lineTo(0,89); c.closePath(); c.fill(); c.restore();
      }
      c.restore();
      c.beginPath(); c.arc(44,44,40,-Math.PI/2,end); c.lineWidth=2;
      c.strokeStyle=near?"#ee9843":"#202020"; c.stroke();
    }}/>
    <Text class="text-[20px] font-semibold text-[#111111]">{p.value+"%"}</Text>
  </View>;
}

function Join() {
  const a=createMotion({enter:{duration:520,keyframes:{translateX:[-17,2,0],scaleX:[1,1.5,1]}}});
  const b=createMotion({enter:{duration:520,keyframes:{translateX:[17,-2,0],scaleX:[1,1.5,1]}}});
  return <View class="flex-row items-center justify-center">
    <View class="w-2 h-2 rounded-full bg-[#c1c1c1]" style={a.style}/>
    <View class="w-2 h-2 rounded-full bg-white" style={b.style}/>
  </View>;
}

let wsClose=()=>{};
function App() {
  const env=process.env;
  const connecting=signal(true), output=signal<Output>({}), quietWave=signal(true);
  const online=signal(false), error=signal(""), page=signal<Page>("new"), tasks=signal<Task[]>([]);
  const primary=signal(""), secondary=signal(""), filter=signal(""), sidebar=signal(true), inspector=signal(true);
  const memory=signal<Memory>({ram:0,commit:0}), history=signal<HistoryPage>({rows:[],trash:false,note:""}), toolsEnabled=signal(false), loggedHandoffs=signal(false), confirm=signal("");
  const pending=signal<Candidate[]>([]),warning=signal(""),today=signal(-1);
  const windowWidth=signal(1260), narrow=computed(()=>windowWidth()<1100);
  const tight=computed(()=>page()==="terminal" && windowWidth()<1240);
  const slot=signal({x:0,width:0});
  const capsuleWidth=computed(()=>Math.min(slot().width,narrow()?138:188));
  const order=signal<string[]>([]),pin=signal(""),compact=signal(false),groups=signal<Record<string,string>>({}),group=signal("");
  const studio=signal(false);
  let initial:SavedLayout={},restoreView:SavedLayout|undefined;
  let origin:{x:number;y:number}|undefined;
  const connections=signal<Connection[]>([]), savedEngine=signal("");
  const palette=signal(false),focus=signal(false),hits=signal<Hit[]>([]),bindings=signal({...keys});
  const clipImage=signal<{id:string;url:string}|null>(null);
  const paste=signal<{id:string;text:string}|null>(null);
  let recent:string[]=[];
  let previous:Page="new";
  const engine=signal("codex"), cwd=signal(env.SEAM_DESKTOP_CWD||""), name=signal("");
  const defaults=signal<Settings>({auto:true,limit:5,goal:"",goalEnabled:false,softCalls:0,softTokens:0});
  const setup=signal(draftOf(defaults()));
  let receivedDefaults=false,fleet=false;
  const record=signal(""), recordTitle=signal(""), trailId=signal(""), archivedTrail=signal(false);
  const headReview=signal<{sid:string;head:string;text:string}|null>(null);
  const lessons=signal({cwd:"",text:""});
  const engineering=signal(false), workflows=signal(false), comparison=signal({id:"",text:""});
  let skillToken="",lastDeveloper="";
  const plan=signal(emptyPlan()), modern=signal(false), groupsInfo=signal<GroupInfo[]>([]);
  const planning=signal(""), suggestion=signal(""), notebook=signal<string[]>([]), creating=signal(false);
  const count=computed(()=>taskCount(plan(),engine()));
  const advanced=signal(false), template=signal(""), draftDirty=signal(false);
  const testCommand=signal(""),armCommand=signal("");
  const reviewData=signal<Review|null>(null);
  const profile=signal(""),profileDraft=signal(""),report=signal<Report|null>(null),probe=signal<Probe|null>(null),night=signal(false),queuePaused=signal(false);
  const mode=signal("shared"), after=signal<string[]>([]);
  const form=computed(()=>({plan:plan(),engine:engine(),name:name(),cwd:cwd(),mode:mode(),setup:setup(),profile:profile(),command:testCommand()}));
  let saveTimer=0;
  function clearPlan(){
    skillToken="";clearTimeout(saveTimer);draftDirty.set(false);
    plan.set(emptyPlan());testCommand.set("");armCommand.set("");after.set([]);suggestion.set("");planning.set("");advanced.set(false);
  }
  effect(()=>{
    const data=form();
    clearTimeout(saveTimer);
    if(draftDirty() && modern() && online())saveTimer=setTimeout(()=>send("notebook",{data}),500);
  });
  function saveTemplate(){
    if(!template().trim()){error.set("请先输入模板名称");return;}
    send("notebook",{name:template().trim(),data:form()});template.set("");
  }
  function launch(){
    if(creating()||!online())return;
    error.set("");
    if(!fleet){error.set("请在空闲时更新后台");return;}
    const data=buildBatch(plan(),engine());
    if(typeof data==="string"){error.set(data);return;}
    const ai=aiEngine(engine());
    const settings=ai?parseDraft(setup()):{};
    if(typeof settings==="string"){advanced.set(true);error.set(settings);return;}
    if(!engineering()&&(data.learn||data.reuse||data.ranking||data.nativeReview||data.skills.length||Object.keys(data.budget).length)){error.set("所选工作流功能需要新版后台");return;}
    if(!workflows()&&(data.strict||data.workflow||data.rules||data.race)){
      error.set("旧后台不支持工作流，请在任务结束后重启后台");return;
    }
    if(data.strict&&mode()==="shared"){error.set("单路验收需要独立工作树或独立环境");return;}
    const command=mode()!=="shared"&&!data.race?testCommand().trim():"";
    const base={testCommand:command,engine:engine(),cwd:cwd().trim(),title:name().trim(),settings,
      profile:ai?profile():"",mode:mode(),after:after()};
    if(!base.cwd){error.set("请先选择工作目录");return;}
    const inherit=plan().inherit&&mode()!=="shared"&&(after().length>0||data.serial||data.jobs.some(j=>j.needs.length));
    if(!modern() && (inherit||data.jobs.some(j=>j.prompt.includes("\n")||j.engine!==engine()||j.needs.length)||
        data.parallelism!==0||data.finish)){
      error.set("当前后台仅支持旧版分工。等待任务结束并重启后台后可用新版，草稿会保留在当前窗口。");return;
    }
    const payload=modern()?{...base,...data,inherit}:{...base,count:data.count,serial:data.serial,prompts:data.jobs.map(j=>j.prompt).join("\n")};
    const check=JSON.stringify(payload);
    if((command||data.strict||data.count>1||data.jobs[0].prompt)&&armCommand()!==check){armCommand.set(check);return;}
    armCommand.set("");creating.set(true);send("new",payload);
  }
  const current=computed(()=>tasks().find(t=>t.id===primary()));
  const visible=computed(()=>[primary(),secondary()].filter(Boolean));
  const ordered=computed(()=>{
    const rank=new Map(order().map((id,i)=>[id,i]));
    return [...tasks()].sort((a,b)=>(rank.get(a.id)??Infinity)-(rank.get(b.id)??Infinity));
  });
  const filtered=computed(()=>ordered().filter(t=>(title(t)+t.engine+t.cwd).toLowerCase().includes(filter().toLowerCase())
    && (!group() || groups()[t.id]===group())));
  const needsHelp=(t:Task)=>!!t.loop || !!t.attention || !!t.conflicts?.length || !!t.gitError || ["waiting","error","failed"].includes(t.state);
  const summary=computed(()=>ordered().map(t=>({...t,title:title(t),warning:needsHelp(t)})));
  const screens=new Map<string,TerminalRef>(), sizes=new Map<string,{cols:number;rows:number}>();
  const connected=new Set<string>();
  const overview=signal(true), paused=signal(false);
  const outputs=new Map<string, Tile["output"]>();
  const stateLabel=(t:Task)=>!online()?"已断线":sessionLimit(t)?"已达会话上限":t.turnReviewPending?"短任务待复核":t.state==="waiting" && t.checkState==="requested"?"待验收":t.state==="idle" && output()[t.id]?"有输出":states[t.state]||t.state;
  const tiles=computed<Tile[]>(()=>filtered().map(t=>{
    const detail=isAI(t)
      ?"第 "+t.part+" 段   ·   上下文 "+pct(t)+"%   ·   "+(t.calls||0)+" 次请求"
      :engineInfo(t.engine)[1]+"    ·    "+(t.cwd.split(/[\\/]/).pop()||t.cwd);
    return {id:t.id,title:title(t),engine:t.engine,state:()=>stateLabel(t),detail:tileDetail(t,detail),
      retrying:t.state==="retrying",
      warning:needsHelp(t),
      fallback:t.notice||(["queued","starting"].includes(t.state)?states[t.state]:"等待终端输出…"),
      output:outputs.get(t.id)!};
  }));
  let subscribed="";
  const joining=signal("");
  let ws: WebSocket|undefined, retry=0, closed=false, first=true, joinTimer=0;

  const shared=signal(false), activityTarget=signal("");
  const feed=signal<Feed>({rows:[],cursor:0,persisted:true,watches:[]});
  const notifications=signal(0);
  function activity(id=""){activityTarget.set(id);go("activity");send("activity");}
  const outstanding=new Set<string>();
  function send(type:string, fields:Record<string,unknown>={}) {
    if (ws?.readyState!==1 || (type!=="hello" && !online())) {
      if(!["watch","view","resize","layout"].includes(type)) error.set("已断线，本次操作未发送");
      return;
    }
    const receipt=["accept_short","extend_budget","check_lane","cancel_lane","new","restore","action","stop","retry","retry_swap","integrate","trash_sessions","restore_sessions","save_connection"].includes(type)
      ?Date.now().toString(36)+"-"+Math.random().toString(36).slice(2):undefined;
    if(receipt) outstanding.add(receipt);
    const target=fields.id&&["accept_short","stop","action","check_lane","extend_budget","retry_swap","withdraw"].includes(type)
      ?tasks().find(t=>t.id===fields.id):undefined;
    ws.send(JSON.stringify({type,revision:target?.revision,part:target?.part,...fields,receipt}));
  }
  function saveLayout(fields:SavedLayout){
    if(studio())send("layout",fields);
  }
  function applyLayout(s:SavedLayout){
    quietWave.set(s.quietWave??true);
    sidebar.set(s.sidebar??true);inspector.set(s.inspector??true);paused.set(!!s.paused);
    overview.set(s.overview??true);compact.set(!!s.compact);pin.set(s.pin||"");
    order.set(s.order||[]);groups.set(s.groups||{});
  }
  function move(from:string,to:string){
    const ids=ordered().map(t=>t.id);
    const next=reorder(ids,from,to);
    order.set(next);saveLayout({order:next});
  }
  function split(id:string){
    secondary.set(secondary()===id?"":id);
    saveLayout({primary:primary(),secondary:secondary(),terminal:true});
  }
  function review(){go("recovery");send("recovery");}
  function subscribe() {
    const ids=visible();
    if(!online() || ids.some(id=>!screens.has(id)) || ids.join("/")===subscribed) return;
    subscribed=ids.join("/");
    for(const id of connected)if(!ids.includes(id))connected.delete(id);
    send("view",{ids});
    for (const id of ids) if (sizes.has(id)) send("resize",{id,...sizes.get(id)});
  }
  function openTrail(id:string, archived=false){
    trailId.set(id);archivedTrail.set(archived);recordTitle.set("执行记录");record.set("读取中…");
    go("record");send("trail",{id});
  }
  function openTask(id:string,x?:number,y?:number) {
    if (!id) return;
    origin=x!==undefined && y!==undefined?{x,y}:undefined;
    recent=[id,...recent.filter(i=>i!==id)];
    if(id===secondary())secondary.set(primary());
    lastDeveloper=tasks().find(t=>t.id===id)?.reviewOf||"";
    primary.set(id); page.set("terminal"); confirm.set(""); error.set("");
    saveLayout({primary:id,secondary:secondary(),terminal:true});
    setTimeout(()=>screens.get(id)?.focus(),60);
  }
  // The page stays mounted once opened, so switching tabs never reloads it.
  const siteOpen=signal(false);
  let readSite:ReadSite|undefined;
  /** Read the Pirten page, opening it behind the current one if nobody has yet. */
  const site:ReadSite=async to=>{
    siteOpen.set(true);
    for(let i=0;!readSite&&i<30;i++)await new Promise<void>(done=>{setTimeout(done,500);});
    if(!readSite)throw new Error("Pirten 页没能打开，请在 Seam 里点开看看");
    return readSite(to);
  };
  function go(next:Page) {
    focus.set(false);
    if(next==="settings"){
      if(page()!=="settings") previous=page();
      savedEngine.set("");profileDraft.set(profile());probe.set(null);connections.set([]);send("connections",{profile:profile()});
    }
    confirm.set(""); error.set(""); page.set(next);if(next==="pirten")siteOpen.set(true);
    if(next==="studio" && !first && !restoreView && tasks().length) saveLayout({terminal:false});
    if(next==="acceptance")send("acceptance");
    if(next==="night" || next==="new" || next==="settings")send("report");
    if(next==="history") send("history");
  }
  function updateTasks(rows:Task[]){
    const ids=new Set(rows.map(t=>t.id));
    for(const id of outputs.keys()) if(!ids.has(id)) outputs.delete(id);
    for(const t of rows) if(!outputs.has(t.id)) outputs.set(t.id,signal(""));
    tasks.set(rows);
    if (first || restoreView) {
      const s=restoreView||initial;
      if(s.primary && ids.has(s.primary)){
        primary.set(s.primary);
        secondary.set(s.secondary && ids.has(s.secondary)?s.secondary:"");
      }
      if(rows.length)page.set(s.terminal && primary()?"terminal":"studio");
      first=false;restoreView=undefined;
    }
    if (primary() && !ids.has(primary()) && lastDeveloper && ids.has(lastDeveloper)){
      primary.set(lastDeveloper);secondary.set("");
    }
    lastDeveloper=rows.find(t=>t.id===primary())?.reviewOf||"";
    if (secondary() && !tasks().some(t=>t.id===secondary())) secondary.set("");
    if (primary() && !rows.some(t=>t.id===primary())) {
      primary.set(secondary());secondary.set("");if(!primary() && (page()==="terminal" || page()==="record")) go(rows.length?"studio":"new");
    }
  }
  const syncNote=signal("");
  async function readLocal(signal:AbortSignal, id?:string){
    const response=await fetch("http://127.0.0.1:"+env.SEAM_DESKTOP_PORT+"/control",{
      method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+env.SEAM_DESKTOP_KEY},
      body:JSON.stringify({type:id?"get":"list",id,source:"cli",actor:"Seam Desktop"}),signal,redirect:"error"
    });
    if(!response.ok)throw Error();
    return response.json();
  }
  const feedHealth=taskFeed(async signal=>{
    const data=await readLocal(signal);
    if(!Array.isArray(data.tasks))throw Error();
    const known=new Map(tasks().map(t=>[t.id,t]));
    // A newly opened window may never have received a full snapshot. Restore
    // the plan once so verification keeps its reviewer and confirmation rules.
    return Promise.all((data.tasks as Task[]).map(async t=>{
      const old=known.get(t.id);
      const info=old?.plan && old.sid===t.sid?old:await readLocal(signal,t.id);
      return {...t,plan:info.plan,goal:info.goal??""} as Task;
    }));
  },rows=>{
    output.set({});
    updateTasks(rows);
  },text=>syncNote.set(text));
  const poll=setInterval(()=>{if(online() && shared())void feedHealth.check();},2000);
  cleanup(()=>clearInterval(poll));
  function message(raw:string) {
    const m=JSON.parse(raw);
    if(m.receipt)outstanding.delete(m.receipt);
    if (m.type==="defaults") {
      feedHealth.pushed();
      shared.set(!!m.sharedControl);
      engineering.set(!!m.engineering);workflows.set(!!m.workflows);modern.set(!!m.batchV2);fleet=!!m.fleet;loggedHandoffs.set(!!m.loggedHandoffs);toolsEnabled.set(!!m.providerTools && !!m.historyTools);
      if(first)bindings.set({...keys,...m.shortcuts});
      studio.set(!!m.studio);pending.set([]);
      if(first){initial=m.layout||{};applyLayout(initial);}
      defaults.set({...defaults(),...m.settings});
      if(!receivedDefaults) setup.set(draftOf(defaults()));
      receivedDefaults=true;
      connecting.set(false); online.set(true); error.set(""); subscribe();
      if(m.batchV2)send("notebook");
      send("report");if(page()==="history") send("history",{trash:history().trash});if(page()==="settings") send("connections",{profile:profile()});
    } else if(m.type==="site"){
      void site({path:m.path as string,click:m.click as string})
        .then(value=>send("site_text",{request:m.request,...value}),e=>send("site_text",{request:m.request,error:String((e as Error).message||"")}));
    } else if(m.type==="notebook"){
      notebook.set(m.names);
      if(m.draft){
        const d=m.draft;
        clearPlan();plan.set({...emptyPlan(),...d.plan});engine.set(d.engine);cwd.set(d.cwd);name.set(d.name);
        mode.set(d.mode);profile.set(d.profile);setup.set(d.setup);testCommand.set(d.command);
        advanced.set(true);draftDirty.set(true);
      }
    } else if(m.type==="suggestion" && planning()===m.token){
      planning.set("");if(m.error)error.set(m.error);else suggestion.set(m.text);
    } else if(m.type==="pulse"){
      output.set(m.lanes);
    } else if(m.type==="activity"){feed.set(m);
    } else if(m.type==="wakeups"){send("activity");
    } else if (m.type==="tasks") {
      notifications.set(m.notifications||0);
      if(shared()&&page()==="activity"&&m.activityCursor!==feed().cursor)send("activity");
      feedHealth.pushed();
      night.set(!!m.night);queuePaused.set(!!m.pausedQueue);
      groupsInfo.set(m.batches||[]);memory.set(m.memory);warning.set(m.warning||"");today.set(m.today||0);
      updateTasks(m.tasks);
    } else if(m.type==="recovery"){
      headReview.set(null);pending.set(m.rows);
      if(m.started.length){
        applyLayout(m.layout);group.set("");filter.set("");restoreView=m.layout;
        if(m.started.some((id:string)=>tasks().some(t=>t.id===id))){
          const s:SavedLayout=m.layout;
          if(s.primary && tasks().some(t=>t.id===s.primary)){
            primary.set(s.primary);secondary.set(s.secondary && tasks().some(t=>t.id===s.secondary)?s.secondary:"");
          }
          page.set(s.terminal && primary()?"terminal":"studio");restoreView=undefined;
        }
      }
    } else if(m.type==="inspect_head"){headReview.set(m);
    } else if (m.type==="draft"){
      engine.set(m.engine);cwd.set(m.cwd);name.set(m.title+" · 接手");setup.set({...setup(),goal:m.goal,goalEnabled:true});
      clearPlan();mode.set("shared");advanced.set(true);go("new");
    } else if(m.type==="trail"&&m.id===trailId()&&recordTitle()==="执行记录"){record.set(m.text);
    } else if(m.type==="candidate"&&comparison().id===m.id){comparison.set(m);
    } else if(m.type==="skill"&&m.token===skillToken){
      skillToken="";
      const keep=plan().skills.filter(s=>s.path!==m.skill.path);
      if(keep.length>=12){error.set("每批最多 12 个技能");return;}
      plan.set({...plan(),skills:[...keep,m.skill]});draftDirty.set(true);error.set("");
    } else if(m.type==="lessons"&&m.cwd===cwd()){
      lessons.set({cwd:m.cwd,text:m.text||"当前目录暂无自动经验"});error.set("");
    } else if(m.type==="experience"&&m.cwd===cwd()){
      if(m.action==="read"&&m.rules){plan.set({...plan(),rules:m.rules});draftDirty.set(true);}
      error.set(m.message);
    } else if (m.type==="acceptance"){reviewData.set(m);
    } else if (m.type==="report"){report.set(m);
    } else if (m.type==="probe"){probe.set(m);
    } else if (m.type==="matches") {
      if(m.reset) hits.set([]);else hits.update(a=>[...a,...m.lines.map((line:string)=>({id:m.id,line}))]);
    } else if (m.type==="connections") {
      if((m.profile||"")!==profile())return;
      connections.set([]);savedEngine.set(m.saved);probe.set(null);connections.set(m.rows);
    } else if (m.type==="preview") {
      outputs.get(m.id)?.set(m.text);
    } else if (m.type==="created") {
      if(creating()){
        if(modern())send("notebook",{data:null});
        creating.set(false);clearPlan();name.set("");setup.set(draftOf(defaults()));
      }
      group.set("");if(m.batch) {overview.set(true);saveLayout({overview:true,terminal:false});filter.set("");go("studio");} else openTask(m.id);
      if(studio() && pending().length)send("recovery");
    } else if (m.type==="history") history.set({rows:m.rows,trash:!!m.trash,note:m.note||""});
    else if (m.type==="error") {creating.set(false);error.set(m.message);}
    else if (m.type==="record" && m.id===primary()) record.set(m.text);
    else if (m.type==="snapshot" || m.type==="data") {
      const term=screens.get(m.id);
      if (!term || !visible().includes(m.id)) return;
      if (m.type==="snapshot") {
        if (connected.has(m.id) && m.part>1) {
          joining.set(m.id); clearTimeout(joinTimer); joinTimer=setTimeout(()=>joining.set(""),1250);
        }
        term.reset(); connected.add(m.id);
      }
      if (connected.has(m.id)) term.write(m.data);
    }
  }
  function connect() {
    if (!env.SEAM_DESKTOP_PORT || !env.SEAM_DESKTOP_KEY) {
      connecting.set(false);error.set("请从项目目录运行 seam desktop 连接后台"); return;
    }
    ws=new WebSocket("ws://127.0.0.1:"+env.SEAM_DESKTOP_PORT+"/desktop");
    ws.onopen=()=>send("hello",{key:env.SEAM_DESKTOP_KEY,workspace:env.SEAM_DESKTOP_CWD,pulse:true});
    ws.onmessage=e=>message(String(e.data));
    ws.onerror=e=>error.set(e.message);
    ws.onclose=()=>{feedHealth.pushed();creating.set(false);planning.set("");online.set(false);connections.set([]);probe.set(null);today.set(-1);connecting.set(false);output.set({}); subscribed=""; connected.clear();first=true;
      if(!closed) { error.set((outstanding.size?"有操作尚未确认，请核对，未自动重发。":"")+"正在重连，当前画面已暂停。若后台已退出，请重新打开 Seam 核对工作区。"); retry=setTimeout(connect,2000); }
    };
  }
  effect(()=>{visible();subscribe();});
  wsClose=()=>{feedHealth.pushed();closed=true;clearTimeout(retry);clearTimeout(joinTimer);ws?.close();};
  cleanup(wsClose);
  connect();

  const rail=computed(()=>railWidth(sidebar(),focus()));
  function toggleSidebar(){
    LayoutAnimation.configureNext({duration:370,update:{type:"spring",springDamping:.92}});
    sidebar.update(v=>!v);
    saveLayout({sidebar:sidebar()});
  }
  const back=()=>primary()?openTask(primary()):go(tasks().length?"studio":"new");
  async function previewClipboard(){
    const id=primary();
    if(!id || page()!=="terminal"){error.set("请先进入目标终端");return;}
    try{
      const pic=await Clipboard.readImage();
      if(pic){clipImage.set({id,url:pic.url});return;}
      const text=await Clipboard.readText();
      if(text)paste.set({id,text});
    }catch{error.set("无法读取剪贴板，请检查系统权限");}
  }
  async function sendImage(){
    const item=clipImage();if(!item)return;
    clipImage.set(null);
    try {
      const bytes=new Uint8Array(await (await fetch(item.url)).arrayBuffer());
      if(bytes.length>8*1024*1024){error.set("图片超过 8 MiB，请拖入本机文件");return;}
      let encoded="";
      for(let i=0;i<bytes.length;i+=12288)encoded+=btoa(String.fromCharCode(...bytes.subarray(i,i+12288)));
      if(!connected.has(item.id))throw Error();
      send("image",{id:item.id,data:encoded});
    }catch{error.set("截图未发送，可拖入本机图片文件");}
  }
  function pick(key:string){
    if(key==="palette"){palette.update(v=>!v);return;}
    palette.set(false);
    if(key.startsWith("task/"))return openTask(key.slice(5));
    if(key.startsWith("slot"))return openTask(ordered()[Number(key.slice(4))]?.id||"");
    if(key==="image"){void previewClipboard();return;}
    if(key==="sidebar")return toggleSidebar();
    if(key==="recovery")return review();
    if(key==="recent")return openTask(recent.find(id=>id!==primary() && tasks().some(t=>t.id===id))||"");
    if(key==="help")return openTask(nextAlert(summary(),primary()));
    if(key==="left"||key==="right")return screens.get(key==="left"?primary():secondary())?.focus();
    if(key==="focus"){if(primary()){openTask(primary());focus.update(v=>!v);}return;}
    if(key==="editor"||key==="cursor"){if(current())send("editor",{id:primary(),editor:key==="cursor"?"cursor":"code"});return;}
    if(key==="git"){if(current()){recordTitle.set("Git  /  文件与差异");record.set("读取中…");go("record");send("git",{id:primary()});}return;}
    if(key==="studio")overview.set(true);
    go(key as Page);
  }
  const menu=computed(()=>[
    ...Object.entries(commands).filter(([id])=>!id.startsWith("slot") && id!=="palette").map(([id,label])=>({id,label,shortcut:bindings()[id],group:"操作"})),
    ...ordered().map((t,i)=>({id:"task/"+t.id,label:title(t),keywords:[t.cwd,t.engine,t.branch||""],group:"任务",shortcut:bindings()["slot"+i]}))
  ]);
  effect(()=>{
    const unbind:(()=>void)[]=[];
    for(const [id,key] of Object.entries(bindings())){
      if(!key || !(id in keys))continue;
      try{unbind.push(keymap.bind(key,()=>pick(id)));}catch{error.set("快捷键不可用  "+key);}
    }
    cleanup(()=>unbind.forEach(f=>f()));
  });

  function action(which:string,arg=""){send("action",{id:primary(),name:which,arg});}
  function read(part:number,transcript=false) {
    recordTitle.set("第 "+part+" 段  /  "+(transcript?"会话记录":"交接卡"));
    record.set("读取中…"); go("record"); send("read",{id:primary(),part,transcript});
  }
  function TerminalPane(p:{id:string}) {
    const id=p.id;
    const from=origin;
    const motion=createMotion({enter:{keyframes:{scale:[from? .62:1,1],opacity:[.55,1]},spring}});
    const task=computed(()=>tasks().find(t=>t.id===id));
    cleanup(()=>{screens.delete(id);sizes.delete(id);connected.delete(id);});
    return <View onDrop={e=>{if(typeof e.value==="string" && e.value!==primary() && tasks().some(t=>t.id===e.value))split(e.value);}}
      onFileDrop={e=>paste.set({id,text:e.uris.map(s=>JSON.stringify(decodeURIComponent(s.replace(/^file:\/{3}/,"")))).join(" ")})}
      class="flex-1 min-w-0 rounded-[28px] bg-[#111111] overflow-hidden"
      style={{...motion.style,transformOrigin:from?[Math.max(0,from.x-(sidebar()?260:36)),Math.max(0,from.y-78)]:"center"}}>
      <View class="flex-row h-[48px] items-center px-4 gap-3 bg-[#202020]" onPress={e=>{if(e.clickCount===2){secondary.set("");openTask(id);focus.update(v=>!v);}}}>
        <Text class="text-[13px] text-[#ededed]">{task()?engineInfo(task()!.engine)[1]:"…"}</Text>
        <Text style={{numberOfLines:1}} class="flex-1 text-[12px] text-[#c1c1c1]">{task()?.cwd||""}</Text>
        <If when={joining()===id}><Join/></If>
        <If when={(task()?.part||0)>1}><Text class="text-[12px] text-[#ededed]">{"第 "+task()!.part+" 段"}</Text></If>
        <If when={secondary()!==""}><Button label="独显" run={()=>{secondary.set("");openTask(id);}}/></If>
      </View>
      <If when={task()?.state==="queued" || task()?.state==="starting"}><View class="px-4 py-2"><Text class="text-[13px] text-[#ededed]">{task()?.state==="queued"?"正在排队":"正在连接原生终端…"}</Text></View></If>
      <If when={task()?.notice}><Text class="text-[#f0cc9a] px-4 py-2 text-[12px]">{task()?.notice}</Text></If>
      <If when={task()?.plan?.port}><Text class="px-4 py-1 text-[12px] text-[#cccccc]">{(task()?.branch||"准备工作树")+"    ·    PORT "+task()?.plan?.port+"    ·    "+(task()?.changed||0)+" 个文件"}</Text></If>
      <If when={task()?.conflicts?.length || task()?.gitError}><Text class="px-4 text-[12px] text-[#ffca95]">{task()?.gitError||"共同修改    "+task()?.conflicts?.join("    ")}</Text></If>
      <If when={workflows()&&!secondary()}>
        <View class="flex-row items-center gap-2 px-4 py-1">
          <If when={shared()}><Button tight label="协作" run={()=>activity(id)}/></If>
          <If when={!task()?.reviewOf}><Button tight label="执行记录" run={()=>openTrail(id)}/></If>
          <If when={task()?.reviewId}><Button tight label="查看审查终端" run={()=>openTask(task()!.reviewId!)}/></If>
          <If when={task()?.reviewOf}><Button tight label="返回开发任务" run={()=>openTask(task()!.reviewOf!)}/>
            <Text class="text-[12px] text-[#dedede]">独立审查中 · 仅供查看，原任务可取消</Text></If>
          <If when={task()?.plan?.strict&&!!task()?.pid}>
            <Button tight label={task()?.state==="checking"?"取消验收":confirm()==="verify-"+id?"确认验收并消耗额度":task()?.checkState && task()?.checkState!=="requested"?"重新验收":"开始验收"}
              run={()=>{
                if(task()?.state==="checking"){send("cancel_lane",{id});return;}
                if(task()?.plan?.reviewer&&confirm()!=="verify-"+id){confirm.set("verify-"+id);return;}
                confirm.set("");send("check_lane",{id});
              }}/>
          </If>
          <Text class="text-[12px] text-[#dedede]">{(task()?.plan?.workflow||"")+(task()?.plan?.reviewer?"   审查 "+(task()?.reviewUsed||0)+" 次":"")+(task()?.plan?.repairs?"   返工 "+(task()?.repairsUsed||0)+"/"+task()?.plan?.repairs:"")}</Text>
        </View>
      </If>
      <If when={task()?.budgetSummary}>
        <View class="flex-row items-center gap-2 px-4 py-1 flex-wrap">
          <Text class="text-[12px] text-[#dedede]">{task()?.budgetSummary}</Text>
          <If when={!!task()?.budgetKey&&!!task()?.budgetStep}>
            <Button tight label={confirm()==="extra-"+id+task()?.budgetKey?"确认追加 "+task()?.budgetStep:"追加"+({calls:"本路请求",batch:"整批请求",tokens:"Token",amount:"费用"} as Record<string,string>)[task()?.budgetKey||""]+"预算"} run={()=>{
              const key=task()?.budgetKey;
              if(!key)return;
              if(confirm()!=="extra-"+id+key){confirm.set("extra-"+id+key);return;}
              confirm.set("");send("extend_budget",{id,key});
            }}/>
          </If>
        </View>
      </If>
      <If when={task()?.inheritError}><Button label="重新核对前置提交" run={()=>send("recheck",{id})}/></If>
      <If when={task()?.state==="queued" && task()?.plan?.after?.length}><Button label={confirm()==="release-"+id?"确认跳过等待和继承":"解除前置依赖"} run={()=>{
        if(confirm()!=="release-"+id){confirm.set("release-"+id);return;}confirm.set("");send("release",{id});
      }}/></If>
      <If when={task()?.retry}>
        <View class="flex-row items-center px-4 py-1"><Button label="核对并接回原会话" run={()=>send("retry",{id})}/></View>
      </If>
      <If when={task()?.retrySwap}>
        <View class="flex-row items-center px-4 py-1"><Button label="重试启动交接段" run={()=>send("retry_swap",{id})}/></View>
      </If>
      <If when={sessionLimit(task())}>
        <View class="flex-row items-center px-4 py-1 gap-2">
          <Button label={confirm()==="resume-"+id+"-"+task()?.part?"确认换段并继续":"用本地交接记录续接"} run={()=>{
            if(!sessionLimit(task()))return;
            const key="resume-"+id+"-"+task()?.part;
            if(confirm()!==key){confirm.set(key);return;}
            confirm.set("");send("action",{id,name:"new_part"});
          }}/>
          <Text class="text-[12px] text-[#dedede]">已达会话上限，换段会启动新会话。</Text>
        </View>
      </If>
      <If when={showApiSettings(task())}>
        <View class="flex-row items-center px-4 py-1"><Button label="检查 API 设置" run={()=>go("settings")}/></View>
      </If>
      <View class="flex-1 p-[12px]">
        <Terminal ref={r=>{screens.set(id,r);setTimeout(()=>{if(screens.get(id)===r) subscribe();},0);}}
          accessibilityLabel={"终端 "+id} class="flex-1" fontFamily="Consolas" fontSize={14} lineHeight={21}
          palette={{background:"#111111",foreground:"#ededed"}} scrollback={4300}
          onData={({data})=>{
            if(task()?.reviewOf)return;
            // xterm/headless is the canonical responder to device-status queries.
            if(data.length>2 && /[\r\n]/.test(data) && !data.startsWith("\x1b["+"M")){paste.set({id,text:data});return;}
            if(!connected.has(id)){error.set("终端未连接，本次输入未发送");return;}
            if (connected.has(id) && !/^\x1b\[(?:\??\d+;\d+R|[?>][\d;]*c|0n)$/.test(data))
              send("input",{id,text:data});
          }}
          onResize={size=>{if(size.cols<10 || size.rows<3)return;sizes.set(id,size);send("resize",{id,...size});}}/>
      </View>
    </View>;
  }

  function Inspector(p:{task:Task}) {
    const t=()=>p.task;
    const armed=signal(false);
    const draft=signal(draftOf(t()));
    const saved=computed(()=>JSON.stringify([t()?.id,t()?.part,t()?.auto,t()?.limit,t()?.goalEnabled,t()?.goal,t()?.softCalls,t()?.softTokens]));
    const conflict=signal(false);
    let baseline=JSON.stringify(draft()), editingId=t().id;
    function refreshDraft(){
      const next=draftOf(t());
      baseline=JSON.stringify(next);editingId=t().id;
      draft.set(next);conflict.set(false);
    }
    effect(()=>{saved(); untracked(()=>{
      if(!t())return;
      armed.set(false);
      const local=JSON.stringify(draft()), remote=JSON.stringify(draftOf(t()));
      if(t().id!==editingId||local===baseline||local===remote)refreshDraft();
      else conflict.set(remote!==baseline);
    });});
    const dirty=computed(()=>!!t() && JSON.stringify(draft())!==JSON.stringify(draftOf(t())));
    const motion=createMotion({enter:{keyframes:{translateX:[25,0],opacity:[.4,1]},spring}});
    return <Scroll class="w-[254px]" style={{...glass,...motion.style}}>
      <View class="gap-4 p-4">
        <Text class={sub}>当前任务</Text>
        <Text style={{numberOfLines:2}} class="text-[17px] text-[#111111] font-semibold">{title(t())}</Text>
        <If when={!!t().lastActor}><View role="button" onPress={()=>activity(t().id)}>
          <Text class={sub} style={{numberOfLines:2}}>{"最近操作   "+t().lastActor+"   ›"}</Text>
        </View></If>
        <If when={!!t().pendingInstruction||!!t().instructionError}>
          <View class={panel+" gap-2 p-3"}>
            <Text class={sub}>{t().instructionError||("待发送   "+t().pendingInstruction?.actor+"   ·   "+t().pendingInstruction?.chars+" 字")}</Text>
            <Button tight label={t().instructionError?"知道了":"撤回补充指令"} run={()=>send("withdraw",{id:t().id})}/>
          </View>
        </If>
        <Text style={{fontSize:13,color:color(t())}}>{"●  "+stateLabel(t())}</Text>
        <If when={isAI(t())}>
          <View class="flex-row items-center gap-3">
            <Gauge value={pct(t())}/>
            <View class="flex-1 gap-1">
              <Text class={sub}>当前上下文</Text>
              <Text class="text-[15px] text-[#111111]">{tokenCount(t().tokens||0)+" / "+tokenCount(t().caps?.tokens||250000)}</Text>
              <Text class={sub}>{"缓存命中  "+(t().cachedTokens==null?"—":tokenCount(t().cachedTokens!))}</Text>
              <Text class={sub}>{"本段命中率  "+(t().cacheRate==null?"—":Math.round(t().cacheRate!*1000)/10+"%")}</Text>
              <Text class={sub}>{(t().calls||0)+" / "+(t().caps?.calls||100)+" 次请求"}</Text>
            </View>
          </View>
          <View class={panel+" gap-2 p-3"}>
            <Text class={sub}>{"回复 + 工具     "+(t().turnProgress?.logged===false?"—":(t().replies||0)+(t().tools||0))+" / "+(t().turnProgress?.target||16)}</Text>
            <If when={!!t().turnReviewPending}>
              <Text class={sub}>{"还差 "+t().turnProgress?.remaining+" 次，可补充验证。确认短任务会保留真实次数和验收要求。"}</Text>
              <Button label="确认短任务" run={()=>send("accept_short",{id:t().id})}/>
            </If>
            <Text class={sub}>{"会话消息         "+(t().turnProgress?.logged===false?"—":t().users||0)+" / 2"}</Text>
            <If when={t().turnProgress?.logged===false && !!t().calls}>
              <Text class={sub}>正在匹配本路会话记录</Text>
            </If>
            <Text class="text-[11px] text-[#535353]">{"手动提交 "+(t().manual||0)+"   ·   自动发送 "+(t().automatic||0)}</Text>
            <If when={!!t().childCalls}>
              <Text class={sub}>{"本段子进程     "+t().childCalls+" 次请求"}</Text>
              <Text class="text-[11px] text-[#535353]">{"输入 "+(t().childInput||0)+" · 输出 "+(t().childOutput||0)+" tokens"}</Text>
              <Text class="text-[11px] text-[#535353]">计入总用量，不计入主会话交接</Text>
            </If>
            <If when={!!t().agentTurns}><Text class={sub}>{"外部下发         "+t().agentTurns+" 次"}</Text></If>
          </View>
          <If when={sessionLimit(t())}>
            <Text class={sub}>本段已达到上游上限，可用交接记录接续。</Text>
          </If>
          <If when={t().used!==undefined}>
            <Continuation value={draft()} change={v=>draft.set(v)} live={t()}/>
            <If when={dirty()}>
              <If when={conflict()}><Text class={sub}>协作者已更改设置。草稿已保留，可载入最新值或用草稿覆盖。</Text></If>
              <View class="flex-row gap-2">
                <Button hot label={conflict()?"覆盖设置":"应用设置"} run={()=>{
                  const arg=parseDraft(draft());
                  if(typeof arg==="string"){error.set(arg);return;}
                  error.set("");
                  send("action",{id:t().id,name:"configure",arg});
                }}/>
                <Button label={conflict()?"载入最新":"撤销"} run={()=>{error.set("");refreshDraft();}}/>
              </View>
            </If>
          </If>
          <Button label={armed()?"确认手动换段":"请求交接"} run={()=>{
            if(!armed()) {armed.set(true);return;}
            armed.set(false);action("new_part");
          }}/>
          <If when={armed()}>
            <Text class={sub}>手动换段会启动新会话，请先核对上方计数和任务进度。</Text>
            <Button label="取消" run={()=>armed.set(false)}/>
          </If>
          <Text class={sub}>下段配置</Text>
          <Button label={t().model||"默认模型"} run={()=>action("cycle_model")}/>
          <Button label={"思考强度  "+(t().effort||"默认")} run={()=>action("cycle_effort")}/>
          <Each of={Array.from({length:Math.max(0,t().part-1)},(_,i)=>t().part-1-i)}>{part=>
            <View class="flex-row gap-2">
              <Button label={"第 "+part()+" 段"} run={()=>read(part())}/>
              <Button label="记录" run={()=>read(part(),true)}/>
            </View>}
          </Each>
        </If>
        <Button label="查看 Git 变更" run={()=>{recordTitle.set("Git  /  文件与差异");record.set("读取中…");go("record");send("git",{id:primary()});}}/>
        <Text class={sub}>{t().sid||"PID  "+(t().pid||"…")}</Text>
      </View>
    </Scroll>;
  }

  function NewTask() {
    function setDirectory(path:string){
      if(path!==cwd()){
        cwd.set(path);
        armCommand.set("");
      }
    }
    async function chooseDirectory(){
      const path=cwd().trim();
      try{
        const selected=await FileDialog.openFolder({
          title:"选择工作目录",buttonLabel:"选择文件夹",
          directory:/^(?:[a-z]:[\\/]|\\\\)/i.test(path)?path:null
        });
        if(selected)setDirectory(selected);
      }catch{
        error.set("无法打开文件夹选择器，请直接输入或粘贴工作目录。");
      }
    }
    const motion=createMotion({enter:"fadeInUp",duration:270});
    const hasDeps=()=>after().length>0 || (count()>1 && plan().sequence!=="parallel");
    effect(()=>{form();after();untracked(()=>armCommand.set(""));});

    return <View class="flex-1"><Scroll class="flex-1">
      <View class="items-center px-5 py-3">
        <View class="w-full max-w-[768px] gap-[10px] p-[24px]" style={{...glass,...motion.style,borderRadius:38,backgroundColor:"#ffffff86"}}>
          <View class="flex-row items-center gap-2"><Text class="text-[#535353] text-[13px] font-medium">S E A M     /     T E R M I N A L</Text></View>
          <View class="flex-row justify-between items-center">
            <Text class="text-[#111111] text-[30px] font-semibold">新建任务</Text>
            <Button label="API 设置" run={()=>go("settings")}/>
          </View>

          <View class="flex-row flex-wrap justify-between gap-3">
            <Each of={engines}>{row=>
              <Choice name={row()[0]} label={row()[1]} active={engine()===row()[0]} run={()=>{engine.set(row()[0]);plan.set({...plan(),engines:{}});}}/>}
            </Each>
          </View>

          <View class="flex-row items-center h-[46px] rounded-[18px] pr-[6px] bg-[#ffffffba] border border-[#ffffffac]">
            <Input accessibilityLabel="工作目录" placeholder="工作目录" value={cwd()} onChange={e=>setDirectory(e.value)}
              class="flex-1 min-w-0 h-[44px] px-4 text-[14px] text-[#111111]"/>
            <View role="button" accessibilityLabel="选择文件夹" onPress={()=>{void chooseDirectory();}}
              class="flex-row shrink-0 items-center h-[34px] gap-2 px-3 rounded-[13px] bg-[#0000000a] hover:bg-[#00000015] active:bg-[#00000021]"
              style={{cursor:"pointer"}}>
              <Canvas class="w-[18px] h-[18px]" draw={c=>{
                c.strokeStyle="#252525";c.lineWidth=1.45;c.lineJoin="round";
                c.beginPath();c.moveTo(1.5,5);c.quadraticCurveTo(1.5,3,3.5,3);
                c.lineTo(7,3);c.lineTo(9,5);c.lineTo(14.5,5);c.quadraticCurveTo(16.5,5,16.5,7);
                c.lineTo(16.5,13);c.quadraticCurveTo(16.5,15,14.5,15);
                c.lineTo(3.5,15);c.quadraticCurveTo(1.5,15,1.5,13);c.closePath();
                c.moveTo(1.5,7.5);c.lineTo(16.5,7.5);c.stroke();
              }}/>
              <Text class="text-[13px] font-medium text-[#252525]">选择文件夹</Text>
            </View>
          </View>
          <If when={report()?.profiles?.length || profile()}>
            <View class="flex-row gap-2 flex-wrap items-center"><Text class={sub}>API 档案</Text>
              <Each of={["",...(report()?.profiles||[])]}>{n=><Button label={n()||"默认"} hot={profile()===n()} run={()=>profile.set(n())}/>}</Each>
            </View>
          </If>
          <Input accessibilityLabel="任务名称" class={input} placeholder="任务名称（可选）" value={name()} onChange={e=>name.set(e.value)}/>
          <BatchEditor plan={plan()} engine={engine()} change={v=>{plan.set(v);draftDirty.set(true);}}
            planning={!!planning()} suggestion={suggestion()} dismiss={()=>suggestion.set("")}
            accept={()=>{plan.set({...plan(),kind:"split",race:false,text:suggestion(),engines:{},needs:{}});draftDirty.set(true);suggestion.set("");}}
            suggest={()=>{
              if(!online()||planning())return;
              if(!modern()){error.set("请在空闲时重启后台以启用 AI 分工");return;}
              if(!plan().text.trim()){error.set("请先输入要拆分的项目目标");return;}
              const token=String(Date.now());planning.set(token);suggestion.set("");error.set("");
              send("suggest",{engine:engine(),profile:profile(),goal:plan().text,token});
            }}/>
          <View class="flex-row gap-2 flex-wrap items-center">
            <Text class={sub}>工作空间</Text>
            <Each of={[["shared","共享目录"],["worktree","独立工作树"],["isolated","独立环境"]]}>{m=>
              <Button label={m()[1]} hot={mode()===m()[0]} run={()=>mode.set(m()[0])}/>}
            </Each>
          </View>
          <Text class={sub}>{mode()==="shared"?"同一目录的修改互相可见。":"从当前 Git 提交建立独立分支，未提交的修改不会带过去。每路分配 PORT。"+(mode()==="isolated"?"独立临时目录，测试库路径由 SEAM_TEST_DB 提供，项目需读取它。":"")}</Text>
          <If when={mode()==="shared"&&count()>1&&plan().sequence!=="serial"}>
            <Text class={sub}>多路可能同时改写同一个文件。独立工作树可分开开发，完成后再合并。</Text>
          </If>
          <If when={hasDeps()&&mode()!=="shared"}>
            <View class="flex-row gap-2 items-center">
              <Button label="继承前置提交" hot={plan().inherit} run={()=>plan.set({...plan(),inherit:true})}/>
              <Button label="仅等待完成" hot={!plan().inherit} run={()=>plan.set({...plan(),inherit:false})}/>
            </View>
            <Text class={sub}>{plan().inherit?"接收同一仓库的前置分支。未提交或有冲突时暂停。":"仍从创建任务时的提交开始，不带入前置改动。"}</Text>
          </If>
          <If when={aiEngine(engine())&&workflows()}>
            <Workflow lessons={lessons().cwd===cwd()?lessons().text:""} inspect={path=>{skillToken=String(Date.now());send("inspect_skill",{path,token:skillToken});}} engineering={engineering()} plan={plan()} count={count()} shared={mode()==="shared"} switchTree={()=>mode.set("worktree")}
              change={v=>{plan.set({...plan(),...v});draftDirty.set(true);confirm.set("");}}
              remember={action=>{
                if(!cwd().trim()){error.set("请先选择工作目录");return;}
                if(action==="lessons"){send("experience",{cwd:cwd(),action});return;}
                if(action==="clearLessons"){
                  if(confirm()!==action+cwd()){confirm.set(action+cwd());error.set("再次点击清除这个目录的自动经验，手动规则会保留。");return;}
                  confirm.set("");send("experience",{cwd:cwd(),action});return;
                }
                if(confirm()!==action+cwd()){confirm.set(action+cwd());error.set(action==="save"?"再次点击，用当前规则覆盖此目录的项目经验。空内容会删除记录。":"再次点击，用此目录的项目经验替换当前规则。");return;}
                confirm.set("");send("experience",{cwd:cwd(),action,rules:plan().rules});
              }}/>
          </If>
          <If when={!workflows()&&aiEngine(engine())&&plan().kind!=="manual"}>
            <View class="flex-row gap-2 items-center flex-wrap">
              <Button tight hot={plan().finish} label="AI 确认完成" run={()=>plan.set({...plan(),finish:true})}/>
              <Button tight hot={!plan().finish} label="手动确认" run={()=>plan.set({...plan(),finish:false})}/>
              <Text class={sub}>空闲不会放行。完成后可补位，联合验收单独进行。</Text>
            </View>
          </If>
          <View class="flex-row gap-2 flex-wrap items-center">
            <Button label={advanced()?"收起设置":"续接、前置与验收"} run={()=>advanced.update(v=>!v)}/>
            <If when={aiEngine(engine())}><Text class={sub}>{setup().auto?"自动续接 · "+setup().calls+" 次或 "+setup().context+"K":"自动续接已关"}</Text></If>
            <If when={notebook().includes("")}><Button tight label="恢复草稿" run={()=>send("notebook",{load:true})}/></If>
          </View>
          <If when={advanced()}>
          <If when={mode()!=="shared"&&!(aiEngine(engine())&&plan().race)}>
            <Input class={input} placeholder="可选 · 全部完成后自动试合并并运行的可信验收命令" value={testCommand()} onChange={e=>{testCommand.set(e.value);armCommand.set("");}}/>
            <If when={testCommand().trim()}><Text class={sub}>完成后将在集成目录以本机权限执行，关闭窗口仍会运行。可从联合验收页取消等待。</Text></If>
          </If>
          <If when={tasks().length>0}>
            <Text class={sub}>等待这些任务完成后启动（可多选）</Text>
            <Scroll class="max-h-[100px]"><View class="flex-row flex-wrap gap-1">
              <Each of={ordered()} key={t=>t.id}>{t=><Button label={title(t()).slice(0,18)} hot={after().includes(t().id)}
                run={()=>after.update(ids=>ids.includes(t().id)?ids.filter(i=>i!==t().id):[...ids,t().id])}/>}</Each>
            </View></Scroll>
          </If>
          <If when={engines.slice(0,3).some(e=>e[0]===engine())}>
            <Continuation value={setup()} change={v=>setup.set(v)}/>
          </If>
          <If when={modern()}>
            <View class="flex-row gap-2 items-center">
              <Input class={input+" flex-1"} placeholder="模板名（同名会更新）" value={template()} onChange={e=>template.set(e.value)}/>
              <Button label="保存模板" run={saveTemplate}/>
              <Button label="保存草稿" run={()=>send("notebook",{data:form()})}/>
            </View>
            <View class="flex-row gap-2 flex-wrap">
              <Each of={notebook().filter(k=>!!k)}>{k=><View class="flex-row items-center">
                <Button label={k()} run={()=>send("notebook",{name:k(),load:true})}/>
                <Button tight label={confirm()==="del-"+k()?"确认删除":"×"} run={()=>{
                  if(confirm()!=="del-"+k()){confirm.set("del-"+k());return;}
                  send("notebook",{name:k(),data:null});confirm.set("");
                }}/>
              </View>}</Each>
            </View>
          </If>
          </If>
        </View>
      </View>
    </Scroll>
    <View class="items-center px-5 py-2">
      <View class="w-full max-w-[768px] px-4 py-2 rounded-[27px] bg-[#ffffffe8] gap-2">
          <If when={!!armCommand()}>
            <Text class={sub}>{count()+" 路  ·  "+(count()>1?(plan().sequence==="serial"?"串行":plan().sequence==="parallel"?"并行":"依赖调度"):"单任务")+
              (aiEngine(engine())&&plan().kind!=="manual"?"  ·  启动后发送指令并消耗额度":"  ·  等待手动输入")+
              (aiEngine(engine())&&plan().kind!=="manual"&&plan().skills.length?"  ·  已授权读取 "+plan().skills.length+" 个本机技能及附属文件":"")+
              (aiEngine(engine())&&plan().strict?"  ·  每路执行 "+plan().laneCommand.slice(0,90)+(plan().laneCommand.length>90?"…":"")+(plan().reviewer&&plan().kind!=="manual"?"  ·  发送代码给 "+plan().reviewer+" 审查":"")+(plan().kind!=="manual"?"  ·  返工上限 "+plan().repairs:""):"")+
              (aiEngine(engine())&&plan().strict&&plan().kind!=="manual"&&plan().reuse?"  ·  附带项目经验":"")+
              (aiEngine(engine())&&plan().strict&&plan().kind!=="manual"&&plan().reviewer&&plan().nativeReview?"  ·  审查终端可运行本机工具，每次最多 "+plan().reviewCalls+" 次请求，副本中执行 "+(plan().reproduce.trim()||plan().laneCommand).slice(0,100):"")+
              (mode()!=="shared"&&testCommand().trim()&&!plan().race?"  ·  全部完成后执行验收命令":"")}</Text>
          </If>
          <View class="flex-row items-center gap-2 flex-wrap">
            <Button hot label={creating()?"正在创建…":armCommand()?"确认启动 "+count()+" 路":count()>1?"启动 "+count()+" 路任务":aiEngine(engine())&&plan().kind!=="manual"?"启动任务":"打开 "+engineInfo(engine())[1]} run={launch}/>
            <If when={!!armCommand()}><Button label="取消" run={()=>armCommand.set("")}/></If>
            <View class="flex-1"/>
            <Text class={sub}>{count()+" 路  ·  "+(count()>1?(plan().sequence==="serial"?"串行":plan().concurrency==="smart"?"智能并发":plan().concurrency==="fixed"?"同时最多 "+Math.min(count(),Number(plan().slots)||0)+" 路":"并发不限"):engineInfo(engine())[1])+
              (after().length?"   ·   等待 "+after().length+" 个前置任务":"")}</Text>
          </View>
      </View>
    </View>
    </View>;
  }

  function Card(p:{task:Task;index:number}) {
    const t=()=>p.task;
    const move=createMotion({enter:"fadeInUp",duration:250,delay:Math.min(p.index,7)*28});
    return <View style={move.style} class="w-[240px]">
      <View class={panel+" p-4 gap-3 active:scale-95 transition-transform duration-150 hover:bg-[#ffffffd1]"}
        role="button" onPress={()=>openTask(t().id)}>
        <View class="flex-row justify-between">
          <View class="flex-row gap-2 items-center"><Badge size={32} name={t().engine}/><Text class={sub}>{engineInfo(t().engine)[1]}</Text></View>
          <Text style={{fontSize:12,color:color(t())}}>{"●  "+stateLabel(t())}</Text>
        </View>
        <Text style={{numberOfLines:1}} class="text-[16px] font-medium text-[#111111]">{title(t())}</Text>
        <Text style={{numberOfLines:1}} class={sub}>{t().cwd}</Text>
        <View class="h-1 rounded-full bg-[#dfdfdf] overflow-hidden">
          <View class="h-1 rounded-full" style={{width:((isAI(t())?pct(t()):100)+"%") as `${number}%`,backgroundColor:isAI(t())?"#202020":"#dfdfdf"}}/>
        </View>
        <Text class={sub}>{isAI(t())?"第 "+t().part+" 段    ·    上下文 "+pct(t())+"%":"PID   "+(t().pid||"…")}</Text>
        <If when={t().used!==undefined}><Text class={sub}>{(t().goalEnabled?"任务模式":"自由模式")+"    ·    "+(t().auto?"续接 "+t().used+" / "+(t().limit<0?"∞":t().limit):"续接关闭")}</Text></If>
      </View>
    </View>;
  }

  return <View class="flex-1 bg-[#dfdfdf]" onLayout={e=>windowWidth.set(e.bounds.size.width)}><Backdrop/>
    <View class="flex-row items-center h-[78px] px-5 gap-3" style={{zIndex:10}}>
      <View class="flex-row items-center gap-2" style={{width:narrow()?38:tight()?124:196}}>
        <Mark/><If when={!narrow()}><Text class="text-[23px] text-[#111111] font-semibold">Seam</Text></If>
      </View>
      <Nav index={["studio","history","pirten","terminal"].indexOf(page())} terminal={!!current()}
        go={i=>i===3?openTask(primary()):go((["studio","history","pirten"] as const)[i]!)}/>
      <View class="flex-1 min-w-0 h-[40px]" style={{zIndex:20}}
        onLayout={e=>slot.set({x:e.bounds.origin.x,width:e.bounds.size.width})}>
        <View class="absolute top-0 items-center" style={{width:capsuleWidth(),
          left:islandLeft(windowWidth(),rail(),slot().x,slot().width,capsuleWidth())}}>
          <Island items={summary()} online={online()} connecting={connecting()} open={openTask} memory={memory()}
            output={output()} night={night()} paused={queuePaused()} quiet={quietWave()}
            toggle={()=>{quietWave.update(v=>!v);saveLayout({quietWave:quietWave()});}}
            pending={pending().length} review={review} today={today()} narrow={capsuleWidth()<180}/>
        </View>
      </View>
      <If when={page()==="terminal"&&!current()?.reviewOf}>
        <If when={!!current() && isAI(current()!) && !secondary()}><Button tight={tight()} label={inspector()?"收起面板":"任务面板"} run={()=>{inspector.update(v=>!v);saveLayout({inspector:inspector()});}}/></If>
        <If when={!secondary() && !!current()?.pid && (!current()?.plan?.strict||current()?.state==="completed")}><Button tight={tight()} label={confirm()==="done-"+primary()?"确认完成并结束":"完成"} run={()=>{
          if(confirm()!=="done-"+primary())confirm.set("done-"+primary());else{send("stop",{id:primary(),completed:true});confirm.set("");}
        }}/></If>
        <Button tight={tight()} label={confirm()===primary()?"确认结束进程":secondary()?"结束左侧任务":"结束任务"} danger={confirm()===primary()} run={()=>{
          if(confirm()!==primary()) confirm.set(primary()); else {send("stop",{id:primary()});confirm.set("");}
        }}/>
      </If>
      <Button tight={tight()} label="＋ 新建" hot run={()=>go("new")}/>
    </View>
    <If when={syncNote()}><Text class="mx-4 py-2 text-[13px] text-[#9e4131]">{syncNote()}</Text></If>
    <If when={warning() || (online() && (!studio() || !loggedHandoffs() || !modern() || !workflows() || !engineering()) && receivedDefaults)}>
      <Text class="mx-4 py-2 text-[13px] text-[#9e4131]">{warning()||"旧后台仍在运行，部分工作流功能暂不可用。任务结束后关闭所有窗口，等待 90 秒再打开即可启用新版。"}</Text>
    </If>
    <If when={pending().length>0 && (page()==="new" || page()==="history" || page()==="studio")}>
      <View class="flex-row items-center gap-3 mx-4 mb-2 rounded-full bg-[#ffffffaa] pl-4 pr-1 py-1">
        <Text class="flex-1 text-[13px] text-[#202020]">{"上次工作区    ·    "+pending().filter(r=>!r.reason).length+" 路可恢复    "+pending().filter(r=>r.reason).length+" 路需核对"}</Text>
        <Button hot label="查看并恢复" run={review}/>
      </View>
    </If>
    <If when={error()}><Text class="mx-4 py-2 text-[13px] text-[#9e4131]">{error()}</Text></If>
    <View class="flex-1 flex-row gap-3 pr-3">
      <If when={!focus()}>
        <View class="flex-row justify-end overflow-hidden" style={{width:rail()}}>
          <View class="w-[212px] shrink-0 gap-4 p-[13px]" style={glass} accessibilityElementsHidden={!sidebar()}>
            <Input class={input} focusable={sidebar()} placeholder="搜索任务" value={filter()} onChange={e=>filter.set(e.value)}/>
            <View class="flex-row justify-between items-center">
              <Text class={sub}>{"后台任务    "+tasks().length}</Text>
              <If when={!!group()}><View role="button" onPress={()=>group.set("")}><Text class={sub}>清除分组 ×</Text></View></If>
            </View>
            <Scroll class="flex-1">
              <View class="gap-1">
                <Each of={filtered()} key={t=>t.id}>{t=>
                  <View class="flex-row items-center px-2 py-3 rounded-[20px] gap-2" style={{backgroundColor:t().id===primary()?"#ffffffdd":"#ffffff40"}}
                    dragValue={t().id} onDrop={e=>{if(typeof e.value==="string")move(e.value,t().id);}}>
                    <View class="flex-1 flex-row items-center gap-2" onPress={()=>openTask(t().id)} role="button"><Badge name={t().engine} size={28}/><View class="flex-1 gap-1">
                      <Text style={{numberOfLines:1}} class="text-[#111111] text-[13px]">{title(t())}</Text>
                      <Text style={{numberOfLines:1,fontSize:11,color:color(t())}}>{engineInfo(t().engine)[1]+"   ·   "+stateLabel(t())}</Text>
                    </View></View>
                    <If when={page()==="terminal" && t().id!==primary()}>
                      <View onPress={()=>split(t().id)} role="button" accessibilityLabel="分屏">
                        <Text class="p-1 text-[15px] text-[#202020]">{secondary()===t().id?"×":"◫"}</Text>
                      </View>
                    </If>
                  </View>}
                </Each>
              </View>
            </Scroll>
            <If when={page()!=="new"}><Button label="API 设置" run={()=>go("settings")}/></If>
            <Button label="命令面板" run={()=>palette.set(true)}/>
          </View>
          <SidebarHandle expanded={sidebar()} toggle={toggleSidebar}/>
        </View>
      </If>
      <If when={page()==="keys"}>
        <Shortcuts bindings={bindings()} back={back} save={values=>{
          const used=Object.values(values).filter(Boolean);
          if(used.some(k=>!k.includes("+") || ["ctrl+c","ctrl+v","ctrl+d","ctrl+z","alt+f4","ctrl+q"].includes(k)) || new Set(used).size!==used.length){
            error.set("请使用不重复的组合键，保留终端常用按键");return;
          }
          bindings.set(values);send("shortcuts",{values});back();
        }}/>
      </If>
      <If when={page()==="find"}>
        <Finder targets={ordered().filter(t=>isAI(t) && t.state==="idle").map(t=>({id:t.id,title:title(t)}))}
          relay={(id,text)=>{openTask(id);send("relay",{id,text});}} hits={hits()} query={query=>send("search",{query})} open={openTask} back={back}
          link={(id,url)=>send("link",{id,url})} name={id=>tasks().find(t=>t.id===id)?.title||id} editor={(id,location)=>send("editor",{id,location})}
          draft={(id,line)=>{clearPlan();advanced.set(true);cwd.set(tasks().find(t=>t.id===id)?.cwd||cwd());setup.set({...setup(),goalEnabled:true,goal:line});go("new");}}/>
      </If>
      <If when={page()==="recovery"}>
        <Recovery inspect={sid=>send("inspect_head",{sid})} rows={pending()} back={()=>go(tasks().length?"studio":"new")} refresh={()=>send("recovery")}
          restore={sids=>send("restore",{sids})} archive={(sid,completed)=>send("archive",{sid,completed})}/>
      </If>
      <If when={page()==="groups"}>
        <Groups rows={summary()} groups={groups()} save={g=>{groups.set(g);saveLayout({groups:g});}}
          back={()=>go("studio")} show={n=>{group.set(n);filter.set("");go("studio");}}/>
      </If>
      <If when={page()==="settings"}>
        <View class="flex-1">
          <View class="flex-row items-center gap-2 px-5">
            <Text class={sub}>{"档案   "+(profile()||"默认")}</Text>
            <Input class={input+" flex-1"} placeholder="输入档案名，留空回到默认" value={profileDraft()} onChange={e=>profileDraft.set(e.value)}/>
            <Button label="打开或新建" run={()=>{
              profile.set(profileDraft().trim());connections.set([]);savedEngine.set("");probe.set(null);send("connections",{profile:profile()});
            }}/>
          </View>
        <Connections result={probe()} reset={()=>probe.set(null)} probe={(op,fields)=>{
          if(!online() || !toolsEnabled()){
            probe.set({requestId:String(fields.requestId),ok:false,message:"请重新打开新版后台后再测试"});return;
          }
          send(op,{...fields,profile:profile()});
        }} rows={connections()} saved={savedEngine()} save={fields=>{
          if(!online()){error.set("请等待后台重新连接");return;}
          if(!toolsEnabled()){error.set("请先退出旧版后台，再配置档案");return;}
          error.set("");send("save_connection",{...fields,profile:profile()});
        }} back={()=>go((previous==="terminal" || previous==="record") && !current()?"studio":previous)}/>
        </View>
      </If>
      <If when={page()==="activity"}><Activity feed={feed()} target={activityTarget()} tasks={tasks()} send={send} open={openTask} back={back}/></If>
      <If when={page()==="acceptance" && reviewData()}><Acceptance data={reviewData()!} comparison={comparison()} compare={id=>{comparison.set({id,text:"读取中…"});if(id)send("candidate",{id});}} send={send} back={back}/></If>
      <If when={page()==="night" && report()}><Night trail={workflows()?id=>openTrail(id,true):undefined} report={report()!} rows={summary()} open={openTask} back={back} save={options=>send("policy",{options})}/></If>
      <If when={page()==="new"}><NewTask/></If>
      <If when={siteOpen()}><View class="flex-1 min-w-0" style={{display:page()==="pirten"?"flex":"none"}}>
        <Pirten ready={read=>{readSite=read;}}/>
      </View></If>
      <View class="flex-row gap-3 flex-1 min-w-0" style={{display:page()==="terminal"?"flex":"none"}}>
        <Each of={visible()} key={id=>id}>{id=><TerminalPane id={id()}/>}</Each>
        <If when={current() && !current()?.reviewOf && !focus() && inspector() && !secondary() && isAI(current()!)}>
          <Inspector task={current()!}/>
        </If>
      </View>
      <If when={page()==="studio"}>
        <If when={groupsInfo().length>0}><BatchBar groups={groupsInfo()} action={(batch,action)=>send("batch",{batch,action})}/></If>
        <If when={overview() && tasks().length>0}>
          <Wall items={tiles()} online={online()} watch={ids=>send("watch",{ids})} open={openTask}
            paused={paused()} toggle={()=>{paused.update(v=>!v);saveLayout({paused:paused()});}}
            cards={()=>{overview.set(false);saveLayout({overview:false});}} returning={!!origin}
            pin={pin()} fix={id=>{pin.set(id);saveLayout({pin:id});}} move={move}
            compact={compact()} density={()=>{compact.update(v=>!v);saveLayout({compact:compact()});}}
            group={group()} groups={()=>go("groups")}/>
        </If>
        <If when={!overview() || !tasks().length}>
        <Scroll class="flex-1"><View class="gap-5 p-5">
          <View class="flex-row items-center justify-between">
            <Text class="text-[#111111] text-[26px] font-semibold">工作室</Text>
            <If when={tasks().length>0}><Button hot label="并行总览" run={()=>{overview.set(true);saveLayout({overview:true});}}/></If>
          </View>
          <Text class={sub}>{tasks().length?"共 "+tasks().length+" 路    /    工作中 "+tasks().filter(t=>t.state==="running").length+"    /    排队 "+tasks().filter(t=>t.state==="queued").length:"还没有任务。点击右上角「新建」打开终端。"}</Text>
          <View class="flex-row flex-wrap gap-3">
            <Each of={filtered()} key={t=>t.id}>{(t,i)=><Card task={t()} index={i()}/>}</Each>
          </View>
        </View></Scroll>
        </If>
      </If>
      <If when={page()==="history"}>
        <History data={history()} tasks={tasks()} send={send} open={openTask} tools={toolsEnabled()}/>
      </If>
      <If when={page()==="record"}>
        <View class="flex-1 gap-3 p-4">
          <View class="flex-row items-center gap-4">
            <Button label={archivedTrail()&&recordTitle()==="执行记录"?"返回值守":"返回终端"} run={()=>archivedTrail()&&recordTitle()==="执行记录"?go("night"):openTask(primary())}/><Text class="text-[#111111]">{recordTitle()}</Text>
          </View>
          <If when={recordTitle().includes("交接卡")}>
            <View class="flex-row flex-wrap items-center gap-2"><Text class={sub}>从此段拟定接手任务，保留原会话和文件</Text>
              <Each of={engines.slice(0,3)}>{e=><Button label={e()[1]} run={()=>send("fork",{id:primary(),part:Number(recordTitle().split(" ")[1]),engine:e()[0]})}/>}</Each>
            </View>
          </If>
          <Scroll class="flex-1 rounded-xl bg-[#111111]"><Text style={{userSelect:"text"}} class="text-[13px] font-mono p-4 text-[#ededed]">{record()}</Text></Scroll>
        </View>
      </If>
    </View>
    <If when={palette()}><Palette items={menu()} pick={pick} close={()=>{palette.set(false);screens.get(primary())?.focus();}}/></If>
    <If when={headReview()}>
      <View class="absolute inset-0 bg-[#00000055] items-center justify-center" style={{zIndex:95}}>
        <View class="w-[620px] p-5 rounded-[24px] bg-[#fafafa] gap-3">
          <Text class={sub}>{"核对新提交及未提交变更    "+headReview()?.head.split("\n").pop()?.slice(0,12)}</Text>
          <Scroll class="max-h-[300px]"><Text class="text-[13px] text-[#222222]">{headReview()?.text}</Text></Scroll>
          <View class="flex-row gap-2"><Button label="取消" run={()=>headReview.set(null)}/><Button hot label="接受新基线并重新核对" run={()=>send("inspect_head",{sid:headReview()?.sid,head:headReview()?.head})}/></View>
        </View>
      </View>
    </If>
    <If when={clipImage()}>
      <View class="absolute inset-0 bg-[#00000055] items-center justify-center" style={{zIndex:95}}>
        <View class="w-[560px] p-5 rounded-[24px] bg-[#fafafa] gap-3">
          <Text class={sub}>{"截图将保存在本机，路径填入 "+tasks().find(t=>t.id===clipImage()?.id)?.title}</Text>
          <Image src={clipImage()?.url||""} class="w-full h-[290px]" style={{objectFit:"contain"}}/>
          <View class="flex-row gap-2"><Button label="取消" run={()=>clipImage.set(null)}/><Button label="填入图片路径" hot run={()=>{void sendImage();}}/></View>
        </View>
      </View>
    </If>
    <If when={paste()}>
      <View class="absolute inset-0 bg-[#00000055] items-center justify-center" style={{zIndex:95}}>
        <View class="w-[560px] p-5 rounded-[24px] bg-[#fafafa] gap-3">
          <Text class={sub}>确认发送到 {tasks().find(t=>t.id===paste()?.id)?.title}，多行内容可能直接执行</Text>
          <Scroll class="max-h-[260px]"><Text class="text-[13px] text-[#222222]">{paste()?.text.replace(/\x1b\[20[01]~/g,"")}</Text></Scroll>
          <View class="flex-row gap-2"><Button label="取消" run={()=>paste.set(null)}/><Button label="确认发送" hot run={()=>{
            const v=paste();if(v && connected.has(v.id))send("input",v);else error.set("终端断开，内容未发送");paste.set(null);
          }}/></View>
        </View>
      </View>
    </If>
    <View class="flex-row h-[44px] px-5 items-center gap-5">
      <Text style={{fontSize:12,color:online()?"#202020":"#9a4f17"}}>{online()?"●   后台已连接":"○   未连接"}</Text>
      <Text class={sub}>{tasks().length+" 路"}</Text>
      <View role="button" onPress={()=>palette.set(true)}><Text class={sub}>{"命令   "+(bindings().palette||"").toUpperCase()}</Text></View>
      <If when={page()==="terminal"}><View role="button" onPress={()=>pick("focus")}><Text class={sub}>{focus()?"退出专注":"专注"}</Text></View></If>
      <View class="flex-1"/>
      <If when={shared()}><View role="button" onPress={()=>activity()}><Text class={sub}>{"协作动态"+(notifications()?"  ● "+notifications():"")}</Text></View></If>
      <View role="button" onPress={()=>go("acceptance")}><Text class={sub}>联合验收</Text></View>
      <View role="button" onPress={()=>go("night")}><Text class={sub}>{(queuePaused()?"排队已暂停   ":"")+(night()?"● 夜间值守":"值守与摘要")}</Text></View>
      <If when={memory().ram>0}><Text class={sub}>{"物理内存 "+memory().ram+"%       提交量 "+memory().commit+"%"}</Text></If>
    </View>
  </View>;
}

Application.setQuitMode("lastWindowClosed");
mount(()=><Window id="main" title="Seam" defaultSize={{width:1260,height:820}} minSize={{width:900,height:620}} restoreBounds closeOnPress={false} onClosePress={()=>{wsClose(); process.exit(0);}}><App/></Window>);
