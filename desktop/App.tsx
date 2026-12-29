import { Acceptance, type Review } from "./Acceptance";
import { Night, type Report } from "./Night";
import { Palette, Shortcuts, Finder, commands, keys, type Hit } from "./Tools";
import { Backdrop, Button, Badge, Choice, glass, Mark, Nav, SidebarHandle, spring } from "./Flow";
import { Clipboard, Image, LayoutAnimation, Animated, AnimatedValue, Canvas, cleanup, computed, createMotion, effect, keymap, mount, Scroll, signal, Text, untracked, View } from "nsh";
import { Input, Terminal, type TerminalRef } from "nsh/base";
import { Application, FileDialog, Window } from "nsh/desktop";
import process from "process";
import { Wall, type Tile } from "./Wall";
import { nextAlert, type Output } from "./islandState";
import { Island, type Memory } from "./Island";
import { Groups, Recovery, type Candidate, type SavedLayout } from "./Workspace";
import { islandLeft, railWidth, reorder } from "./layout";
import { Connections, type Connection } from "./Connections";

import { Continuation, draftOf, parseDraft, type Settings } from "./Continuation";

type Task = Settings & {
  loop?:boolean;cost?:number;errors?:number;attempts?:number;cpu?:number;children?:number;programs?:string[];ready?:boolean;
  plan?:{mode?:string;port?:number;after?:string[];root?:string};branch?:string;conflicts?:string[];changed?:number;gitError?:string;
  id: string; sid?: string; engine: string; title: string; label: string; cwd: string;
  state: string; notice?: string; attention?:boolean; retry?:boolean; retrySwap?:boolean; pid?: number; rss?:number; part: number; used: number;
  calls: number; tokens: number; replies: number; tools: number; automatic: number;
  manual: number; users: number; model: string; effort: string;
};
type History = { session_id: string; engine: string; title: string; cwd: string; updated_at: string;status?:string;
                 latest_part_index: number; active_elsewhere: boolean };
type Page = "new" | "studio" | "terminal" | "history" | "record" | "settings" | "recovery" | "groups" | "keys" | "find" | "night" | "acceptance";
const engines = [
  ["codex", "Codex"], ["claude", "Claude Code"],
  ["gemini", "Gemini CLI"], ["powershell", "PowerShell"],
  ["cmd", "CMD"], ["wsl", "WSL"],
];
const states: Record<string,string> = { completed:"已完成",waiting: "待处理", running: "工作中", idle: "就绪", rolling: "正在交接",
  starting: "启动中", queued: "排队中", failed: "启动失败", error: "请求异常", cooldown: "等待重试" };
const engineInfo = (e: string) => engines.find(r => r[0] === e) || [e,e];
const isAI = (t: Task) => ["codex", "claude", "gemini"].includes(t.engine);
const title = (t: Task) => t.label || (t.title === "新会话" ? t.cwd.split(/[\\/]/).pop() : t.title) || t.engine;
const color = (t: Task) => ["error","failed"].includes(t.state) ? "#bf4039" :
  t.state === "running" ? "#111111" : t.state === "idle" ? "#535353" : "#535353";
const pct = (t: Task) => Math.min(100, Math.round((t.tokens || 0) / 2500));
const panel = "rounded-[26px] border border-[#ffffffbb] bg-[#ffffff99]";
const sub = "text-[12px] text-[#535353]";
const input = "h-[46px] rounded-[18px] px-4 text-[14px] text-[#111111] bg-[#ffffffba] border border-[#ffffffac]";

