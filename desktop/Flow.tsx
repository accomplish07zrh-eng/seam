import { Canvas, createMotion, effect, Image, Text, View } from "nsh";
import { Tooltip } from "nsh/base";
import flow from "./flow.jpg";

export const glass = {
  backgroundColor:"#ffffff7a", borderColor:"#ffffffb0", borderWidth:1,
  borderRadius:30, boxShadow:"inset 0px 1px 1px #ffffffaa, 0px 12px 38px #00000020",
  backdropFilter:"blur(22px)",
};
export const spring = {stiffness:330,damping:25,mass:1};

export function Backdrop() {
  return <Image src={flow} class="absolute inset-0 w-full h-full" style={{objectFit:"cover"}}/>;
}

export function feedback() {
  const m=createMotion({});
  function release() {
    void m.play({keyframes:{scaleX:[1],scaleY:[1]},spring:{...spring,stiffness:450,damping:18}});
  }
  return {
    motion:m.style,
    touch:{
      onTouchStart:()=>{ void m.play({keyframes:{scaleX:[.96],scaleY:[.89]},spring:{stiffness:900,damping:40}}); },
      onTouchEnd:release,onTouchCancel:release
    }
  };
}

export function Button(p:{label:string;run:()=>void;hot?:boolean;danger?:boolean;tight?:boolean}) {
  const f=feedback();
  return <View role="button" accessibilityLabel={p.label} onPress={p.run} {...f.touch}
    class={"h-[38px] justify-center items-center hover:opacity-90 active:opacity-80 "+(p.tight?"px-2":"px-4")}
    style={{...f.motion,borderRadius:24,borderWidth:1,borderColor:"#ffffff85",
      boxShadow:p.hot?"0px 4px 12px #00000024, inset 0px 1px 2px #ffffff66":"0px 2px 8px #0000000e",
      backgroundColor:p.danger?"#ffe5e3":p.hot?"#202020":"#ffffff99",
      backgroundImage:p.hot?"linear-gradient(160deg, #393939, #111111)":"linear-gradient(160deg, #ffffff55, #ffffff00)"}}>
    <Text style={{color:p.hot?"#ffffff":p.danger?"#bf3036":"#202020",fontSize:13,fontWeight:"500"}}>{p.label}</Text>
  </View>;
}

export function SidebarHandle(p:{expanded:boolean;toggle:()=>void}) {
  const f=feedback();
  const label=()=>p.expanded?"收起侧栏":"展开侧栏";
  return <View role="button" accessibilityLabel={label()} accessibilityState={{expanded:p.expanded}}
    onPress={p.toggle} {...f.touch}
    tooltip={<Tooltip placement="right" offset={8} class="rounded-xl bg-[#191919] px-3 py-2">
      <Text class="text-[12px] text-white">{label()+"   Ctrl + Shift + B"}</Text>
    </Tooltip>}
    class="self-center shrink-0 w-[24px] h-[60px] justify-center items-center bg-[#ffffffbf] hover:bg-white active:opacity-80"
    style={{...f.motion,cursor:"pointer",borderTopRightRadius:14,borderBottomRightRadius:14,
      boxShadow:"inset 0px 1px 1px #ffffff, 2px 3px 12px #00000018"}}>
    <Canvas class="w-[18px] h-[20px]" draw={c=>{
      const dir=p.expanded?-1:1;
      c.lineWidth=2.2;c.lineCap="round";c.lineJoin="round";c.strokeStyle="#202020";
      c.beginPath();c.moveTo(9-dir*3,4);c.lineTo(9+dir*3,10);c.lineTo(9-dir*3,16);c.stroke();
    }}/>
  </View>;
}

export function Nav(p:{index:number;go:(n:number)=>void;terminal:boolean}) {
  const tab=createMotion({});
  effect(()=>{void tab.play({keyframes:{translateX:[Math.max(p.index,0)*84],scaleX:[p.index<0?.65:1],opacity:[p.index<0?0:1]},spring});});
  return <View class="flex-row p-[4px] items-center" style={{...glass,borderRadius:27}}>
    <View class="absolute left-[4px] w-[84px] h-[36px] rounded-full bg-[#181818]" style={{...tab.style,boxShadow:"0px 3px 10px #00000023"}}/>
    <Each of={["工作室","历史","Pirten","终端"]}>{(label,i)=>
      <If when={i()!==3||p.terminal}>
        <View class="w-[84px] h-[36px] items-center justify-center" role="button" onPress={()=>p.go(i())}>
          <Text style={{color:p.index===i()?"#ffffff":"#484848",fontSize:14,fontWeight:"600"}}>{label()}</Text>
        </View>
      </If>}
    </Each>
  </View>;
}

