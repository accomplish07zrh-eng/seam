import { cleanup, computed, createMotion, effect, Scroll, signal, Text, View } from "nsh";
import { status, wave, type Output, type Row } from "./islandState";
import { spring } from "./Flow";

export type Memory={ram:number;commit:number;free?:number;available?:number;pressure?:boolean;slow?:boolean};

const muted="text-[12px] text-[#bababa]";
const bright="text-[13px] text-white";
const size=(mb:number)=>mb>=1024?(mb/1024).toFixed(1)+" GB":mb+" MB";

export function Island(p:{items:Row[];memory:Memory;online:boolean;open:(id:string)=>void;
    output:Output;connecting:boolean;night:boolean;paused:boolean;quiet:boolean;toggle:()=>void;
    pending:number;review:()=>void;today:number;narrow:boolean}) {
  const expanded=signal(false),locked=signal(false);
  const alerts=computed(()=>p.items.filter(t=>t.warning));
  const ranking=computed(()=>p.items.filter(t=>t.rss!==undefined && t.rss!==null)
    .sort((a,b)=>b.rss!-a.rss!));
  const count=(state:string)=>p.items.filter(t=>t.state===state).length;
  const joined=signal(false);
  let last:number|undefined, joinTimer=0;
  effect(()=>{
    if(!p.online || p.today<0){last=undefined;joined.set(false);clearTimeout(joinTimer);return;}
    if(last!==undefined && p.today>last){
      joined.set(true);clearTimeout(joinTimer);joinTimer=setTimeout(()=>joined.set(false),2000);
    }
    last=p.today;
  });
  cleanup(()=>clearTimeout(joinTimer));
  const info=computed(()=>status({items:p.items,output:p.output,pressure:p.memory.pressure,
    online:p.online,connecting:p.connecting,pending:p.pending,paused:p.paused,night:p.night,joined:joined()}));
  const label=computed(()=>{
    const {active,text}=info();
    if(active)return p.narrow?text:active+" / "+p.items.length+" 路有输出";
    return (p.narrow||!p.online?"":p.items.length+" 路   ·   ")+text;
  });
  const caption=createMotion({});
  let previous="";
  effect(()=>{
    const text=label();
    if(text!==previous && !p.quiet)void caption.play({duration:240,keyframes:{opacity:[.55,1],translateY:[3,0]}});
    previous=text;
  });
  function Bar(b:{index:number}){
    const motion=createMotion({});
    let playing="";
    effect(()=>{
      const mode=info().mode,key=mode+String(p.quiet);
      if(key===playing)return;
      playing=key;
      const {duration,points}=wave(mode,b.index);
      if(!duration || p.quiet){
        motion.stop();
        motion.scaleY.set((duration?[6,13,9,15,6][b.index]:points[0])/16);
      }else{
        void motion.play({duration,iterations:"infinite",frameRate:duration>=2000?15:30,
          easing:"easeInOut",keyframes:{scaleY:points.map(h=>h/16)}});
      }
    });
    cleanup(()=>motion.stop());
    return <View class="w-[2px] h-[16px] rounded-full bg-white" style={motion.style}/>;
  }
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
        <Text class={muted}>{(p.night?"值守中    ":"")+(p.paused?"排队暂停    ":"")+"今日交接  "+Math.max(p.today,0)+" 次"}</Text>
      </View>
      <View class="flex-row items-center justify-between">
        <Text class={muted}>{!p.online?"连接中断 · 上次快照":"请求中 "+p.items.filter(t=>t.inFlight).length+"    近 2 秒有输出 "+p.items.filter(t=>p.output[t.id]).length}</Text>
        <View role="button" class="rounded-full px-2 py-1 bg-[#323232] hover:bg-[#444444]" onPress={p.toggle}>
          <Text class={bright}>{p.quiet?"动态波形":"静态波形"}</Text>
        </View>
      </View>
      <Text class={bright}>{"工作中 "+count("running")+"     静默 "+p.items.filter(t=>t.state==="idle" && !p.output[t.id]).length+"     交接 "+count("rolling")+"     排队 "+count("queued")}</Text>
      <If when={count("retrying")+count("cooldown")+count("completed")+count("starting")>0}>
        <Text class={muted}>{"重试 "+count("retrying")+"     冷却 "+count("cooldown")+"     已完成 "+count("completed")+"     启动中 "+count("starting")}</Text>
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
              <Text class={muted} style={{numberOfLines:1}}>{t().notice||t().gitError||(t().conflicts?.length?"共同修改  "+t().conflicts![0]:"打开终端检查任务")}</Text>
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
              <Text class={muted}>{!p.online?"":t().state==="retrying"?"重试中":p.output[t().id]?"有输出":t().inFlight?"请求中":""}</Text>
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
      style={{minWidth:p.narrow?118:164,cursor:"pointer",boxShadow:"0px 5px 14px #00000021"}} role="button" accessibilityLabel={"运行概况 "+label()}
      onPress={()=>{if(locked())close();else{cancel();locked.set(true);expanded.set(true);}}}>
      <View class="flex-row items-center gap-[3px]">
        <Each of={[0,1,2,3,4]}>{i=><Bar index={i()}/>}</Each>
      </View>
      <View style={caption.style}><Text class={bright}>{label()}</Text></View>
    </View>
    <If when={expanded()}><Panel/></If>
  </View>;
}
