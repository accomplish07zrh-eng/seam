import { computed, signal, Text, View, Scroll } from "nsh";
import { Input } from "nsh/base";
import { Button } from "./Flow";
import { aiEngine, splitTasks, taskCount, type Plan } from "./batchPlan";

const sub="text-[12px] text-[#535353]";
const small="w-[72px] h-[36px] rounded-full px-3 text-[14px] text-[#171717] bg-white";
const field="rounded-[18px] p-3 bg-[#ffffffcc] text-[14px] text-[#171717]";
const row="flex-row items-center gap-2 flex-wrap";
const labels:Record<string,string>={codex:"Codex",claude:"Claude",gemini:"Gemini"};

export function BatchEditor(p:{
  plan:Plan; change:(plan:Plan)=>void; engine:string; planning:boolean;
  suggest:()=>void; suggestion:string; accept:()=>void; dismiss:()=>void;
}){
  const d=()=>p.plan, ai=()=>aiEngine(p.engine), n=()=>taskCount(d(),p.engine);
  const patch=(v:Partial<Plan>)=>p.change({...d(),...v});
  const details=signal(false), note=signal("");
  const parts=computed(()=>splitTasks(d().text));
  function edit(v:Partial<Plan>){
    const next={...d(),...v};
    if(n()!==taskCount(next,p.engine) || v.kind){
      if(Object.keys(d().engines).length||Object.keys(d().needs).length)note.set("任务数量或分工方式已变化，请重新核对引擎和依赖。");
      next.engines={};next.needs={};
    }
    if(next.kind!=="same"||taskCount(next,p.engine)<2)next.race=false;
    p.change(next);
  }
  const indexes=computed(()=>Array.from({length:details()||d().sequence==="custom"?n():0},(_,i)=>i+1));
  return <View class="gap-3 rounded-[23px] bg-[#00000008] p-3">
    <If when={ai()}>
      <View class={row}>
        <Button label="手动输入" hot={d().kind==="manual"} run={()=>edit({kind:"manual"})}/>
        <Button label="统一指令" hot={d().kind==="same"} run={()=>edit({kind:"same"})}/>
        <Button label="分别分工" hot={d().kind==="split"} run={()=>edit({kind:"split"})}/>
      </View>
      <If when={d().kind==="manual"}><Text class={sub}>仅打开终端，启动后自己输入任务。</Text></If>
      <If when={d().kind!=="manual"}>
        <Text class={sub}>{d().kind==="split"?"换行继续写同一任务，空一行开始下一路。每路最多 1800 字。":"所有任务使用同一条指令，可写多段。最多 1800 字。"}</Text>
        <Input multiline accessibilityLabel="任务指令" class={field+" h-[142px]"}
          placeholder={d().kind==="split"?"开发登录接口\n补上异常测试\n\n实现登录页面\n覆盖手机和桌面布局":"输入任务指令，或写下目标让 AI 拆分"}
          value={d().text} onChange={e=>edit({text:e.value})}/>
        <View class={row}>
          <Text class="text-[14px] font-medium text-[#191919]">{d().kind==="split"?"识别到 "+n()+" 路任务":"统一发送"}</Text>
          <View class="flex-1"/>
          <Button tight label={p.planning?"拆分中…":"AI 拆分 · 消耗额度"} run={p.suggest}/>
        </View>
        <Text class={sub}>AI 拆分仅发送上方文字给所选模型，预览后自行采用。启动指令自动发送，单独计数。</Text>
        <If when={!!p.suggestion}>
          <View class="gap-2 rounded-[18px] p-3 bg-white">
            <Text class={sub}>{"分工建议 · "+splitTasks(p.suggestion).length+" 路 · 未启动"}</Text>
            <Scroll class="max-h-[190px]"><Text class="text-[13px] text-[#171717]">{p.suggestion}</Text></Scroll>
            <View class={row}><Button hot label="替换为建议分工" run={p.accept}/><Button label="放弃" run={p.dismiss}/></View>
          </View>
        </If>
      </If>
    </If>
    <If when={!ai()||d().kind!=="split"}>
      <View class={row}><Text class={sub}>任务总数</Text>
        <Input class={small} accessibilityLabel="任务总数" value={d().count} onChange={e=>edit({count:e.value})}/>
        <Text class={sub}>路</Text>
      </View>
    </If>
    <If when={n()>1}>
      <View class={row}>
        <Text class={sub}>执行顺序</Text>
        <Button tight label="并行" hot={d().sequence==="parallel"} run={()=>patch({sequence:"parallel"})}/>
        <Button tight label="串行" hot={d().sequence==="serial"} run={()=>patch({sequence:"serial",race:false})}/>
        <Button tight label="自定义依赖" hot={d().sequence==="custom"} run={()=>patch({sequence:"custom",race:false})}/>
      </View>
      <If when={d().sequence==="serial"}><Text class={sub}>从第 1 路开始。前一路完成才启动下一路，失败或关闭会暂停后续任务。</Text></If>
      <If when={d().sequence!=="serial"}>
        <View class={row}>
          <Text class={sub}>同时运行</Text>
          <Button tight label="智能" hot={d().concurrency==="smart"} run={()=>patch({concurrency:"smart"})}/>
          <Button tight label="指定数量" hot={d().concurrency==="fixed"} run={()=>patch({concurrency:"fixed"})}/>
          <If when={d().concurrency==="fixed"}>
            <Input class={small} accessibilityLabel="同时运行上限" value={d().slots} onChange={e=>patch({slots:e.value})}/>
          </If>
          <Button tight label="不限" hot={d().concurrency==="all"} run={()=>patch({concurrency:"all"})}/>
        </View>
        <Text class={sub}>{d().concurrency==="smart"?"按可用内存和终端占用补位。":d().concurrency==="fixed"?"本批最多同时运行 "+Math.min(n(),Number(d().slots)||0)+" 路，完成后自动补位。":"不限制路数，系统内存不足时仍会排队。"}</Text>
      </If>
      <If when={ai() && d().sequence!=="custom"}>
        <Button label={details()?"收起各路分工":"查看各路分工与引擎"} run={()=>details.update(v=>!v)}/>
      </If>
      <If when={note()}><Text class={sub}>{note()}</Text></If>
      <If when={d().sequence==="custom"}><Text class={sub}>填入前置任务编号，例如 1,2 表示等两路都完成。留空即可直接启动。</Text></If>
      <If when={d().sequence==="custom"||(details()&&ai())}>
        <Scroll class="max-h-[290px]"><View class="gap-2">
          <Each of={indexes()}>{i=><View class="gap-1 rounded-[14px] p-2 bg-[#ffffffbb]">
            <Text class="text-[13px] font-medium text-[#181818]">{String(i()).padStart(2,"0")+"   "+(ai()&&d().kind!=="manual"?(d().kind==="split"?parts()[i()-1]||"":d().text).split("\n")[0].slice(0,50):"手动输入")}</Text>
            <View class={row}>
              <If when={ai()}>
                <Each of={["codex","claude","gemini"]}>{e=>
                  <Button tight label={labels[e()]} hot={(d().engines[i()]||p.engine)===e()}
                    run={()=>patch({engines:{...d().engines,[i()]:e()}})}/>}
                </Each>
              </If>
              <If when={d().sequence==="custom"&&i()>1}>
                <Text class={sub}>等待</Text>
                <Input class={small} accessibilityLabel={"第 "+i()+" 路的前置编号"} value={d().needs[i()]||""}
                  onChange={e=>patch({needs:{...d().needs,[i()]:e.value}})}/>
              </If>
              <If when={d().sequence==="serial"&&i()>1}><Text class={sub}>{"等待 "+(i()-1)}</Text></If>
            </View>
          </View>}</Each>
        </View></Scroll>
      </If>
    </If>
  </View>;
}

