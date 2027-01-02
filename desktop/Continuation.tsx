import { createMotion, effect, signal, Text, View } from "nsh";
import { Input } from "nsh/base";
import { spring } from "./Flow";

export type Settings = {
  goalEnabled:boolean; goal:string; auto:boolean; limit:number; softCalls:number; softTokens:number;
};
export function draftOf(s:Settings) {
  return {goalEnabled:!!s.goalEnabled,goal:s.goal||"",auto:!!s.auto,unlimited:s.limit<0,
    limit:String(s.limit>0?s.limit:5),calls:s.softCalls?String(s.softCalls):"",context:s.softTokens?String(s.softTokens/1000):""};
}
type Draft = ReturnType<typeof draftOf>;
export function parseDraft(d:Draft):Settings|string {
  const n=Number(d.limit), calls=Number(d.calls), tokens=Math.round(Number(d.context)*1000);
  if(!d.unlimited && (!/^[0-9]+$/.test(d.limit)||!Number.isSafeInteger(n))) return "连续上限请输入整数，0 表示关闭";
  if(d.calls&&(!/^[0-9]+$/.test(d.calls)||calls<25||calls>140)) return "请求次数请输入 25 到 140 的整数，留空跟随引擎";
  if(d.context&&(!/^[0-9]+([.][0-9]{1,3})?$/.test(d.context)||tokens<100000||tokens>1000000)) return "上下文请输入 100 到 1000 K，留空跟随引擎";
  if(d.goalEnabled && !d.goal.trim()) return "请填写任务目标，或切回自由模式";
  return {auto:d.auto&&(d.unlimited||n>0),limit:d.unlimited?-1:n,goalEnabled:d.goalEnabled,
    goal:d.goal.trim(),softCalls:calls,softTokens:tokens};
}

const sub="text-[12px] text-[#535353]";
const num="w-[65px] h-[32px] rounded-full px-3 text-[14px] text-[#202020] bg-[#ffffffd9]";
const field="rounded-[17px] h-[39px] px-3 text-[13px] text-[#111111] bg-[#ffffffc9]";
function Toggle(p:{active:boolean;run:()=>void}) {
  const knob=createMotion({});
  const stretch=createMotion({});
  effect(()=>{
    void knob.play({keyframes:{translateX:[p.active?20:0]},spring});
    void stretch.play({duration:360,keyframes:{scaleX:[1,1.32,.86,1],scaleY:[1,.93,1.09,1]}});
  });
  return <View onPress={p.run} role="button" accessibilityLabel="自动续接"
    class="rounded-full w-[46px] h-[26px] p-[3px]" style={{backgroundColor:p.active?"#202020":"#c1c1c1"}}>
    <View style={knob.style}><View class="w-[20px] h-[20px] rounded-full bg-[#ffffff]" style={stretch.style}/></View>
  </View>;
}

function Mode(p:{active:boolean;pick:(task:boolean)=>void}) {
  const tab=createMotion({});
  effect(()=>{void tab.play({keyframes:{translateX:[p.active?96:0]},spring});});
  return <View class="flex-row rounded-full p-[4px] bg-[#dfdfdfb0] items-center w-[200px]">
    <View class="absolute left-[4px] w-[96px] h-[32px] rounded-full bg-[#181818]"
      style={{...tab.style,boxShadow:"0px 3px 9px #00000028"}}/>
    <Each of={["自由模式","任务模式"]}>{(label,i)=>
      <View class="w-[96px] h-[32px] items-center justify-center" role="button" onPress={()=>p.pick(i()===1)}>
        <Text style={{fontSize:13,fontWeight:"600",color:p.active===(i()===1)?"#ffffff":"#505050"}}>{label()}</Text>
      </View>}
    </Each>
  </View>;
}

