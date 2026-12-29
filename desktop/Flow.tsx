import { Canvas, createMotion, effect, Image, Text, View } from "nsh";
import flow from "./flow.jpg";

export const glass = {
  backgroundColor:"#ffffff7a", borderColor:"#ffffffb0", borderWidth:1,
  borderRadius:30, boxShadow:"inset 0px 1px 1px #ffffffaa, 0px 12px 38px #485d9620",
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

export function Button(p:{label:string;run:()=>void;hot?:boolean;danger?:boolean}) {
  const f=feedback();
  return <View role="button" accessibilityLabel={p.label} onPress={p.run} {...f.touch}
    class="h-[38px] justify-center items-center px-4 hover:opacity-90 active:opacity-80"
    style={{...f.motion,borderRadius:24,borderWidth:1,borderColor:"#ffffff85",
      boxShadow:p.hot?"0px 5px 16px #396ff533, inset 0px 1px 2px #ffffff66":"0px 2px 8px #4560990e",
      backgroundColor:p.danger?"#ffe5e3":p.hot?"#2369f7":"#ffffff99",
      backgroundImage:p.hot?"linear-gradient(160deg, #74bcff88, #0050ff44)":"linear-gradient(160deg, #ffffff55, #ffffff00)"}}>
    <Text style={{color:p.hot?"#ffffff":p.danger?"#bf3036":"#293955",fontSize:13,fontWeight:"500"}}>{p.label}</Text>
  </View>;
}

export function Nav(p:{index:number;go:(n:number)=>void;terminal:boolean}) {
  const tab=createMotion({});
  effect(()=>{void tab.play({keyframes:{translateX:[Math.max(p.index,0)*84],scaleX:[p.index<0?.65:1],opacity:[p.index<0?0:1]},spring});});
  return <View class="flex-row p-[4px] items-center" style={{...glass,borderRadius:27}}>
    <View class="absolute left-[4px] w-[84px] h-[36px] rounded-full bg-[#ffffffed]" style={{...tab.style,boxShadow:"0px 3px 10px #3b558123"}}/>
    <Each of={["工作室","历史","终端"]}>{(label,i)=>
      <If when={i()!==2||p.terminal}>
        <View class="w-[84px] h-[36px] items-center justify-center" role="button" onPress={()=>p.go(i())}>
          <Text style={{color:p.index===i()?"#1762eb":"#42506a",fontSize:14,fontWeight:"600"}}>{label()}</Text>
        </View>
      </If>}
    </Each>
  </View>;
}

const colors:Record<string,string[]>={
  codex:["#182445","#4b91ff"], claude:["#fa723e","#ffb084"], gemini:["#6750f7","#52cfff"],
  powershell:["#185ef7","#64c3ff"], cmd:["#1e2842","#5e708c"], wsl:["#f3980c","#ffd15f"]
};
export function Badge(p:{name:string;size?:number}) {
  const s=p.size||42;
  const pair=colors[p.name]||colors.cmd;
  return <View style={{width:s,height:s,borderRadius:s*.34,backgroundColor:pair[0],
    backgroundImage:"linear-gradient(155deg, "+pair[1]+", "+pair[0]+" 88%)",
    boxShadow:"inset 0px 1px 2px #ffffffa0, 0px 4px 10px "+pair[0]+"28"}}>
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
    const gradient=c.createLinearGradient(2,1,32,34);
    gradient.addColorStop(0,"#2cdcf2");gradient.addColorStop(.53,"#2174ff");gradient.addColorStop(1,"#6546f7");
    c.fillStyle=gradient;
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
    class="w-[31%] h-[90px] justify-center px-4 gap-2 hover:opacity-90"
    style={{...f.motion,borderRadius:25,borderWidth:1.5,borderColor:p.active?"#6ea6ff":"#ffffffa0",
      backgroundColor:p.active?"#ffffffde":"#ffffff75",
      boxShadow:p.active?"0px 8px 24px #4580f52e, inset 0px 1px 1px #ffffff":"0px 4px 15px #6076a110"}}>
    <View class="flex-row items-center gap-3">
      <Badge name={p.name}/>
      <Text style={{color:"#1c2843",fontSize:15,fontWeight:"600",flexShrink:1}}>{p.label}</Text>
    </View>
    <View class="absolute right-2 top-2 w-[18px] h-[18px] rounded-full bg-[#2973ff] items-center justify-center" style={mark.style}>
      <Text class="text-[12px] text-white">✓</Text>
    </View>
  </View>;
}