export function Badge(p:{name:string;size?:number}) {
  const s=p.size||42;
  return <View style={{width:s,height:s,borderRadius:s*.34,backgroundColor:"#161616",
    backgroundImage:"linear-gradient(155deg, #565656, #101010 82%)",
    boxShadow:"inset 0px 1px 2px #ffffffa0, 0px 4px 10px #00000028"}}>
    <Canvas style={{width:s,height:s}} draw={c=>{
      c.scale(s/44,s/44);
      c.lineWidth=2.3;c.lineCap="round";c.lineJoin="round";c.strokeStyle="#ffffff";c.fillStyle="#ffffff";
      if(p.name==="claude"){
        for(let i=0;i<12;i++){
          const a=i*Math.PI/6;
          c.beginPath();c.moveTo(22+Math.cos(a)*3,22+Math.sin(a)*3);
          c.lineTo(22+Math.cos(a)*(i%2?11:14),22+Math.sin(a)*(i%2?11:14));c.stroke();
        }
      } else if(p.name==="gemini"){
        c.beginPath();c.moveTo(22,6);c.quadraticCurveTo(24,20,38,22);c.quadraticCurveTo(24,24,22,38);
        c.quadraticCurveTo(20,24,6,22);c.quadraticCurveTo(20,20,22,6);c.fill();
      } else if(p.name==="codex"){
        c.beginPath();c.arc(22,22,12,.2*Math.PI,1.8*Math.PI);c.stroke();
        c.beginPath();c.moveTo(20,18);c.lineTo(24,22);c.lineTo(20,26);c.stroke();
      } else {
        c.beginPath();c.moveTo(12,14);c.lineTo(21,22);c.lineTo(12,30);c.stroke();
        c.beginPath();c.moveTo(23,29);c.lineTo(32,29);c.stroke();
      }
    }}/>
  </View>;
}

export function Mark() {
  return <Canvas class="w-[36px] h-[36px]" draw={c=>{
    c.fillStyle="#101010";
    c.beginPath();c.moveTo(7,16);c.bezierCurveTo(-3,9,9,-2,16,7);
    c.bezierCurveTo(20,15,23,15,28,16);c.bezierCurveTo(40,18,33,36,23,29);
    c.bezierCurveTo(18,25,20,19,7,16);c.fill();
    c.beginPath();c.arc(10,27,5,0,2*Math.PI);c.fill();
  }}/>;
}

export function Choice(p:{name:string;label:string;active:boolean;run:()=>void}){
  const f=feedback(),mark=createMotion({});
  effect(()=>{void mark.play({keyframes:{scale:[p.active?1:.25],opacity:[p.active?1:0]},spring});});
  return <View role="button" accessibilityLabel={p.label} onPress={p.run} {...f.touch}
    class="w-[31%] h-[62px] justify-center px-4 gap-2 hover:opacity-90"
    style={{...f.motion,borderRadius:25,borderWidth:1.5,borderColor:p.active?"#111111":"#0000000c",
      backgroundColor:p.active?"#1c1c1c":"#ffffffb0",
      boxShadow:p.active?"0px 8px 24px #0000002e, inset 0px 1px 1px #ffffff":"0px 4px 15px #00000010"}}>
    <View class="flex-row items-center gap-3">
      <Badge name={p.name} size={34}/>
      <Text style={{color:p.active?"#ffffff":"#1c1c1c",fontSize:15,fontWeight:"600",flexShrink:1}}>{p.label}</Text>
    </View>
    <View class="absolute right-2 top-2 w-[18px] h-[18px] rounded-full bg-[#ffffff] items-center justify-center" style={mark.style}>
      <Text class="text-[12px] text-[#161616]">✓</Text>
    </View>
  </View>;
}
