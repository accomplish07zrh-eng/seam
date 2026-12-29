import { cleanup, computed, createMotion, effect, Scroll, signal, Text, View } from "nsh";
import { spring } from "./Flow";

export type Memory={ram:number;commit:number;free?:number;available?:number;pressure?:boolean;slow?:boolean};
type Row={id:string;title:string;state:string;notice?:string;rss?:number;warning:boolean};
const muted="text-[12px] text-[#bababa]";
const bright="text-[13px] text-white";
const size=(mb:number)=>mb>=1024?(mb/1024).toFixed(1)+" GB":mb+" MB";

export function Island(p:{items:Row[];memory:Memory;online:boolean;open:(id:string)=>void;
    pending:number;review:()=>void;today:number;narrow:boolean}) {
  const expanded=signal(false),locked=signal(false);
  const alerts=computed(()=>p.items.filter(t=>t.warning));
  const ranking=computed(()=>p.items.filter(t=>t.rss!==undefined && t.rss!==null)
    .sort((a,b)=>b.rss!-a.rss!));
  const count=(state:string)=>p.items.filter(t=>t.state===state).length;
  const summary=()=>!p.online?"已离线":p.memory.pressure?"内存紧张":alerts().length?alerts().length+" 待处理":
    p.pending?p.pending+" 待核对":count("queued")?count("queued")+" 排队":count("rolling")?count("rolling")+" 交接":
    count("cooldown")?count("cooldown")+" 冷却":p.items.length?"实时":"已连接";
  let timer=0,seen="";
  function cancel(){clearTimeout(timer);}
  function close(){cancel();locked.set(false);expanded.set(false);}
  function leave(){cancel();if(!locked())timer=setTimeout(close,180);}
  cleanup(cancel);
  effect(()=>{
    const key=alerts().map(t=>t.id).sort().join(",")+(p.memory.pressure?"pressure":"");
    if(key && key!==seen && !expanded()){
      cancel();expanded.set(true);timer=setTimeout(close,3200);
    }
    seen=key;
  });
  function Panel(){
    const appear=createMotion({enter:{keyframes:{translateY:[-9,0],scale:[.93,1],opacity:[0,1]},spring}});
    return <View class="absolute top-[43px] w-[340px] bg-[#181818] px-4 py-4 gap-3 rounded-[25px]"
      onMouseEnter={cancel} onMouseLeave={leave}
      style={{...appear.style,boxShadow:"0px 16px 44px #00000040",transformOrigin:"top center"}}>
      <View class="flex-row justify-between items-center">
        <Text class="text-white text-[16px] font-semibold">运行概况</Text>
        <Text class={muted}>{"今日交接  "+p.today+" 次"}</Text>
      </View>
      <Text class={bright}>{"工作中 "+count("running")+"     就绪 "+count("idle")+"     交接 "+count("rolling")+"     排队 "+count("queued")}</Text>
      <If when={count("cooldown")+count("completed")+count("starting")>0}>
        <Text class={muted}>{"冷却 "+count("cooldown")+"     已完成 "+count("completed")+"     启动中 "+count("starting")}</Text>
      </If>
      <If when={p.pending>0}>
        <View class="py-2 px-3 rounded-xl bg-[#363636]" role="button" onPress={()=>{close();p.review();}}>
          <Text class={bright}>{"核对上次工作区    "+p.pending+" 路   ↗"}</Text>
        </View>
      </If>
      <If when={alerts().length>0}>
        <Scroll style={{height:Math.min(3,alerts().length)*48}}>
          <Each of={alerts()} key={t=>t.id}>{t=>
            <View role="button" class="h-[48px] justify-center gap-1 rounded-xl px-2 hover:bg-[#353535]" onPress={()=>{close();p.open(t().id);}}>
              <Text class={bright} style={{numberOfLines:1}}>{"●   "+t().title}</Text>
              <Text class={muted} style={{numberOfLines:1}}>{t().notice||"打开终端检查任务"}</Text>
            </View>}
          </Each>
        </Scroll>
      </If>
      <If when={p.memory.ram>0}>
        <View class="gap-2">
          <View class="flex-row justify-between">
            <Text class={bright}>{"内存  "+p.memory.ram+"%"}</Text>
            <Text class={muted}>{"可用 "+size(p.memory.free||0)+"    提交量 "+p.memory.commit+"%"}</Text>
          </View>
          <View class="h-[5px] bg-[#444444] rounded-full overflow-hidden">
            <View class="h-[5px] rounded-full bg-white" style={{width:(p.memory.ram+"%") as `${number}%`}}/>
          </View>
          <If when={p.memory.slow}><Text class={bright}>{p.memory.pressure?"已暂停启动新任务，内存释放后继续":"内存余量偏低，已放慢启动速度"}</Text></If>
        </View>
      </If>
      <If when={ranking().length>0}>
        <Text class={muted}>终端内存排行   ·   含子进程</Text>
        <Scroll style={{height:Math.min(4,ranking().length)*31}}>
          <Each of={ranking()} key={t=>t.id}>{t=>
            <View role="button" class="flex-row items-center h-[31px] gap-2 rounded-xl hover:bg-[#333333] px-1" onPress={()=>{close();p.open(t().id);}}>
              <Text class={"flex-1 "+bright} style={{numberOfLines:1}}>{t().title}</Text>
              <Text class={muted}>{size(t().rss||0)}</Text>
            </View>}
          </Each>
        </Scroll>
      </If>
    </View>;
  }
  return <View class="items-center h-[40px]" style={{zIndex:20}}
    onMouseEnter={()=>{cancel();timer=setTimeout(()=>expanded.set(true),200);}} onMouseLeave={leave}>
    <View class="flex-row h-[40px] rounded-full bg-[#161616] hover:bg-[#303030] items-center justify-center gap-2 px-4"
      style={{cursor:"pointer",boxShadow:"0px 5px 14px #00000021"}} role="button" accessibilityLabel="运行概况"
      onPress={()=>{if(locked())close();else{cancel();locked.set(true);expanded.set(true);}}}>
      <View class="flex-row items-center gap-[3px]">
        <Each of={[6,13,9,15,6]}>{h=><View class="w-[2px] rounded-full bg-white" style={{height:h()}}/>}</Each>
      </View>
      <Text class={bright}>{(p.narrow?"":p.items.length+" 路   ·   ")+summary()}</Text>
    </View>
    <If when={expanded()}><Panel/></If>
  </View>;
}
