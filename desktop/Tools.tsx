import { Clipboard, createMotion, signal, Scroll, Text, View } from "nsh";
import { Command, Input, ShortcutInput, type CommandItem } from "nsh/base";
import { Button, glass, spring } from "./Flow";

const label="text-[13px] text-[#303030]";
const field="h-[44px] text-[14px] text-[#161616] rounded-[17px] bg-[#ffffffcc] px-4";
export const keys:Record<string,string>={
  palette:"ctrl+shift+p",new:"ctrl+shift+t",studio:"ctrl+shift+o",sidebar:"ctrl+shift+b",recent:"ctrl+tab",
  help:"ctrl+shift+j",image:"ctrl+shift+v",find:"ctrl+shift+f",focus:"ctrl+shift+enter",left:"alt+left",right:"alt+right",
  ...Object.fromEntries(Array.from({length:9},(_,i)=>["slot"+i,"alt+"+(i+1)]))
};
export const commands:Record<string,string>={
  image:"预览粘贴到主终端",acceptance:"联合验收与推送",night:"夜间值守与工作摘要",new:"新建终端",studio:"并行总览",find:"搜索终端和交接记录",recent:"上一个任务",focus:"切换专注模式",
  editor:"在 VS Code 打开",cursor:"在 Cursor 打开",git:"查看 Git 变更",help:"下一个待处理任务",
  recovery:"恢复工作区",settings:"API 设置",keys:"自定义快捷键",sidebar:"显示或隐藏侧栏",
  left:"聚焦左侧终端",right:"聚焦右侧终端",palette:"命令面板",
  ...Object.fromEntries(Array.from({length:9},(_,i)=>["slot"+i,"任务 "+(i+1)]))
};

export function Palette(p:{items:CommandItem[];pick:(key:string)=>void;close:()=>void}){
  const m=createMotion({enter:{keyframes:{scale:[.97,1],translateY:[-14,0]},spring}});
  return <View class="absolute inset-0 items-center pt-[76px] bg-[#00000038]" style={{zIndex:90}}>
    <View class="absolute inset-0" onPress={p.close}/>
    <View class="w-[590px] p-4 gap-2" style={{...glass,...m.style,backgroundColor:"#f7f7f7f5"}}>
      <Command class="w-full" autoFocus placeholder="输入指令、目录或任务名…" items={p.items}
        searchClass={field} listClass="max-h-[340px] mt-2" groupClass="text-[11px] px-3 py-2 text-[#777777]"
        itemClass="text-[14px] text-[#181818] rounded-[14px] px-3 h-[39px] focus:bg-[#dedede] hover:bg-[#eaeaea]"
        onSelect={e=>p.pick(e.id)} onCancel={p.close}/>
      <Text class="text-[11px] px-3 text-[#666666]">↑ ↓  选择     Enter  打开     Esc  退出</Text>
    </View>
  </View>;
}

export function Shortcuts(p:{bindings:Record<string,string>;save:(v:Record<string,string>)=>void;back:()=>void}){
  const draft=signal({...p.bindings});
  return <View class="flex-1 gap-3 p-4">
    <View class="flex-row items-center gap-2">
      <Text class="flex-1 text-[22px] font-semibold text-[#111111]">快捷键</Text>
      <Button label="默认" run={()=>draft.set({...keys})}/><Button label="返回" run={p.back}/>
      <Button label="保存" hot run={()=>p.save(draft())}/>
    </View>
    <Text class={label}>点按后录入组合键，退格清除。留空可交由原生终端处理。</Text>
    <Scroll class="flex-1"><View class="gap-2">
      <Each of={Object.keys(keys)}>{id=><View class="flex-row items-center gap-3">
        <Text class={label+" flex-1"}>{commands[id()]}</Text>
        <ShortcutInput class={field+" w-[240px]"} value={draft()[id()]} onChange={e=>draft.update(v=>({...v,[id()]:e.value}))}/>
      </View>}</Each>
    </View></Scroll>
  </View>;
}

export type Hit={id:string;line:string};
export function Finder(p:{targets:{id:string;title:string}[];relay:(id:string,text:string)=>void;link:(id:string,url:string)=>void;hits:Hit[];query:(q:string)=>void;open:(id:string)=>void;name:(id:string)=>string;
  editor:(id:string,path:string)=>void;back:()=>void;draft:(id:string,line:string)=>void}){
  const q=signal(""),relay=signal("");
  const link=(s:string)=>s.match(/https?:\/\/(?:localhost|127\.0\.0\.1):\d+(?:\/[^\s]*)?/)?.[0];
  const path=(s:string)=>s.match(/(?:[A-Za-z]:[\\/])?[\w./\\-]+\.[\w]+:\d+(?::\d+)?/)?.[0];
  return <View class="flex-1 gap-3 p-4">
    <View class="flex-row items-center gap-2">
      <Input class={field+" flex-1"} autoFocus placeholder="搜索运行中终端、历史分段及交接卡" value={q()} onChange={e=>q.set(e.value)} onSubmit={()=>p.query(q())}/>
      <Button hot label="搜索" run={()=>p.query(q())}/><Button label="返回" run={p.back}/>
    </View>
    <Text class={label}>当前结果 {String(p.hits.length)} 条，留空可查看各路末屏。选中一条可带入新任务。</Text>
    <If when={relay()}>
      <View class="gap-2 p-3 rounded-[20px] bg-[#ffffffcc]">
        <Text class={label} style={{numberOfLines:2}}>{"选择目标，仅填入不提交    "+relay()}</Text>
        <View class="flex-row gap-1 flex-wrap">
          <Button label="取消" run={()=>relay.set("")}/>
          <Each of={p.targets}>{t=><Button label={t().title} run={()=>{p.relay(t().id,relay());relay.set("");}}/>}</Each>
        </View>
      </View>
    </If>
    <Scroll class="flex-1"><View class="gap-2">
      <Each of={p.hits}>{h=><View class="gap-2 bg-[#ffffffa0] rounded-[20px] p-3">
        <View class="flex-row gap-2 items-center">
          <Text class={"flex-1 "+label} style={{numberOfLines:1}}>{p.name(h().id)}</Text>
          <If when={link(h().line)}><Button label="打开服务" run={()=>p.link(h().id,link(h().line)!)}/></If>
          <If when={path(h().line)}><Button label="定位文件" run={()=>p.editor(h().id,path(h().line)!)}/></If>
          <If when={p.targets.length}><Button label="转交" run={()=>relay.set(h().line)}/></If>
          <Button label="复制" run={()=>{void Clipboard.writeText(h().line);}}/>
          <Button label="新任务" run={()=>p.draft(h().id,h().line)}/><Button label="进入" run={()=>p.open(h().id)}/>
        </View>
        <Text class="text-[13px] font-mono text-[#161616]" style={{userSelect:"text"}}>{h().line}</Text>
      </View>}</Each>
    </View></Scroll>
  </View>;
}
