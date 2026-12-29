export type Distribution = "manual" | "same" | "split";
export type Plan = {
  kind:Distribution; text:string; count:string; sequence:"parallel"|"serial"|"custom";
  concurrency:"smart"|"fixed"|"all"; slots:string; inherit:boolean; finish:boolean;
  engines:Record<number,string>; needs:Record<number,string>;
};
export function emptyPlan():Plan {
  return {kind:"manual",text:"",count:"1",sequence:"parallel",concurrency:"smart",slots:"4",
    inherit:true,finish:true,engines:{},needs:{}};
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
  return {count,jobs,serial,parallelism,finish:kind!=="manual"&&plan.finish};
}