export type GroupInfo={batch:string;title:string;total:number;queued:number;done:number;checking:number;blocked:number;repairing:number;retry:number;tokens:number;cost:number;paused:boolean};
export function BatchBar(p:{groups:GroupInfo[];action:(batch:string,action:string)=>void}){
  const confirm=signal("");
  return <Scroll class="max-h-[116px]"><Each of={p.groups} key={g=>g.batch}>{g=>
    <View class="flex-row items-center mx-4 my-1 px-3 py-1 gap-2 rounded-[20px] bg-[#ffffff99]">
      <View class="flex-1">
        <Text class="text-[13px] font-medium text-[#151515]">{g().title+"   ·   完成 "+g().done+" / "+g().total+"   ·   排队 "+g().queued}</Text>
        <Text class={sub}>{(g().checking?"验收中 "+g().checking+"   ":"")+(g().blocked?"待处理 "+g().blocked+"   ":"")+(g().repairing?"返工 "+g().repairing+"   ":"")+g().tokens+" tokens"+(g().cost?"   ·   估算 "+g().cost:"")}</Text>
      </View>
      <If when={g().retry>0}><Button tight label={confirm()===g().batch?"确认重试":"重试 "+g().retry+" 路"} run={()=>{
        if(confirm()!==g().batch){confirm.set(g().batch);return;}
        confirm.set("");p.action(g().batch,"retry");
      }}/></If>
      <If when={g().queued>0}><Button tight label={g().paused?"恢复补位":"暂停补位"} run={()=>p.action(g().batch,g().paused?"resume":"pause")}/></If>
    </View>}
  </Each></Scroll>;
}
