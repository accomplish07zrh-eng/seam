import { signal, Scroll, Text, View } from "nsh";
import { Input } from "nsh/base";
import { Button } from "./Flow";

export type HistoryRow={session_id:string;engine:string;title:string;cwd:string;updated_at:string;
  status?:string;latest_part_index:number;active_elsewhere:boolean};
export type HistoryPage={rows:HistoryRow[];trash:boolean;note:string};
const sub="text-[12px] text-[#535353]";
const status:Record<string,string>={completed:"已完成",discarded:"已废弃",closed:"已关闭"};

export function History(p:{data:HistoryPage;tasks:{sid?:string;id:string}[];open:(id:string)=>void;
  send:(op:string,fields:Record<string,unknown>)=>void;tools:boolean}) {
  const search=signal(""),selected=signal<string[]>([]),armed=signal<string[]>([]);
  const rows=()=>p.data.rows.filter(h=>(h.title+h.cwd+h.session_id+h.engine).toLowerCase().includes(search().trim().toLowerCase()));
  const task=(h:HistoryRow)=>p.tasks.find(t=>t.sid===h.session_id);
  const available=(h:HistoryRow)=>!h.active_elsewhere && !task(h);
  const ids=()=>rows().filter(available).map(h=>h.session_id);
  const chosen=()=>ids().filter(s=>selected().includes(s));
  const action=()=>p.data.trash?"还原":"移入回收站";
  function select(values:string[]){armed.set([]);selected.set(values);}
  function toggle(id:string){select(selected().includes(id)?selected().filter(s=>s!==id):[...selected(),id]);}
  function view(trash:boolean){select([]);search.set("");p.send("history",{trash});}
  function apply(){
    const list=armed().filter(s=>ids().includes(s));
    if(list.length)p.send(p.data.trash?"restore_sessions":"trash_sessions",{ids:list,trash:p.data.trash});
    select([]);
  }
  return <View class="flex-1 gap-3 p-5">
    <View class="flex-row gap-2 items-center">
      <Text class="text-[24px] text-[#111111] font-semibold flex-1">{(p.data.trash?"回收站":"历史会话")+"   "+rows().length}</Text>
      <If when={p.tools}><Button label={p.data.trash?"返回历史":"回收站"} run={()=>view(!p.data.trash)}/></If>
      <Button label="刷新" run={()=>view(p.data.trash)}/>
    </View>
    <Input class="h-[46px] rounded-[18px] px-4 text-[14px] text-[#111111] bg-[#ffffffba]" value={search()}
      onChange={e=>{search.set(e.value);select([]);}} placeholder="搜索名称、目录、引擎或会话 ID"/>
    <If when={p.tools}>
      <View class="flex-row gap-2 items-center">
        <If when={!armed().length}>
          <Button label={chosen().length && chosen().length===ids().length?"取消全选":"全选当前结果"}
            run={()=>select(chosen().length===ids().length?[]:ids())}/>
          <If when={chosen().length>0}><Button hot label={action()+" ("+chosen().length+")"} run={()=>armed.set(chosen())}/></If>
          <Text class={sub}>{p.data.note||(p.data.trash?"记录保留 7 天，之后可能被清理":"运行中、排队或被占用的会话不可删除")}</Text>
        </If>
        <If when={armed().length>0}>
          <Text class="flex-1 text-[14px] text-[#111111]">{(p.data.trash?"还原到历史会话":"移到回收站，项目文件保留")+"  ·  "+armed().length+" 条"}</Text>
          <Button label="取消" run={()=>armed.set([])}/>
          <Button danger={!p.data.trash} hot={p.data.trash} label={"确认"+action()} run={apply}/>
        </If>
      </View>
    </If>
    <Scroll class="flex-1"><View class="gap-2">
      <Each of={rows()} key={h=>h.session_id}>{h=>
        <View class="rounded-[24px] border border-[#ffffffbb] bg-[#ffffff99] p-4 gap-3 flex-row items-center">
          <If when={p.tools && available(h())}>
            <Button tight hot={selected().includes(h().session_id)} label={selected().includes(h().session_id)?"✓":"○"} run={()=>toggle(h().session_id)}/>
          </If>
          <View class="flex-1 gap-2">
            <Text class="text-[14px] text-[#111111]" style={{numberOfLines:1}}>{(status[h().status||""]||"")+"  "+h().title}</Text>
            <Text class={sub} style={{numberOfLines:1}}>{h().cwd+"   ·   "+h().engine+"    第 "+h().latest_part_index+" 段"}</Text>
            <Text class={sub}>{h().session_id+"   "+h().updated_at.slice(0,16)}</Text>
          </View>
          <If when={!p.data.trash}>
            <Button label={task(h())?"进入":h().active_elsewhere?"占用中":"恢复"} run={()=>{
              const t=task(h());
              if(t)p.open(t.id);else if(available(h()))p.send("new",{sid:h().session_id});
            }}/>
          </If>
          <If when={p.tools && available(h())}>
            <Button label={p.data.trash?"还原":"删除"} run={()=>armed.set([h().session_id])}/>
          </If>
        </View>}
      </Each>
      <If when={!rows().length}><Text class={sub}>{search()?"没有匹配的记录":p.data.trash?"回收站为空":"没有已保存的 AI 会话"}</Text></If>
    </View></Scroll>
  </View>;
}
