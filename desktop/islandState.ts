export type Row = {
  id:string; title:string; state:string; notice?:string; rss?:number; warning:boolean;
  permission?:boolean; inFlight?:boolean; conflicts?:string[]; gitError?:string;
};
type RequestStatus = {state:string; http?:number; notice?:string; calls?:number; limitReached?:boolean};

export function tileDetail(t:RequestStatus & {conflicts?:string[]; gitError?:string; attention?:boolean}, fallback:string) {
  const conflict=t.conflicts?.length?"共同修改 · "+t.conflicts[0]:"";
  const notice=t.attention || ["error","failed","retrying","waiting","cooldown"].includes(t.state) ? t.notice : "";
  return [notice,t.gitError,conflict].filter(Boolean).join("  ·  ") || fallback;
}

export function sessionLimit(t?:RequestStatus) {
  if(!t || t.state!=="error") return false;
  // Older brokers only expose the HTTP code, request count and stop notice.
  return t.limitReached ?? (t.http===400 && ((t.calls||0)>=100 || /上游已停止本段|本段已到上游上限/.test(t.notice||"")));
}

export function showApiSettings(t?:RequestStatus) {
  return !!t && !sessionLimit(t) && (t.http===401 || t.http===403 || /密钥|接口权限/.test(t.notice||""));
}

export type Output = Record<string,number>;
export type Mode = "offline"|"connecting"|"idle"|"ready"|"request"|"output"|"busy"|
  "rolling"|"permission"|"attention"|"pressure"|"paused"|"done";

type Status = {mode:Mode; text:string; active?:number};
type Input = {
  online:boolean; connecting:boolean; items:Row[]; output:Output;
  pressure?:boolean; pending:number; paused:boolean; night:boolean; joined:boolean;
};

export function status(p:Input):Status {
  if (!p.online) return p.connecting ? {mode:"connecting",text:"连接中"} : {mode:"offline",text:"已断线"};
  const count=(state:string)=>p.items.filter(t=>t.state===state).length;
  const errors=count("failed")+count("error");
  const permission=p.items.filter(t=>t.permission && t.state==="waiting").length;
  const alerts=p.items.filter(t=>t.warning).length;
  const working=p.items.filter(t=>t.inFlight || t.state==="running").length;
  const active=p.items.filter(t=>p.output[t.id]);
  if(p.pressure)return {mode:"pressure",text:"内存紧张"};
  if(errors)return {mode:"attention",text:errors+" 异常"};
  if(permission)return {mode:"permission",text:permission+" 待确认"};
  if(alerts)return {mode:"attention",text:alerts+" 待处理"};
  if(count("rolling"))return {mode:"rolling",text:count("rolling")+" 交接中"};
  if(p.joined)return {mode:"done",text:"交接成功"};
  if(p.paused && count("queued"))return {mode:"paused",text:"排队暂停"};
  if(count("cooldown"))return {mode:"paused",text:count("cooldown")+" 冷却"};
  if(count("retrying"))return {mode:"request",text:count("retrying")+" 路重试中"};
  if(active.length){
    const intensity=active.reduce((sum,t)=>sum+p.output[t.id],0);
    return {mode:intensity>=3?"busy":"output",text:active.length+" 路有输出",active:active.length};
  }
  if(working)return {mode:"request",text:working+" 工作中"};
  if(count("starting"))return {mode:"connecting",text:count("starting")+" 启动中"};
  if(count("queued"))return {mode:"paused",text:count("queued")+" 排队"};
  if(p.pending)return {mode:"attention",text:p.pending+" 待核对"};
  if(p.items.length && count("completed")===p.items.length)return {mode:"done",text:"全部完成"};
  if(p.items.length)return {mode:"ready",text:"已就绪"};
  return {mode:"idle",text:p.night?"值守中":"已连接"};
}

export function nextAlert(items:Row[],current:string){
  const start=items.findIndex(t=>t.id===current);
  for(let i=1;i<=items.length;i++){
    const t=items[(start+i)%items.length];
    if(t.warning)return t.id;
  }
  return "";
}

// Heights in logical pixels. Each native loop returns to its first value.
export function wave(mode:Mode, bar:number){
  const high=[7,13,10,15,7][bar];
  const loop=(duration:number,points:number[])=>({duration,points:[...points,points[0]]});
  switch(mode){
    case "offline": return loop(0,[2]);
    case "paused": return loop(0,[bar%2?12:3]);
    case "done": return loop(0,[[4,7,11,15,18][bar]]);
    case "idle": return loop(3600,[high*.65,high*.88,high*1.12,high*.82]);
    case "ready": return loop(2600,[high*.7,bar%2?6:11,high,bar%2?11:5]);
    case "attention": return loop(2100,[4,high+2,5,4,4,4]);
    case "pressure": return loop(1600,[5,17,17,6,5,5]);
    case "permission": return loop(2200,[4,high+3,5,high+3,4,4,4,4,4,4]);
    case "connecting":
    case "request":
    case "rolling":
      return loop(mode==="rolling"?880:1550,Array.from({length:9},(_,i)=>
        [mode==="rolling"?19:14,9,5][Math.abs(i-bar-2)]??3));
    case "output":
    case "busy":{
      const peaks=[5,14,7,18,8,12,4,10,17,6,12];
      return loop(mode==="busy"?1160:1560,peaks.map((_,i)=>
        peaks[(i+bar*3)%peaks.length]*(mode==="busy"?1:.74)));
    }
  }
}
