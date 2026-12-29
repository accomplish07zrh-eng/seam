import { cleanup, computed, createMotion, effect, signal, Text, View, type Signal } from "nsh";
import { Badge, Button } from "./Flow";
import { layout, type Band } from "./layout";

export type Tile = {
  id:string; title:string; engine:string; state:string; warning:boolean;
  detail:string; fallback:string; output:Signal<string>;
};

function Strip(p:{band:Band<Tile>;width:number;lines:number;open:(id:string)=>void}) {
  const left=p.band.row%2===0;
  const stride=()=>(p.width+10)/p.band.columns;
  const shift=p.band.step?(left?1:-1)*stride():0;
  const motion=createMotion({enter:{keyframes:{translateX:[shift,0]},spring:{stiffness:195,damping:26}}});
  return <View class="absolute top-0 bottom-0 flex-row gap-[10px]"
    style={{...motion.style,left:left && p.band.step?-stride():0,width:stride()*p.band.cells.length-10}}>
    <Each of={p.band.cells}>{item=>
      <View class="flex-1 min-w-0 rounded-[20px] bg-[#151515] overflow-hidden hover:bg-[#222222] active:opacity-80"
        role="button" accessibilityLabel={item().title} onPress={()=>p.open(item().id)}>
        <View class="flex-row items-center gap-2 px-3 pt-[9px] pb-[7px]">
          <Badge size={23} name={item().engine}/>
          <Text style={{numberOfLines:1}} class="flex-1 text-[14px] font-semibold text-white">{item().title}</Text>
          <Text style={{fontSize:11,color:item().warning?"#ffc09a":"#cdcdcd"}}>{"●  "+item().state}</Text>
        </View>
        <View class="flex-1 justify-end px-3 overflow-hidden">
          <Each of={(item().output()||item().fallback).split("\n").slice(-p.lines)}>{line=>
            <Text style={{numberOfLines:1,fontSize:12,lineHeight:17,fontFamily:"Consolas",color:"#dedede"}}>{line()}</Text>}
          </Each>
        </View>
        <View class="flex-row items-center px-3 py-[8px]">
          <Text style={{numberOfLines:1}} class="flex-1 text-[11px] text-[#ababab]">{item().detail}</Text>
          <Text class="text-[12px] text-[#eeeeee]">↗</Text>
        </View>
      </View>}
    </Each>
  </View>;
}

export function Wall(p:{items:Tile[];watch:(ids:string[])=>void;open:(id:string)=>void;
  paused:boolean;toggle:()=>void;cards:()=>void;online:boolean}) {
  const width=signal(1000),height=signal(600);
  const steps=signal([0,0,0,0]);
  const bands=computed(()=>layout(p.items,width(),steps()));
  const lines=computed(()=>Math.max(1,Math.floor(((height()+10)/Math.max(1,bands().length)-86)/17)));
  const watchIDs=computed(()=>[...new Set(bands().flatMap(b=>b.cells.map(t=>t.id)))].sort().join("/"));
  let hover=-1, next=0;
  function advance(all=false) {
    const rows=bands().length;
    if(!rows) return;
    const row=next%rows;
    if(!all) next=(row+1)%rows;
    steps.update(v=>v.map((n,i)=>i<rows && (all || (i===row && i!==hover))?n+1:n));
  }
  const timer=setInterval(()=>{if(!p.paused && p.online) advance();},1900);
  effect(()=>{
    const ids=watchIDs();
    if(p.online) p.watch(ids?ids.split("/"):[]);
  });
  cleanup(()=>{clearInterval(timer);p.watch([]);});
  return <View class="flex-1 min-w-0 gap-3">
    <View class="flex-row items-center gap-2 px-1 h-[48px]">
      <Text class="text-[22px] text-[#111111] font-semibold">并行总览</Text>
      <Text class="text-[12px] text-[#515151]">{p.items.length+" 路  ·  "+bands().length+" 排  ·  "+(p.online?"实时":"已离线")}</Text>
      <View class="flex-1"/>
      <If when={p.items.length>1}>
        <Button label={p.paused?"继续轮转":"暂停轮转"} hot={!p.paused} run={p.toggle}/>
        <Button label="下一组" run={()=>advance(true)}/>
      </If>
      <Button label="任务卡片" run={p.cards}/>
    </View>
    <View class="flex-1 gap-[10px]" onLayout={e=>{
      width.set(Math.round(e.bounds.size.width));height.set(Math.round(e.bounds.size.height));
    }}>
      <Each of={bands()} key={b=>b.row}>{band=>
        <View class="flex-1 overflow-hidden" onMouseEnter={()=>{hover=band().row;}} onMouseLeave={()=>{hover=-1;}}>
          <Each of={[band()]} key={b=>b.step}>{b=>
            <Strip band={b()} width={width()} lines={lines()} open={p.open}/>}
          </Each>
        </View>}
      </Each>
      <If when={!p.items.length}><Text class="p-4 text-[14px] text-[#535353]">没有匹配的任务，请检查搜索条件。</Text></If>
    </View>
  </View>;
}
