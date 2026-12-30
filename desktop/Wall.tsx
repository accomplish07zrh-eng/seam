import { cleanup, computed, createMotion, effect, signal, Text, View, type Signal } from "nsh";
import { Tooltip } from "nsh/base";
import { Badge, Button, spring } from "./Flow";
import { layout, type Band } from "./layout";

export type Tile = {
  id:string; title:string; engine:string; state:()=>string; warning:boolean;
  detail:string; fallback:string; output:Signal<string>; retrying?:boolean;
};

type Actions={
  open:(id:string,x:number,y:number)=>void;pin:string;fix:(id:string)=>void;
  move:(from:string,to:string)=>void; compact:boolean;
};

function TileView(p:Actions & {item:Tile;lines:number}){
  const lift=createMotion({});
  const pinned=()=>p.pin===p.item.id;
  const output=()=>(p.item.output()||p.item.fallback).split("\n");
  let click=0;
  cleanup(()=>clearTimeout(click));
  return <View class="flex-1 min-w-0 rounded-[19px] bg-[#151515] overflow-hidden hover:bg-[#242424] data-drag-over:bg-[#484848] active:opacity-90"
    style={{...lift.style,borderColor:pinned()?"#999999":"#151515",borderWidth:pinned()?2:0}}
    onMouseEnter={()=>{void lift.play({keyframes:{scale:[1.018]},spring});}}
    onMouseLeave={()=>{void lift.play({keyframes:{scale:[1]},spring});}}
    dragValue={p.item.id} dragPreview={<View class="px-4 py-3 rounded-xl bg-[#171717]"><Text class="text-white">{p.item.title}</Text></View>}
    onDrop={e=>{if(typeof e.value==="string") p.move(e.value,p.item.id);}}>
    <View class="flex-row items-center gap-2 pl-[10px] pr-[6px] pt-[6px]">
      <Badge size={21} name={p.item.engine}/>
      <View class="flex-1" role="button" onPress={e=>p.open(p.item.id,e.pagePosition.x,e.pagePosition.y)}>
        <Text style={{numberOfLines:1}} class="text-[13px] font-semibold text-white">{p.item.title}</Text>
      </View>
      <If when={!p.compact || p.item.warning || p.item.retrying}><Text style={{fontSize:11,color:p.item.warning?"#ffc09a":"#cdcdcd"}}>{p.item.state()}</Text></If>
      <View role="button" accessibilityLabel={pinned()?"取消固定":"固定到左上角"} onPress={()=>p.fix(pinned()?"":p.item.id)}
        class="h-[25px] w-[32px] rounded-full items-center justify-center hover:bg-[#595959]" style={{backgroundColor:pinned()?"#fafafa":"#303030"}}>
        <Text style={{fontSize:11,color:pinned()?"#171717":"#efefef"}}>{pinned()?"取消":"固定"}</Text>
      </View>
    </View>
    <View class="flex-1 justify-end px-[10px] overflow-hidden" role="button" accessibilityLabel={p.item.title}
      tooltip={<Tooltip delay={600} class="bg-[#202020] w-[388px] rounded-[22px] p-4 gap-2" style={{boxShadow:"0px 10px 32px #00000040"}}>
        <Text class="text-white text-[15px] font-semibold" style={{numberOfLines:1}}>{p.item.title+"   ·   "+p.item.state()}</Text>
        <Each of={output().slice(-10)}>{line=><Text style={{numberOfLines:1,fontSize:13,fontFamily:"Consolas",color:"#eeeeee"}}>{line()}</Text>}</Each>
        <Text class="text-[#bbbbbb] text-[12px]" style={{numberOfLines:3}}>{p.item.detail}</Text>
      </Tooltip>}
      onPress={e=>{
        clearTimeout(click);
        const go=()=>p.open(p.item.id,e.pagePosition.x,e.pagePosition.y);
        if(e.clickCount===1) click=setTimeout(go,230);else go();
      }}>
      <Each of={output().slice(-p.lines)}>{line=>
        <Text style={{numberOfLines:1,fontSize:12,lineHeight:17,fontFamily:"Consolas",color:"#dedede"}}>{line()}</Text>}
      </Each>
    </View>
    <If when={p.lines>1}>
      <View class="flex-row items-center px-[10px] py-[7px]" role="button" onPress={e=>p.open(p.item.id,e.pagePosition.x,e.pagePosition.y)}>
        <Text style={{numberOfLines:1}} class="flex-1 text-[11px] text-[#ababab]">{p.item.detail}</Text>
        <Text class="text-[12px] text-[#eeeeee]">↗</Text>
      </View>
    </If>
  </View>;
}

