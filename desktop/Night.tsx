import { computed, createMotion, signal, Text, View, Scroll } from "nsh";
import { Input } from "nsh/base";
import { Button, glass, spring } from "./Flow";

export type Policy={night:boolean;reserve:number;retries:number;paused:boolean;disk:number;perInput:number;perOutput:number;budget:number;cleanup:boolean};
export type Report={options:Policy;finished:{id:string;title:string;status:string;at:number}[];at:string;profiles:string[];handoffs:number};
type Row={id:string;title:string;state:string;rss?:number;cpu?:number;children?:number;programs?:string[];
  notice?:string;attempts?:number;errors?:number;cost?:number;warning:boolean;manual?:number;users?:number;ready?:boolean;loop?:boolean};
const muted="text-[12px] text-[#555555]", dark="text-[14px] text-[#191919]";
const fields=[["reserve","预留内存 · MiB"],["disk","磁盘下限 · MiB"],["retries","异常恢复上限"],["perInput","每百万输入单价"],["perOutput","每百万输出单价"],["budget","当前用量提醒金额"]];
export function Night(p:{trail?:(id:string)=>void;report:Report;rows:Row[];open:(id:string)=>void;save:(options:Policy)=>void;back:()=>void}){
  const m=createMotion({enter:{keyframes:{translateY:[13,0],opacity:[.6,1]},spring}});
  const prefs=signal({...p.report.options});
  const done=computed(()=>p.report.finished.filter(t=>t.status==="completed").length+p.rows.filter(t=>t.state==="completed").length);
  const cost=computed(()=>p.rows.reduce((n,t)=>n+(t.cost||0),0));
  const dirty=computed(()=>JSON.stringify(prefs())!==JSON.stringify(p.report.options));
  return <Scroll class="flex-1"><View class="p-4 gap-4" style={m.style}>
    <View class="flex-row items-center gap-2">
      <Text class="text-[24px] font-semibold text-[#111111] flex-1">值守与摘要</Text>
      <Button label="返回" run={p.back}/>
      <Button label={dirty()?"应用设置":"刷新摘要"} hot run={()=>p.save(prefs())}/>
    </View>
    <View class="rounded-[26px] bg-[#171717] gap-3 p-5">
      <Text class="text-[12px] text-[#c8c8c8]">{"最近 24 小时结束的任务及当前工作区     /     "+p.report.at}</Text>
      <Text class="text-[21px] text-white">{done()+" 已完成      "+p.rows.filter(t=>t.warning).length+" 待处理      "+p.report.handoffs+" 今日交接"}</Text>
      <Text class="text-[12px] text-[#dddddd]">{"当前各段费用估算 "+cost().toFixed(3)+"     ·     接口异常 "+p.rows.reduce((n,t)=>n+(t.errors||0),0)+" 次     ·     尝试恢复 "+p.rows.reduce((n,t)=>n+(t.attempts||0),0)+" 次"}</Text>
      <If when={prefs().budget>0 && cost()>=prefs().budget}><Text class="text-[13px] text-[#ffcc99]">当前估算已达到提醒金额</Text></If>
    </View>
    <View class="gap-3 p-4" style={glass}>
      <View class="flex-row flex-wrap gap-2">
        <Button label={prefs().night?"夜间值守已开":"开启夜间值守"} hot={prefs().night} run={()=>prefs.update(v=>({...v,night:!v.night}))}/>
        <Button label="清理闲置服务" hot={prefs().cleanup} run={()=>prefs.update(v=>({...v,cleanup:!v.cleanup}))}/>
        <Button label={prefs().paused?"恢复队列":"暂停新任务"} hot={prefs().paused} run={()=>prefs.update(v=>({...v,paused:!v.paused}))}/>
      </View>
      <Text class={muted}>夜间仅自动接回身份完全匹配的异常会话，不代答授权。队列暂停及磁盘下限全天有效。可选清理仅检查已结束独立环境中持续两分钟无连接、无 CPU 增量的监听子进程。</Text>
      <View class="flex-row flex-wrap gap-3">
        <Each of={fields}>{f=><View class="gap-1 w-[152px]">
          <Text class={muted}>{f()[1]}</Text>
          <Input class="h-[36px] px-3 text-[#151515] text-[14px] bg-[#ffffffcc] rounded-[15px]" value={String(prefs()[f()[0] as keyof Policy])}
            onChange={e=>{if(/^\d{0,8}$/.test(e.value))prefs.update(v=>({...v,[f()[0]]:Number(e.value)}));}}/>
        </View>}</Each>
      </View>
      <Text class={muted}>单价和提醒金额使用同一货币，填 0 关闭。以可见用量估算，未计缓存折扣。</Text>
    </View>
    <Each of={[...p.rows].sort((a,b)=>Number(b.warning)-Number(a.warning)||(b.rss||0)-(a.rss||0))} key={r=>r.id}>{r=>
      <View class="p-4 gap-1 rounded-[21px] bg-[#ffffffb0]" role="button" onPress={()=>p.open(r().id)}>
        <View class="flex-row items-center gap-2">
          <Text class={dark+" flex-1"} style={{numberOfLines:1}}>{r().title}</Text>
          <Text class={muted}>{(r().rss||0)+" MiB    CPU "+(r().cpu||0)+"%    "+(r().children||0)+" 子进程"}</Text>
        </View>
        <Text class={muted}>{r().loop?"疑似重复报错，请核对":r().notice||r().programs?.join("   ")||"等待采样"}</Text>
        <If when={r().manual!==undefined && !r().ready}><Text class={muted}>{"交接准备中    会话消息 "+(r().users||0)+" / 2，需满足 16 次回复与工具调用"}</Text></If>
      </View>}
    </Each>
    <Each of={p.report.finished}>{t=><View class="flex-row gap-2 items-center"><Text class={muted+" flex-1"}>{new Date(t().at*1000).toLocaleTimeString()+"    "+(t().status==="completed"?"完成":"关闭")+"    "+t().title}</Text><If when={!!p.trail}><Button tight label="执行记录" run={()=>p.trail?.(t().id)}/></If></View>}</Each>
  </View></Scroll>;
}