export function Continuation(p:{value:Draft;change:(v:Draft)=>void;live?:Settings & {used:number}}) {
  const d=()=>p.value, advanced=signal(false);
  const patch=(fields:Partial<Draft>)=>p.change({...d(),...fields});
  function step(delta:number) {
    const n=Math.max(0,(Number(d().limit)||0)+delta);
    if(Number.isSafeInteger(n)) patch({limit:String(n),auto:n>0,unlimited:false});
  }
  return <View class="gap-2 rounded-[23px] bg-[#00000009] p-[10px]">
    <View class="flex-row flex-wrap items-center justify-between gap-2">
      <Mode active={d().goalEnabled} pick={v=>patch({goalEnabled:v})}/>
      <View class="flex-row items-center gap-3 justify-between min-w-[198px]">
        <Text class="text-[14px] font-medium text-[#111111]">自动续接</Text>
        <Toggle active={d().auto} run={()=>patch({auto:!d().auto,limit:d().limit==="0"?"5":d().limit})}/>
      </View>
      <View class="flex-row items-center gap-[5px]">
        <If when={!d().unlimited}>
          <View role="button" accessibilityLabel="减少续接次数" onPress={()=>step(-1)} class="rounded-full bg-white w-8 h-8 justify-center items-center"><Text class="text-[18px] text-[#202020]">−</Text></View>
          <Input accessibilityLabel="连续续接上限" class={num} value={d().limit}
            onChange={e=>patch({limit:e.value,auto:e.value?Number(e.value)>0:d().auto})}/>
          <View role="button" accessibilityLabel="增加续接次数" onPress={()=>step(1)} class="rounded-full bg-white w-8 h-8 justify-center items-center"><Text class="text-[18px] text-[#202020]">＋</Text></View>
        </If>
        <If when={d().unlimited}><Text class="w-[139px] text-[13px] text-[#202020]">不限续接次数</Text></If>
        <View role="button" accessibilityLabel="无限续接" onPress={()=>patch({unlimited:!d().unlimited,auto:true,limit:Number(d().limit)>0?d().limit:"5"})}
          class="w-[44px] h-8 items-center justify-center rounded-full" style={{backgroundColor:d().unlimited?"#202020":"#ffffffd9"}}>
          <Text style={{fontSize:20,color:d().unlimited?"#ffffff":"#202020"}}>∞</Text>
        </View>
      </View>
    </View>
    <If when={d().goalEnabled}>
      <Input multiline style={{height:d().goal.length>55?112:42}} class={field} accessibilityLabel="任务目标" placeholder="每次续接都要保留的目标" value={d().goal} onChange={e=>patch({goal:e.value})}/>
    </If>
    <View class="flex-row flex-wrap gap-2 justify-between">
      <Text class={sub}>{p.live?"已连续续接 "+p.live.used+" / "+(p.live.limit<0?"∞":p.live.limit)+" 次"+(p.live.auto?"":"  ·  已关闭"):
        (d().goalEnabled?"跨段保留目标":"跟随当前对话")+"   ·   "+(d().auto?(d().unlimited?"不限次数":"每路最多连续续接 "+d().limit+" 次"):"自动续接已关闭")}</Text>
      <View role="button" onPress={()=>advanced.update(v=>!v)}>
        <Text class="text-[12px] text-[#202020]">{(advanced()?"收起":"触发条件")+"   "+(d().calls?d().calls+" 次":"自动")+" / "+(d().context?d().context+"K":"自动")+"  "+(advanced()?"⌃":"⌄")}</Text>
      </View>
    </View>
    <If when={advanced()}>
      <View class="flex-row flex-wrap gap-2">
        <View class="flex-row items-center gap-2"><Text class={sub}>请求次数  留空自动</Text>
          <Input class={num} accessibilityLabel="触发请求次数" value={d().calls} onChange={e=>patch({calls:e.value})}/></View>
        <View class="flex-row items-center gap-2"><Text class={sub}>上下文 K  留空自动</Text>
          <Input class={num} accessibilityLabel="触发上下文 K" value={d().context} onChange={e=>patch({context:e.value})}/></View>
      </View>
      <Text class={sub}>留空时取本引擎上限的 85%。任一达到且回复与工具合计满 16 次后，请求交接卡。交接指令记入会话消息。手动提交或手动换段会重置连续次数。</Text>
    </If>
  </View>;
}