function Strip(p:{band:Band<Tile>;width:number;lines:number;actions:Actions}) {
  const left=p.band.row%2===0;
  const stride=()=>(p.width+10)/Math.max(1,p.band.columns);
  const shift=p.band.step?(left?1:-1)*stride():0;
  const motion=createMotion({enter:{keyframes:{translateX:[shift,0]},spring:{stiffness:195,damping:26}}});
  return <View class="absolute top-0 bottom-0 flex-row gap-[10px]"
    style={{...motion.style,left:left && p.band.step?-stride():0,width:stride()*p.band.cells.length-10}}>
    <Each of={p.band.cells}>{item=><TileView {...p.actions} item={item()} lines={p.lines}/>}</Each>
  </View>;
}

export function Wall(p:Actions & {items:Tile[];watch:(ids:string[])=>void;
  paused:boolean;toggle:()=>void;cards:()=>void;online:boolean;density:()=>void;groups:()=>void;group:string;returning:boolean}) {
  const width=signal(1000),height=signal(600);
  const steps=signal([0,0,0,0]);
  const bands=computed(()=>layout(p.items,width(),steps(),p.items.find(t=>t.id===p.pin),p.compact));
  const lines=computed(()=>Math.max(1,Math.floor(((height()+10)/Math.max(1,bands().length)-86)/17)));
  const watchIDs=computed(()=>[...new Set(bands().flatMap(b=>[...(b.pinned?[b.pinned.id]:[]),...b.cells.map(t=>t.id)]))].sort().join("/"));
  const enter=createMotion({enter:{keyframes:{scale:[p.returning?1.06:1,1],opacity:[.65,1]},duration:230}});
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
  const pinWidth=(b:Band<Tile>)=>b.pinned?(width()+10)/(b.columns+1)-10:0;
  return <View class="flex-1 min-w-0 gap-3" style={enter.style}>
    <View class="flex-row items-center gap-2 px-1 h-[48px]">
      <Text class="text-[20px] text-[#111111] font-semibold flex-1" style={{numberOfLines:1}}>{p.group||"并行总览"}</Text>
      <If when={width()>750}><Text class="text-[12px] text-[#515151]">{p.items.length+" 路  ·  "+bands().length+" 排"}</Text></If>
      <Button label="分组" run={p.groups}/>
      <Button label={p.compact?"舒展":"紧凑"} run={p.density}/>
      <If when={p.items.length>1}>
        <Button label={p.paused?"继续":"暂停"} hot={!p.paused} run={p.toggle}/>
        <Button label="下一组" run={()=>advance(true)}/>
      </If>
      <Button label="卡片" run={p.cards}/>
    </View>
    <View class="flex-1 gap-[10px]" onLayout={e=>{
      width.set(Math.round(e.bounds.size.width));height.set(Math.round(e.bounds.size.height));
    }}>
      <Each of={bands()} key={b=>b.row}>{band=>
        <View class="flex-1 flex-row gap-[10px]">
          <If when={!!band().pinned}>
            <View style={{width:pinWidth(band())}}><TileView {...p} item={band().pinned!} lines={lines()}/></View>
          </If>
          <If when={band().columns>0}>
            <View class="flex-1 overflow-hidden" onMouseEnter={()=>{hover=band().row;}} onMouseLeave={()=>{hover=-1;}}>
              <Each of={[band()]} key={b=>b.step}>{b=>
                <Strip band={b()} width={width()-(b().pinned?pinWidth(b())+10:0)} lines={lines()} actions={p}/>}
              </Each>
            </View>
          </If>
        </View>}
      </Each>
      <If when={!p.items.length}><Text class="p-4 text-[14px] text-[#535353]">没有匹配的任务，请检查搜索条件或分组。</Text></If>
    </View>
  </View>;
}
