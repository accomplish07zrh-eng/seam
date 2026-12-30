import { Clipboard, computed, signal, Text, View, Scroll } from "nsh";
import { Input } from "nsh/base";
import { Button, glass } from "./Flow";

export type Entry={seq:number;at:number;id:string;actor:string;source:string;op:string;text:string;part?:number;batch?:string};
export type Wake={watch:string;actor:string;state:string;ids:string[];batch?:string;done?:number;finished?:number;resultCommand?:string;issues?:{id?:string;reason:string}[]};
export type Feed={rows:Entry[];cursor:number;persisted:boolean;watches:Wake[];titles?:Record<string,string>};
const sub="text-[12px] text-[#5c5c5c]";
const reasons:Record<string,string>={turn_review:"短任务待复核",undelivered:"补充指令未送达",closed:"已关闭",failed:"运行失败",permission:"等待授权",blocked:"验收或依赖阻塞",dependency:"前置任务需要处理",budget:"预算用尽",loop:"重复错误",error:"请求异常",stalled:"疑似停滞",attention:"需要核对",disconnected:"连接中断",integration_failed:"联合验收失败",integration_interrupted:"联合验收中断"};
const stamp=(at:number)=>{
  const d=new Date(at*1000);
  return [d.getMonth()+1,d.getDate(),d.getHours(),d.getMinutes(),d.getSeconds()].map(n=>String(n).padStart(2,"0"))
    .join(":").replace(":","/").replace(/^(.....):/,"$1  ");
};