function Gauge(p: { value: number }) {
  const y=new AnimatedValue(85);
  effect(()=>{void y.spring(85-p.value*.82,{stiffness:140,damping:14});});
  return <View class="items-center justify-center w-[88px] h-[88px]">
    <Canvas class="absolute w-[88px] h-[88px]" draw={c=>{
      const v=p.value;
      c.beginPath(); c.arc(44,44,41,0,Math.PI*2); c.fillStyle="#ededed"; c.fill();
      c.strokeStyle="#ffffff"; c.lineWidth=1; c.stroke(); c.clip();
      c.fillStyle=v>85?"#ffd696":"#c1c1c1";
      c.beginPath(); c.moveTo(0,y); c.bezierCurveTo(35,Animated.add(y,-11),55,Animated.add(y,12),88,y);
      c.lineTo(88,89); c.lineTo(0,89); c.closePath(); c.fill();
      c.beginPath(); c.arc(44,44,40,-Math.PI/2,Math.PI*(v/50-.5)); c.lineWidth=2;
      c.strokeStyle=v>85?"#ee9843":"#202020"; c.stroke();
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
  const memory=signal<Memory>({ram:0,commit:0}), history=signal<History[]>([]), confirm=signal("");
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
  const defaults=signal<Settings>({auto:true,limit:5,goal:"",goalEnabled:false,softCalls:85,softTokens:215000});
  const setup=signal(draftOf(defaults()));
  let receivedDefaults=false,fleet=false;
  const record=signal(""), recordTitle=signal(""), search=signal("");
  const headReview=signal<{sid:string;head:string;text:string}|null>(null);
  const prompts=signal(""),dispatchNow=signal(false);
  const testCommand=signal(""),armCommand=signal("");
  const reviewData=signal<Review|null>(null);
  const profile=signal(""),profileDraft=signal(""),report=signal<Report|null>(null),probe=signal(""),night=signal(false),queuePaused=signal(false);
  const batch=signal("1"), mode=signal("shared"), serial=signal(false), after=signal<string[]>([]);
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
  const stateLabel=(t:Task)=>!online()?"已断线":t.state==="idle" && output()[t.id]?"有输出":states[t.state]||t.state;
  const tiles=computed<Tile[]>(()=>filtered().map(t=>{
    const detail=isAI(t)
      ?"第 "+t.part+" 段   ·   上下文 "+pct(t)+"%   ·   "+(t.calls||0)+" 次请求"
      :engineInfo(t.engine)[1]+"    ·    "+(t.cwd.split(/[\\/]/).pop()||t.cwd);
    return {id:t.id,title:title(t),engine:t.engine,state:()=>stateLabel(t),detail:t.conflicts?.length?"共同修改 · "+t.conflicts[0]:needsHelp(t)&&t.notice?t.notice:detail,
      warning:needsHelp(t),
      fallback:t.notice||(["queued","starting"].includes(t.state)?states[t.state]:"等待终端输出…"),
      output:outputs.get(t.id)!};
  }));
  let subscribed="";
  const joining=signal("");
  let ws: WebSocket|undefined, retry=0, closed=false, first=true, joinTimer=0;

  const outstanding=new Set<string>();
  function send(type:string, fields:Record<string,unknown>={}) {
    if (ws?.readyState!==1 || (type!=="hello" && !online())) {
      if(!["watch","view","resize","layout"].includes(type)) error.set("已断线，本次操作未发送");
      return;
    }
    const receipt=["new","restore","action","stop","retry","retry_swap","integrate"].includes(type)
      ?Date.now().toString(36)+"-"+Math.random().toString(36).slice(2):undefined;
    if(receipt) outstanding.add(receipt);
    ws.send(JSON.stringify({type,...fields,receipt}));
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
  function openTask(id:string,x?:number,y?:number) {
    if (!id) return;
    origin=x!==undefined && y!==undefined?{x,y}:undefined;
    recent=[id,...recent.filter(i=>i!==id)];
    if(id===secondary())secondary.set(primary());
    primary.set(id); page.set("terminal"); confirm.set(""); error.set("");
    saveLayout({primary:id,secondary:secondary(),terminal:true});
    setTimeout(()=>screens.get(id)?.focus(),60);
  }
  function go(next:Page) {
    focus.set(false);
    if(next==="settings"){
      if(page()!=="settings") previous=page();
      savedEngine.set("");profileDraft.set(profile());probe.set("");send("connections",{profile:profile()});
    }
    confirm.set(""); error.set(""); page.set(next);
    if(next==="studio" && !first && !restoreView && tasks().length) saveLayout({terminal:false});
    if(next==="acceptance")send("acceptance");
    if(next==="night" || next==="new" || next==="settings")send("report");
    if(next==="history") send("history");
  }
  function message(raw:string) {
    const m=JSON.parse(raw);
    if(m.receipt)outstanding.delete(m.receipt);
    if (m.type==="defaults") {
      fleet=!!m.fleet;
      if(first)bindings.set({...keys,...m.shortcuts});
      studio.set(!!m.studio);pending.set([]);
      if(first){initial=m.layout||{};applyLayout(initial);}
      defaults.set({...defaults(),...m.settings});
      if(!receivedDefaults) setup.set(draftOf(defaults()));
      receivedDefaults=true;
      connecting.set(false); online.set(true); error.set(""); subscribe();
      send("report");if(page()==="settings") send("connections",{profile:profile()});
    } else if(m.type==="pulse"){
      output.set(m.lanes);
    } else if (m.type==="tasks") {
      const ids=new Set(m.tasks.map((t:Task)=>t.id));
      for(const id of outputs.keys()) if(!ids.has(id)) outputs.delete(id);
      for(const t of m.tasks) if(!outputs.has(t.id)) outputs.set(t.id,signal(""));
      night.set(!!m.night);queuePaused.set(!!m.pausedQueue);
      tasks.set(m.tasks); memory.set(m.memory);warning.set(m.warning||"");today.set(m.today||0);
      if (first || restoreView) {
        const s=restoreView||initial;
        if(s.primary && ids.has(s.primary)){
          primary.set(s.primary);
          secondary.set(s.secondary && ids.has(s.secondary)?s.secondary:"");
        }
        if(m.tasks.length)page.set(s.terminal && primary()?"terminal":"studio");
        first=false;restoreView=undefined;
      }
      if (secondary() && !tasks().some(t=>t.id===secondary())) secondary.set("");
      if (primary() && !m.tasks.some((t:Task)=>t.id===primary())) {
        primary.set(secondary());secondary.set("");if(!primary() && (page()==="terminal" || page()==="record")) go(m.tasks.length?"studio":"new");
      }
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
      mode.set("shared");batch.set("1");after.set([]);go("new");
    } else if (m.type==="acceptance"){reviewData.set(m);
    } else if (m.type==="report"){report.set(m);
    } else if (m.type==="probe"){probe.set(m.message);
    } else if (m.type==="matches") {
      if(m.reset) hits.set([]);else hits.update(a=>[...a,...m.lines.map((line:string)=>({id:m.id,line}))]);
    } else if (m.type==="connections") {
      connections.set(m.rows);savedEngine.set(m.saved);
    } else if (m.type==="preview") {
      outputs.get(m.id)?.set(m.text);
    } else if (m.type==="created") {
      prompts.set("");dispatchNow.set(false);testCommand.set("");after.set([]); name.set(""); setup.set(draftOf(defaults())); batch.set("1"); group.set("");if(m.batch) {overview.set(true);saveLayout({overview:true,terminal:false});filter.set("");go("studio");} else openTask(m.id);
      if(studio() && pending().length)send("recovery");
    } else if (m.type==="history") history.set(m.rows);
    else if (m.type==="error") error.set(m.message);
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
    ws.onclose=()=>{online.set(false);today.set(-1);connecting.set(false);output.set({}); subscribed=""; connected.clear();first=true;
      if(!closed) { error.set((outstanding.size?"有操作尚未确认，请核对，未自动重发。":"")+"正在重连，当前画面已暂停。若后台已退出，请重新打开 Seam 核对工作区。"); retry=setTimeout(connect,2000); }
    };
  }
  effect(()=>{visible();subscribe();});
  wsClose=()=>{closed=true;clearTimeout(retry);clearTimeout(joinTimer);ws?.close();};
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
      <If when={task()?.state==="queued" && task()?.plan?.after?.length}><Button label="解除前置依赖" run={()=>send("release",{id})}/></If>
      <If when={task()?.retry}>
        <View class="flex-row items-center px-4 py-1"><Button label="核对并接回原会话" run={()=>send("retry",{id})}/></View>
      </If>
      <If when={task()?.retrySwap}>
        <View class="flex-row items-center px-4 py-1"><Button label="重试启动交接段" run={()=>send("retry_swap",{id})}/></View>
      </If>
      <If when={task()?.state==="error" || task()?.notice?.includes("密钥")}>
        <View class="flex-row items-center px-4 py-1"><Button label="检查 API 设置" run={()=>go("settings")}/></View>
      </If>
      <View class="flex-1 p-[12px]">
        <Terminal ref={r=>{screens.set(id,r);setTimeout(()=>{if(screens.get(id)===r) subscribe();},0);}}
          accessibilityLabel={"终端 "+id} class="flex-1" fontFamily="Consolas" fontSize={14} lineHeight={21}
          palette={{background:"#111111",foreground:"#ededed"}} scrollback={4300}
          onData={({data})=>{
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
    const saved=computed(()=>JSON.stringify([t()?.id,t()?.auto,t()?.limit,t()?.goalEnabled,t()?.goal,t()?.softCalls,t()?.softTokens]));
    effect(()=>{saved(); untracked(()=>{if(t()) {armed.set(false);draft.set(draftOf(t()));}});});
    const dirty=computed(()=>!!t() && JSON.stringify(draft())!==JSON.stringify(draftOf(t())));
    const motion=createMotion({enter:{keyframes:{translateX:[25,0],opacity:[.4,1]},spring}});
    return <Scroll class="w-[254px]" style={{...glass,...motion.style}}>
      <View class="gap-4 p-4">
        <Text class={sub}>当前任务</Text>
        <Text style={{numberOfLines:2}} class="text-[17px] text-[#111111] font-semibold">{title(t())}</Text>
        <Text style={{fontSize:13,color:color(t())}}>{"●  "+stateLabel(t())}</Text>
        <If when={isAI(t())}>
          <View class="flex-row items-center gap-3">
            <Gauge value={pct(t())}/>
            <View class="gap-2">
              <Text class={sub}>当前上下文</Text>
              <Text class="text-[15px] text-[#111111]">{Math.round((t().tokens||0)/1000)+"K / 250K"}</Text>
              <Text class={sub}>{(t().calls||0)+" / 100 次请求"}</Text>
            </View>
          </View>
          <View class={panel+" gap-2 p-3"}>
            <Text class={sub}>{"回复 + 工具     "+((t().replies||0)+(t().tools||0))+" / 16"}</Text>
            <Text class={sub}>{"手动提交         "+(t().manual||0)+" / 2"}</Text>
            <Text class="text-[11px] text-[#535353]">{"本机估计   ·   自动发送 "+(t().automatic||0)+" 条"}</Text>
          </View>
          <If when={t().used!==undefined}>
            <Continuation value={draft()} change={v=>draft.set(v)} live={t()}/>
            <If when={dirty()}>
              <View class="flex-row gap-2">
                <Button hot label="应用设置" run={()=>{
                  const arg=parseDraft(draft());
                  if(typeof arg==="string"){error.set(arg);return;}
                  error.set("");
                  send("action",{id:t().id,name:"configure",arg});
                }}/>
                <Button label="撤销" run={()=>{error.set("");draft.set(draftOf(t()));}}/>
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
    return <Scroll class="flex-1">
      <View class="items-center px-5 py-3">
        <View class="w-full max-w-[768px] gap-[10px] p-[24px]" style={{...glass,...motion.style,borderRadius:38,backgroundColor:"#ffffff86"}}>
          <View class="flex-row items-center gap-2"><Text class="text-[#535353] text-[13px] font-medium">S E A M     /     T E R M I N A L</Text></View>
          <View class="flex-row justify-between items-center">
            <Text class="text-[#111111] text-[30px] font-semibold">新建终端</Text>
            <Button label="API 设置" run={()=>go("settings")}/>
          </View>

          <View class="flex-row flex-wrap justify-between gap-3">
            <Each of={engines}>{row=>
              <Choice name={row()[0]} label={row()[1]} active={engine()===row()[0]} run={()=>engine.set(row()[0])}/>}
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
          <View class="flex-row gap-2 flex-wrap">
            <Each of={[["shared","共享目录"],["worktree","独立工作树"],["isolated","独立环境"]]}>{m=>
              <Button label={m()[1]} hot={mode()===m()[0]} run={()=>mode.set(m()[0])}/>}
            </Each>
            <Button label={serial()?"依次启动":"并行启动"} run={()=>serial.update(v=>!v)}/>
          </View>
          <Text class={sub}>{mode()==="shared"?"同一目录的修改互相可见。":"从当前 Git 提交建立独立分支，未提交的修改不会带过去。每路分配 PORT。"+(mode()==="isolated"?"独立临时目录，测试库路径由 SEAM_TEST_DB 提供，项目需读取它。":"")}</Text>
          <If when={mode()!=="shared"}>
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
            <View class="flex-row items-center gap-2">
              <Button label={dispatchNow()?"已启用逐路分工":"逐路分工"} hot={dispatchNow()} run={()=>{dispatchNow.update(v=>!v);armCommand.set("");}}/>
              <Text class={sub}>{dispatchNow()?"每路一行，启动后发送。会消耗额度，自动指令不计入真人提交。":"打开后手动输入指令。沿用本机权限，请选择可信目录。"}</Text>
            </View>
            <If when={dispatchNow()}>
              <Input multiline class="h-[108px] p-3 rounded-[17px] bg-[#ffffffcc] text-[14px] text-[#171717]" placeholder="每行对应一路，请在下方填入相同路数" value={prompts()} onChange={e=>{prompts.set(e.value);armCommand.set("");}}/>
            </If>
          </If>
          <View class="flex-row gap-2">
            <Button hot label={armCommand()?"确认创建并执行":"打开 "+engineInfo(engine())[1]} run={()=>{
              if (!online()) return;
              if(!fleet){error.set("需要先退出旧版后台，避免使用错误的工作目录或 API 配置");return;}
              const n=Number(batch());
              if (!Number.isSafeInteger(n)||n<1) {error.set("并行数请输入正整数");return;}
              error.set("");
              const settings=engines.slice(0,3).some(e=>e[0]===engine())?parseDraft(setup()):{};
              if(typeof settings==="string"){error.set(settings);return;}
              if(!receivedDefaults && "limit" in settings){error.set("请先关闭旧版窗口，待旧后台退出后重新打开");return;}
              const command=mode()!=="shared"?testCommand().trim():"";
              const lines=dispatchNow() && "limit" in settings?prompts().trim():"";
              if(dispatchNow() && "limit" in settings && lines.split(/\r?\n/).filter(s=>s.trim()).length!==n){error.set("每路一条指令，行数需要与并行数一致");return;}
              const check=JSON.stringify([command,lines,cwd(),name(),n,engine(),mode(),profile(),settings,after(),serial()]);
              if((command||lines) && check!==armCommand()){armCommand.set(check);return;}
              armCommand.set("");
              send("new",{prompts:lines,testCommand:command,engine:engine(),cwd:cwd().trim(),title:name().trim(),settings,count:n,profile:engines.slice(0,3).some(e=>e[0]===engine())?profile():"",mode:mode(),serial:serial(),after:after()});
            }}/>
            <Button label="恢复历史任务" run={()=>go("history")}/>
            <View class="flex-1"/>
            <View class="flex-row items-center gap-2">
              <Text class={sub}>并行</Text>
              <Input accessibilityLabel="并行数" class="w-[64px] h-[36px] px-3 rounded-full text-[#202020] bg-[#ffffff99]" value={batch()} onChange={e=>batch.set(e.value)}/>
              <Text class={sub}>路</Text>
            </View>
          </View>
        </View>
      </View>
    </Scroll>;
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
      <Nav index={["studio","history","terminal"].indexOf(page())} terminal={!!current()}
        go={i=>i===2?openTask(primary()):go(i===0?"studio":"history")}/>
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
      <If when={page()==="terminal"}>
        <If when={!!current() && isAI(current()!) && !secondary()}><Button tight={tight()} label={inspector()?"收起面板":"任务面板"} run={()=>{inspector.update(v=>!v);saveLayout({inspector:inspector()});}}/></If>
        <If when={!secondary() && !!current()?.pid}><Button tight={tight()} label={confirm()==="done-"+primary()?"确认完成并结束":"完成"} run={()=>{
          if(confirm()!=="done-"+primary())confirm.set("done-"+primary());else{send("stop",{id:primary(),completed:true});confirm.set("");}
        }}/></If>
        <Button tight={tight()} label={confirm()===primary()?"确认结束进程":secondary()?"结束左侧任务":"结束任务"} danger={confirm()===primary()} run={()=>{
          if(confirm()!==primary()) confirm.set(primary()); else {send("stop",{id:primary()});confirm.set("");}
        }}/>
      </If>
      <Button tight={tight()} label="＋ 新建" hot run={()=>go("new")}/>
    </View>
    <If when={warning() || (online() && !studio() && receivedDefaults)}>
      <Text class="mx-4 py-2 text-[13px] text-[#9e4131]">{warning()||"当前连接的是旧版后台。任务结束后关闭所有窗口，等待 90 秒再打开可启用工作区恢复。"}</Text>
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
          draft={(id,line)=>{cwd.set(tasks().find(t=>t.id===id)?.cwd||cwd());setup.set({...setup(),goalEnabled:true,goal:line});go("new");}}/>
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
              profile.set(profileDraft().trim());connections.set([]);probe.set("");send("connections",{profile:profile()});
            }}/>
          </View>
          <Text class={sub+" px-5"}>{probe()}</Text>
        <Connections probe={engine=>{probe.set("正在测试…");send("probe",{profile:profile(),engine});}} rows={connections()} saved={savedEngine()} save={fields=>{
          if(!online()){error.set("请等待后台重新连接");return;}
          if(!fleet){error.set("请先退出旧版后台，再配置档案");return;}
          error.set("");savedEngine.set("");send("save_connection",{...fields,profile:profile()});
        }} back={()=>go((previous==="terminal" || previous==="record") && !current()?"studio":previous)}/>
        </View>
      </If>
      <If when={page()==="acceptance" && reviewData()}><Acceptance data={reviewData()!} send={send} back={back}/></If>
      <If when={page()==="night" && report()}><Night report={report()!} rows={summary()} open={openTask} back={back} save={options=>send("policy",{options})}/></If>
      <If when={page()==="new"}><NewTask/></If>
      <View class="flex-row gap-3 flex-1 min-w-0" style={{display:page()==="terminal"?"flex":"none"}}>
        <Each of={visible()} key={id=>id}>{id=><TerminalPane id={id()}/>}</Each>
        <If when={current() && !focus() && inspector() && !secondary() && isAI(current()!)}>
          <Inspector task={current()!}/>
        </If>
      </View>
      <If when={page()==="studio"}>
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
        <View class="flex-1 gap-4 p-5">
          <Text class="text-[24px] text-[#111111] font-semibold">历史会话</Text>
          <Input class={input} value={search()} onChange={e=>search.set(e.value)} placeholder="按名称、目录或完整会话 ID 查找"/>
          <Scroll class="flex-1"><View class="gap-2">
            <Each of={history().filter(h=>(h.title+h.cwd+h.session_id).toLowerCase().includes(search().toLowerCase()))} key={h=>h.session_id}>{h=>
              <View class={panel+" p-4 gap-3 flex-row items-center"}>
                <View class="flex-1 gap-2">
                  <Text class="text-[14px] text-[#111111]" style={{numberOfLines:1}}>{(h().status==="completed"?"已完成   ":h().status==="discarded"?"已废弃   ":h().status==="closed"?"已关闭   ":"")+h().title}</Text>
                  <Text class={sub}>{h().cwd+"   ·   "+h().engine+"    第 "+h().latest_part_index+" 段"}</Text>
                  <Text class={sub}>{h().session_id+"   "+h().updated_at.slice(0,16)}</Text>
                </View>
                <Button label={h().active_elsewhere?"占用中":tasks().some(t=>t.sid===h().session_id)?"进入":"恢复"} run={()=>{
                  const t=tasks().find(t=>t.sid===h().session_id);
                  if(t) openTask(t.id); else if(!h().active_elsewhere) send("new",{sid:h().session_id});
                }}/>
              </View>}
            </Each>
            <If when={!history().length}><Text class={sub}>没有已保存的 AI 会话</Text></If>
          </View></Scroll>
        </View>
      </If>
      <If when={page()==="record"}>
        <View class="flex-1 gap-3 p-4">
          <View class="flex-row items-center gap-4">
            <Button label="返回终端" run={()=>openTask(primary())}/><Text class="text-[#111111]">{recordTitle()}</Text>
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
      <View role="button" onPress={()=>go("acceptance")}><Text class={sub}>联合验收</Text></View>
      <View role="button" onPress={()=>go("night")}><Text class={sub}>{(queuePaused()?"排队已暂停   ":"")+(night()?"● 夜间值守":"值守与摘要")}</Text></View>
      <If when={memory().ram>0}><Text class={sub}>{"物理内存 "+memory().ram+"%       提交量 "+memory().commit+"%"}</Text></If>
    </View>
  </View>;
}

Application.setQuitMode("lastWindowClosed");
mount(()=><Window id="main" title="Seam" defaultSize={{width:1260,height:820}} minSize={{width:900,height:620}} restoreBounds closeOnPress={false} onClosePress={()=>{wsClose(); process.exit(0);}}><App/></Window>);
