import { computed, Scroll, signal, Text, View } from "nsh";
import { Input } from "nsh/base";
import { Button, Badge } from "./Flow";

export type Candidate={sid:string;engine:string;title:string;cwd:string;branch:string|null;part:number;reason:string;snapshot?:string};
export type SavedLayout={sidebar?:boolean;inspector?:boolean;compact?:boolean;quietWave?:boolean;paused?:boolean;overview?:boolean;
  primary?:string;secondary?:string;pin?:string;order?:string[];groups?:Record<string,string>;terminal?:boolean};
const panel="rounded-[24px] bg-[#ffffff99] px-4 py-3 gap-3 flex-row items-center";
const heading="text-[23px] font-semibold text-[#111111]";
const sub="text-[12px] text-[#535353]";
const title="text-[14px] text-[#191919] font-medium";
export function Recovery(p:{inspect:(sid:string)=>void;rows:Candidate[];back:()=>void;restore:(ids:string[])=>void;archive:(sid:string,completed:boolean)=>void;refresh:()=>void}){
  const skip=signal<string[]>([]),armed=signal("");
  const selected=computed(()=>p.rows.filter(r=>!r.reason && !skip().includes(r.sid)).map(r=>r.sid));
  return <View class="flex-1 gap-3 p-4">
    <View class="flex-row items-center gap-2">
      <Text class={heading+" flex-1"}>上次工作区</Text>
      <Button label="返回" run={p.back}/><Button label="重新核对" run={p.refresh}/>
      <If when={selected().length>0}><Button hot label={"恢复 "+selected().length+" 路"} run={()=>p.restore(selected())}/></If>
    </View>
    <Text class={sub}>仅接回核对通过的原生会话。点击任务切换选择，标为完成或废弃后仍可从历史页查看。</Text>
    <Scroll class="flex-1"><View class="gap-2">
      <Each of={p.rows} key={r=>r.sid}>{r=>
        <View class={panel}>
          <View class="flex-1 flex-row items-center gap-3" role="button" onPress={()=>{
            const id=r().sid;
            if(!r().reason)skip.update(v=>v.includes(id)?v.filter(x=>x!==id):[...v,id]);
          }}>
            <Badge name={r().engine} size={32}/>
            <View class="flex-1 gap-1">
              <Text class={title} style={{numberOfLines:1}}>{(r().reason?"跳过   ":selected().includes(r().sid)?"✓   ":"未选   ")+r().title}</Text>
              <Text class={sub} style={{numberOfLines:1}}>{(r().branch||"本地")+"   ·   第 "+r().part+" 段   ·   "+r().cwd}</Text>
              <Text class={sub}>{r().sid}</Text>
              <If when={r().snapshot}><Text class={sub}>{r().snapshot}</Text></If>
              <If when={r().reason}><Text class="text-[12px] text-[#a14a27]">{r().reason}</Text></If>
            </View>
          </View>
          <If when={r().reason?.includes("提交已变化")}><Button label="查看变化" run={()=>p.inspect(r().sid)}/></If>
          <Button label="已完成" run={()=>p.archive(r().sid,true)}/>
          <Button label={armed()===r().sid?"确认废弃":"废弃"} danger={armed()===r().sid}
            run={()=>armed()===r().sid?p.archive(r().sid,false):armed.set(r().sid)}/>
        </View>}
      </Each>
      <If when={!p.rows.length}><Text class={sub}>没有待恢复的任务。</Text></If>
    </View></Scroll>
  </View>;
}

export function Groups(p:{rows:{id:string;title:string;engine:string}[];groups:Record<string,string>;
  save:(g:Record<string,string>)=>void;show:(name:string)=>void;back:()=>void}){
  const name=signal(""),selected=signal<string[]>([]);
  const options=computed(()=>[...new Set(p.rows.map(r=>p.groups[r.id]).filter(Boolean))]);
  function assign(value:string){
    const groups={...p.groups};
    for(const id of selected()) {
      if(value)groups[id]=value;else delete groups[id];
    }
    p.save(groups);selected.set([]);name.set("");
  }
  return <View class="flex-1 p-4 gap-3">
    <View class="flex-row items-center gap-2"><Text class={heading+" flex-1"}>任务分组</Text><Button label="返回" run={p.back}/></View>
    <Scroll class="flex-1"><View class="gap-3">
      <View class="flex-row flex-wrap gap-2">
        <Button hot label="显示全部" run={()=>p.show("")}/>
        <Each of={options()}>{n=><Button label={n()} run={()=>p.show(n())}/>}</Each>
      </View>
      <Text class={sub}>选择下方任务，输入新分组或已有分组名称。分组仅改变显示，不会移动文件。</Text>
      <View class="flex-row items-center gap-2">
        <Input class="flex-1 rounded-full px-4 bg-[#ffffffcc] text-[13px] h-[40px] text-[#121212]" value={name()} placeholder="分组名称" onChange={e=>name.set(e.value.slice(0,24))}/>
        <If when={selected().length>0}>
          <Button hot label={name().trim()?"加入分组":"移出分组"} run={()=>assign(name().trim())}/>
        </If>
      </View>
      <Each of={p.rows} key={r=>r.id}>{r=>
        <View class={panel} role="button" onPress={()=>selected.update(v=>v.includes(r().id)?v.filter(x=>x!==r().id):[...v,r().id])}>
          <Badge size={28} name={r().engine}/>
          <Text class={title+" flex-1"} style={{numberOfLines:1}}>{r().title}</Text>
          <Text class={sub}>{p.groups[r().id]||"未分组"}</Text>
          <Text class={title}>{selected().includes(r().id)?"✓ 已选":"选择"}</Text>
        </View>}
      </Each>
    </View></Scroll>
  </View>;
}