export function Activity(p:{feed:Feed;target:string;tasks:{id:string;title:string;label:string;state:string;attention?:boolean;permission?:boolean;pendingInstruction?:{actor:string};instructionError?:string;plan?:{batch?:string;ref?:string}}[];
  send:(type:string,data?:Record<string,unknown>)=>void;open:(id:string)=>void;back:()=>void}){
  const filter=signal("all"),note=signal(""),selected=signal(p.target),confirm=signal("");
  const task=(id:string)=>p.tasks.find(t=>t.id===id);
  const name=(id:string)=>task(id)?.label||task(id)?.title||p.feed.titles?.[id]||id.slice(0,10);
  const target=(w:Wake)=>w.issues?.find(i=>i.id&&task(i.id))?.id||w.ids.find(id=>task(id))||"";
  const progress=(w:Wake)=>w.state==="waiting"&&w.done===w.ids.length?"等待联合验收":(w.done||0)+" / "+w.ids.length+" 路完成";
  const current=computed(()=>task(selected()));
  const copied=signal(""),expanded=signal(false);
  async function copy(key:string,text:string){
    await Clipboard.writeText(text);copied.set(key);
    setTimeout(()=>{if(copied()===key)copied.set("");},1600);
  }
  const named=computed(()=>p.tasks.filter(t=>!!t.plan?.ref));
  const labels:Record<string,string>={idle:"就绪",running:"工作中",retrying:"重试中",waiting:"等待中",failed:"失败",completed:"已完成",starting:"启动中",queued:"排队中",rolling:"交接中",cooldown:"冷却中",checking:"验收中",error:"请求异常"};
  const liveRef=()=>current()?.plan?.ref||selected();
  const entries=computed(()=>p.feed.rows.filter(r=>(!selected()||r.id===selected()||!!(!r.id&&r.batch&&r.batch===current()?.plan?.batch))&&
    (filter()==="all"||(filter()==="agent"?!["desktop","system"].includes(r.source):filter()===r.source))));
  return <Scroll class="flex-1">
    <View class="p-5 gap-4">
      <View class="flex-row items-center gap-2">
        <Text class="flex-1 text-[25px] font-semibold text-[#111111]">协作动态</Text>
        <Button label="刷新" run={()=>p.send("activity")}/><Button label="返回" run={p.back}/>
      </View>
      <View class="flex-row flex-wrap gap-2 items-center">
        <Each of={[["all","全部"],["desktop","桌面"],["agent","外部 Agent"],["system","Seam"]]}>{o=>
          <Button tight label={o()[1]} hot={filter()===o()[0]} run={()=>filter.set(o()[0])}/>}
        </Each>
        <If when={!!selected()}><Button tight label={name(selected()).slice(0,20)+"   ×"} run={()=>selected.set("")}/></If>
        <View class="flex-1"/>
        <If when={!!current()}>
          <Button tight label="关注此任务" run={()=>p.send("watch_wakeup",{id:selected()})}/>
          <If when={!!current()?.plan?.batch}><Button tight label="关注整批" run={()=>p.send("watch_wakeup",{batch:current()?.plan?.batch})}/></If>
        </If>
      </View>
      <If when={named().length>0}>
        <View class="p-4 gap-3" style={glass}>
          <View class="flex-row items-center gap-2">
            <Text class="flex-1 text-[16px] text-[#151515] font-semibold">{"命名任务    "+named().length}</Text>
            <If when={!!current()}>
              <Button tight label={copied()==="ref"?"已复制":"复制任务名"} run={()=>{void copy("ref",liveRef());}}/>
              <Button tight label={copied()==="cmd"?"已复制":"复制查询命令"} run={()=>{void copy("cmd","seam control status "+liveRef());}}/>
              <Button tight hot label="打开终端" run={()=>p.open(selected())}/>
            </If>
            <If when={named().length>8}><Button tight label={expanded()?"收起":"显示全部"} run={()=>expanded.set(!expanded())}/></If>
          </View>
          <View class="flex-row flex-wrap gap-2">
            <Each of={expanded()?named():named().slice(0,8)} key={t=>t.id}>{t=>
              <Button tight hot={selected()===t().id} label={(t().plan?.ref||"")+"   ·   "+(t().instructionError?"未送达":t().pendingInstruction?"有待发指令":t().permission?"等待授权":t().attention?"需要核对":labels[t().state]||t().state)}
                run={()=>selected.set(selected()===t().id?"":t().id)}/>}
            </Each>
          </View>
        </View>
      </If>
      <If when={!p.feed.persisted}><Text class={sub}>动态未能写入磁盘，请检查本机数据目录。</Text></If>
      <View class="gap-3 p-4" style={glass}>
        <Text class="text-[16px] text-[#151515] font-semibold">{"静默通知    "+p.feed.watches.length}</Text>
        <Text class={sub}>从终端旁的「协作」关注任务。完成或需要处理时通知一次，交接与自动重试保持静默。</Text>
        <Each of={p.feed.watches} key={w=>w.watch}>{w=>
          <View class="flex-row gap-2 items-center">
            <View class="flex-1 gap-1">
              <Text class="text-[14px] text-[#171717]">{(w().state==="waiting"?"等待中":w().state==="completed"?"已完成":"需要处理")+"   ·   "+w().actor+"   ·   "+(w().batch?progress(w()):name(w().ids[0]))}</Text>
              <Text class={sub} style={{userSelect:"text"}}>{w().state==="waiting"?"seam control wait --watch "+w().watch:
                w().issues?.length?w().issues?.map(v=>(v.id?name(v.id)+" · ":"")+(reasons[v.reason]||v.reason)).join("、"):"完成于 "+stamp(w().finished||0)}</Text>
            </View>
            <If when={w().state==="waiting"||!!w().resultCommand}>
              <Button tight label={copied()===w().watch?"已复制":w().state==="waiting"?"复制等待命令":"复制结果命令"}
                run={()=>{void copy(w().watch,w().state==="waiting"?"seam control wait --follow --watch "+w().watch:w().resultCommand||"");}}/>
            </If>
            <If when={!!target(w())}><Button tight label="查看" run={()=>p.open(target(w()))}/></If>
            <Button tight label={confirm()===w().watch?"确认移除":w().state==="waiting"?"取消关注":"移除"} run={()=>{
              if(confirm()!==w().watch){confirm.set(w().watch);return;}
              p.send("remove_wakeup",{watch:w().watch});confirm.set("");
            }}/>
          </View>}
        </Each>
      </View>
      <If when={!selected()||!!current()}><View class="flex-row items-center gap-2">
        <Input class="flex-1 h-[42px] px-4 rounded-[18px] bg-[#ffffffcc] text-[14px] text-[#151515]" value={note()} onChange={e=>note.set(e.value.slice(0,250))}
          placeholder="给协作者留言，内容会保存到本机，不会发进终端"/>
        <Button label="留言" hot run={()=>{if(note().trim()){p.send("note",{id:current()?.id||"",text:note()});note.set("");}}}/>
      </View></If>
      <Text class={sub}>最近 100 条   ·   外部名称由调用方提供   ·   点击任务名筛选</Text>
      <If when={!entries().length}><Text class="text-[15px] text-[#333333]">暂无符合条件的动态</Text></If>
      <Each of={entries()} key={r=>String(r.seq)}>{r=>
        <View class="flex-row gap-3 items-center px-4 py-3 rounded-[18px] bg-[#ffffffa6]">
          <View class="gap-1 w-[146px]">
            <Text class="text-[13px] font-semibold text-[#141414]" style={{numberOfLines:1}}>{r().actor}</Text>
            <Text class={sub}>{stamp(r().at)}</Text>
          </View>
          <View class="flex-1 gap-1">
            <Text class="text-[14px] text-[#171717]" style={{userSelect:"text"}}>{r().text}</Text>
            <If when={!!r().id}><View role="button" onPress={()=>selected.set(r().id)}>
              <Text class={sub}>{name(r().id)+(r().part?"    ·    第 "+r().part+" 段":"")}</Text>
            </View></If>
          </View>
          <If when={!!task(r().id)}><Button tight label="打开终端" run={()=>p.open(r().id)}/></If>
        </View>}
      </Each>
    </View>
  </Scroll>;
}
