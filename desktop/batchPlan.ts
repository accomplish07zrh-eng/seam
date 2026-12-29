export type Distribution = "manual" | "same" | "split";
export type Skill={name:string;description:string;path:string;digest:string;files:number;resources:string[]};
export type Plan = {
  ranking:string;learn:boolean;reuse:boolean;
  nativeReview:boolean;reviewCalls:string;reproduce:string;
  skills:Skill[];
  kind:Distribution; text:string; count:string; sequence:"parallel"|"serial"|"custom";
  concurrency:"smart"|"fixed"|"all"; slots:string; inherit:boolean; finish:boolean;
  workflow:string; rules:string; strict:boolean; laneCommand:string; repairs:string; reviewer:string; reviewLimit:string; race:boolean;
  budget:Record<string,string>;
  engines:Record<number,string>; needs:Record<number,string>;
};
export function emptyPlan():Plan {
  return {kind:"manual",text:"",count:"1",sequence:"parallel",concurrency:"smart",slots:"4",
    ranking:"",learn:false,reuse:false,nativeReview:false,reviewCalls:"30",reproduce:"",skills:[],budget:{},inherit:true,finish:true,engines:{},needs:{},workflow:"",rules:"",strict:false,laneCommand:"",repairs:"0",reviewLimit:"3",reviewer:"",race:false};
}
export function splitTasks(input:string) {
  return input.replace(/\r\n?/g,"\n").trim().split(/\n(?:[^\S\n]*\n)+/).map(t=>t.trim()).filter(Boolean);
}
export const aiEngine=(engine:string)=>["codex","claude","gemini"].includes(engine);
export function taskCount(plan:Plan, engine:string) {
  if(aiEngine(engine) && plan.kind==="split")return splitTasks(plan.text).length;
  const n=Number(plan.count);
  return /^\d+$/.test(plan.count) && Number.isSafeInteger(n)?n:0;
}
export function buildBatch(plan:Plan, engine:string){
  const count=taskCount(plan,engine), ai=aiEngine(engine), kind=ai?plan.kind:"manual";
  if(!count)return kind==="split"?"请先填写任务，空一行可添加下一路":"请填写正整数任务数";
  const texts=kind==="split"?splitTasks(plan.text):[kind==="manual"?"":plan.text.trim()];
  if(kind!=="manual"&&!texts[0])return "请先填写启动指令";
  const serial=count>1 && plan.sequence==="serial";
  const parallelism=count===1||serial||plan.concurrency==="all"?0:plan.concurrency==="smart"?-1:Number(plan.slots);
  if(count>1&&!serial&&plan.concurrency==="fixed"&&(!/^\d+$/.test(plan.slots)||!Number.isSafeInteger(parallelism)||parallelism<1))
    return "同时运行数应为正整数";
  const jobs:{engine:string;prompt:string;needs:number[]}[]=[];
  for(let i=1;i<=count;i++){
    const prompt=kind==="split"?texts[i-1]:texts[0];
    if([...prompt].length>1800||prompt.startsWith("-")||prompt.includes("\0"))return "第 "+i+" 路指令最多 1800 字，不能以减号开头或含空字符";
    const raw=plan.sequence==="custom" && count>1?(plan.needs[i]||"").trim():"";
    const needs=raw?raw.split(/[,\s，、]+/).map(Number):[];
    if(needs.some(n=>!Number.isInteger(n)||n<1||n>=i))return "第 "+i+" 路只能等待编号更小的任务";
    jobs.push({engine:ai&&count>1?plan.engines[i]||engine:engine,prompt,needs:[...new Set(needs)]});
  }
  const assigned=kind!=="manual", strict=!!plan.strict && ai;
  const race=assigned && !!plan.race;
  if(race&&(!strict||kind!=="same"||count<2||plan.sequence!=="parallel"))return "多方案对比需要统一指令、至少两路并行和单路验收";
  if(strict&&!plan.laneCommand.trim())return "请填写单路验收命令";
  if(strict&&assigned&&!/^(?:[0-9]|10)$/.test(plan.repairs))return "每路自动返工次数应为 0 至 10";
  if(strict&&assigned&&plan.reviewer&&(!/^\d+$/.test(plan.reviewLimit)||!Number.isSafeInteger(Number(plan.reviewLimit))))return "自动审查上限应为非负整数";
  if(assigned&&plan.workflow==="自定义"&&!plan.rules.trim())return "请输入或导入工作流规则";
  if(assigned&&[...plan.rules].length>6000)return "工作流规则最多 6000 字";
  const budget:Record<string,number>={};
  if(ai)for(const [k,v] of Object.entries(plan.budget||{})){
    if(!v)continue;
    if(!/^\d+$/.test(v)||Number(v)>1e12)return "预算请填非负整数，留空表示不限";
    if(Number(v)>0&&(k!=="batch"||count>1))budget[k]=Number(v);
  }
  const nativeReview=!!(strict&&assigned&&plan.reviewer&&plan.nativeReview);
  if(nativeReview&&(!/^\d+$/.test(plan.reviewCalls)||Number(plan.reviewCalls)<1||Number(plan.reviewCalls)>90))
    return "每次审查终端请求上限为 1 至 90";
  return {ranking:race?plan.ranking:"",learn:strict&&assigned&&plan.learn,reuse:strict&&assigned&&plan.reuse,
    nativeReview,reviewCalls:nativeReview?Number(plan.reviewCalls):30,reproduce:nativeReview?plan.reproduce.trim():"",
    skills:assigned?plan.skills:[],budget,count,jobs,serial,parallelism,finish:assigned&&(strict||plan.finish),
    workflow:assigned?plan.workflow:"",rules:assigned?plan.rules.trim():"",strict,race,
    laneCommand:strict?plan.laneCommand.trim():"",repairs:strict&&assigned?Number(plan.repairs):0,
    reviewLimit:strict&&assigned&&plan.reviewer?Number(plan.reviewLimit):0,reviewer:strict&&assigned?plan.reviewer:""};
}
