import { cleanup, createMotion, signal, Scroll, Text, View } from "nsh";
import { Input } from "nsh/base";
import { Button, glass, spring } from "./Flow";

export type Review={busy:boolean;pending:{key:string;count:number}[];rows:{id:string;root:string;title:string;cwd:string}[];
  result?:{passed:boolean;branch?:string;head?:string;cwd?:string;log:string;stat?:string;pushed?:boolean}};
const sub="text-[13px] text-[#535353]";
export function Acceptance(p:{data:Review;send:(type:string,v?:Record<string,unknown>)=>void;back:()=>void}){
  const ids=signal<string[]>([]),cmd=signal(""),armed=signal("");
  const m=createMotion({enter:{keyframes:{translateY:[14,0],opacity:[.5,1]},spring}});
  const timer=setInterval(()=>{if(p.data.busy || p.data.pending?.length)p.send("acceptance");},1500);
  cleanup(()=>clearInterval(timer));
  const run=()=>{
    if(armed()!=="run"){armed.set("run");return;}
    armed.set("");p.send("integrate",{ids:ids(),command:cmd()});
  };
  return <Scroll class="flex-1">
    <View class="p-4 gap-4" style={m.style}>
      <View class="flex-row items-center gap-2">
        <Text class="flex-1 text-[24px] text-[#111111] font-semibold">联合验收</Text>
        <Button label="刷新" run={()=>p.send("acceptance")}/><Button label="返回" run={p.back}/>
      </View>
      <Text class={sub}>选择同一仓库中已完成的工作树。按选中顺序合并到新分支，未提交改动会拦截验收。</Text>
      <Each of={p.data.pending||[]}>{job=>
        <View class="flex-row items-center gap-3"><Text class={sub+" flex-1"}>{"等待 "+job().count+" 路完成后自动验收    ·    "+job().key.slice(0,8)}</Text>
          <Button label="取消自动验收" run={()=>p.send("cancel_review",{key:job().key})}/></View>}
      </Each>
      <If when={!p.data.rows.length}>
        <View class="p-5 gap-2" style={glass}>
          <Text class="text-[17px] text-[#161616]">还没有可集成的分支</Text>
          <Text class={sub}>新建时选择独立工作树或独立环境，完成开发并提交后，在终端顶部点「完成」。</Text>
        </View>
      </If>
      <Each of={p.data.rows} key={t=>t.id}>{t=>
        <View class="flex-row gap-3 items-center p-4 bg-[#ffffffaf] rounded-[21px]" role="button" onPress={()=>{
          armed.set("");ids.update(v=>v.includes(t().id)?v.filter(i=>i!==t().id):[...v,t().id]);
        }}>
          <Text class="text-[16px] text-[#191919]">{ids().includes(t().id)?String(ids().indexOf(t().id)+1):"○"}</Text>
          <View class="flex-1 gap-1"><Text class="text-[15px] text-[#171717]">{t().title}</Text>
            <Text class={sub}>{t().root+"   /   seam/"+t().id}</Text>
          </View>
        </View>}
      </Each>
      <If when={!!p.data.rows.length}>
        <Input class="h-[46px] rounded-[18px] px-4 text-[14px] text-[#171717] bg-[#ffffffc9]" value={cmd()}
          placeholder="输入可信的构建与测试命令，留空只试合并" onChange={e=>{cmd.set(e.value);armed.set("");}}/>
        <Text class={sub}>在集成目录按本机权限执行，最长 30 分钟。请确认命令和待合并代码可信。</Text>
        <If when={ids().length && !p.data.busy}><Button hot label={armed()==="run"?"确认创建分支并执行":"开始验收   ·   "+ids().length+" 路"} run={run}/></If>
      </If>
      <If when={p.data.busy}><Text class={sub}>正在创建集成分支并验收，可切换到其他任务。</Text></If>
      <If when={p.data.result}>
        <View class="rounded-[24px] p-5 gap-3 bg-[#171717]">
          <Text class="text-[18px] text-white">{p.data.result?.passed?"验收通过":"尚未通过"}</Text>
          <Text class="text-[12px] text-[#dddddd]" style={{userSelect:"text"}}>{p.data.result?.cwd||""}</Text>
          <Text class="text-[13px] font-mono text-[#eeeeee]" style={{userSelect:"text"}}>{(p.data.result?.stat||"")+"\n"+p.data.result?.log}</Text>
          <If when={p.data.result?.cwd}><Button label="在 VS Code 打开集成目录" run={()=>p.send("open_integration")}/></If>
          <If when={p.data.result?.passed && !p.data.result?.pushed}>
            <Button label={armed()===p.data.result?.branch?"确认推送到 origin":"推送 "+p.data.result?.branch} run={()=>{
              const r=p.data.result!;
              if(armed()!==r.branch){armed.set(r.branch!);return;}
              armed.set("");p.send("push_verified",{head:r.head,branch:r.branch});
            }}/>
          </If>
          <If when={p.data.result?.pushed}><Text class="text-[13px] text-white">集成分支已推送</Text></If>
        </View>
      </If>
    </View>
  </Scroll>;
}
