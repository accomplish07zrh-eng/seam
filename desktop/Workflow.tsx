import { signal, Text, View } from "nsh";
import { Input } from "nsh/base";
import { FileDialog } from "nsh/desktop";
import { readFile } from "fs/promises";
import { Button } from "./Flow";
import type { Plan } from "./batchPlan";

const row="flex-row flex-wrap items-center gap-2";
const sub="text-[12px] text-[#505050]";
const input="rounded-[16px] px-3 text-[14px] text-[#151515] bg-white";
const options=["","自动选择","功能开发","修复缺陷","代码重构","性能优化","UI 还原","测试补全","项目调查","代码审查","自定义"];

export function Workflow(p:{lessons:string;inspect:(path:string)=>void;engineering:boolean;plan:Plan; change:(v:Partial<Plan>)=>void; shared:boolean; count:number;
  remember:(action:string)=>void; switchTree:()=>void}){
  const d=()=>p.plan, open=signal(false), limits=signal(false), hint=signal("");
  async function selectSkill(){
    try{
      const folder=await FileDialog.openFolder({title:"选择含 SKILL.md 的技能目录",buttonLabel:"选择技能",directory:null});
      if(folder)p.inspect(folder);
    }catch{hint.set("无法打开技能目录选择器");}
  }
  async function load(){
    try{
      const path=await FileDialog.openFile({title:"导入 Skill 或工作流说明",filters:[{name:"Markdown",extensions:["md"]}]});
      if(!path)return;
      const body=(await readFile(path,"utf8")).replace(/^\uFEFF?---\r?\n[\s\S]*?\r?\n---\r?\n/,"").trim();
      if(!body||[...body].length>6000){hint.set("请选择 1 至 6000 字的 Markdown 正文，长文件请手动摘取。");return;}
      p.change({rules:body,workflow:"自定义"});hint.set("已导入正文，请检查后再启动。附属脚本和其他文件未导入。");
    }catch{hint.set("无法读取所选文件，请粘贴规则。");}
  }
  function strict(on:boolean){
    if(on&&p.shared)p.switchTree();
    p.change({strict:on,race:false});
  }
  return <View class="rounded-[21px] bg-[#00000007] p-3 gap-3">
    <If when={p.engineering}>
      <View class={row}>
        <Button tight label={"模型预算 "+(limits()?"↑":"↓")} run={()=>limits.update(v=>!v)}/>
        <Text class={sub}>{Object.values(d().budget||{}).some(Number)?"已设置上限 · 跨段累计":"可选 · 默认不限"}</Text>
      </View>
      <If when={limits()}>
        <View class={row}>
          <Each of={[["calls","每路请求"],["batch","整批请求"],["tokens","每路 Token"],["amount","每路估算金额"]]}>{item=>
            <If when={item()[0]!=="batch"||p.count>1}><View class="gap-1">
              <Text class={sub}>{item()[1]}</Text>
              <Input accessibilityLabel={item()[1]} class={input+" h-[36px] w-[122px]"} placeholder="不限"
                value={d().budget?.[item()[0]]||""} onChange={e=>p.change({budget:{...d().budget,[item()[0]]:e.value}})}/>
            </View></If>}
          </Each>
        </View>
        <Text class={sub}>开发、审查和返工共用。请求发出前扣次数，失败也计入。Token 和费用按返回用量累计，达到上限拦截后续请求。金额使用值守单价。</Text>
      </If>
    </If>
    <If when={d().kind!=="manual"}>
      <View class={row}>
        <Text class={sub}>工作流</Text>
        <Button tight label={(d().workflow||"按原指令")+(open()?"  ↑":"  ↓")} run={()=>open.update(v=>!v)}/>
        <If when={!!d().skills.length}><Text class={sub}>{"技能 "+d().skills.length}</Text></If>
        <If when={!!d().rules}><Text class={sub}>已附加规则</Text></If>
      </View>
      <If when={open()}>
        <View class={row}><Each of={options}>{v=>
          <Button tight label={v()||"按原指令"} hot={d().workflow===v()} run={()=>p.change({workflow:v()})}/>}
        </Each></View>
        <Text class={sub}>自动选择会按每路指令在本机匹配。附加规则随交接保留，启动后会发给模型。</Text>
        <Input multiline accessibilityLabel="附加工作流规则" class={input+" h-[112px] p-3"} placeholder="项目约定、验收标准或自定义步骤，最多 6000 字"
          value={d().rules} onChange={e=>p.change({rules:e.value})}/>
        <View class={row}>
          <If when={p.engineering}><Button tight label="添加技能目录" run={()=>{void selectSkill();}}/></If>
          <Button tight label="仅导入正文" run={()=>{void load();}}/>
          <Button tight label="读取项目经验" run={()=>p.remember("read")}/>
          <Button tight label="保存为项目经验" run={()=>p.remember("save")}/>
          <Button tight label="清空本次" run={()=>p.change({rules:"",workflow:"",skills:[]})}/>
        </View>
        <Each of={d().skills} key={s=>s.path}>{s=>
          <View class="gap-1">
            <View class={row}><Text class={sub}>{s().name+"  ·  "+s().files+" 个文件"}</Text>
              <Button tight label="移除" run={()=>p.change({skills:d().skills.filter(v=>v.path!==s().path)})}/>
            </View>
            <Text class={sub}>{s().description+"  ·  "+s().path}</Text>
            <Text class={sub}>{s().resources.slice(0,5).join("   ")}</Text>
          </View>}
        </Each>
        <If when={d().skills.length>0}><Text class={sub}>只选择可信目录。模型将读取 SKILL.md，可使用附属资料并按本机权限运行脚本。内容变化后需要重新选择。</Text></If>
        <Text class={sub}>{hint()||"项目经验按所选目录保存在本机，手动读取后才使用。"}</Text>
      </If>
    </If>
    <View class={row}>
      <Text class={sub}>完成条件</Text>
      <If when={d().kind!=="manual"}><Button tight hot={!d().strict&&d().finish} label="AI 确认" run={()=>p.change({strict:false,finish:true,race:false})}/></If>
      <Button tight hot={!d().strict&&(!d().finish||d().kind==="manual")} label="手动确认" run={()=>p.change({strict:false,finish:false,race:false})}/>
      <Button tight hot={d().strict} label="单路验收" run={()=>strict(true)}/>
    </View>
    <If when={d().strict}>
      <Text class={sub}>每路提交后在自己的工作树执行。命令通过且代码未变才放行。仅填可信命令，最长 30 分钟。</Text>
      <If when={p.shared}><Button label="切换到独立工作树" run={p.switchTree}/></If>
      <Input accessibilityLabel="单路验收命令" class={input+" h-[42px] font-mono"} placeholder="例如 npm test" value={d().laneCommand} onChange={e=>p.change({laneCommand:e.value})}/>
      <If when={d().kind!=="manual"}>
        <View class={row}>
          <Text class={sub}>独立审查</Text>
          <Each of={["","codex","claude","gemini"]}>{v=>
            <Button tight label={v()||"关闭"} hot={v()===d().reviewer} run={()=>p.change({reviewer:v()})}/>}
          </Each>
        </View>
        <If when={!!d().reviewer}>
          <View class={row}><Text class={sub}>自动审查上限</Text>
            <Input accessibilityLabel="自动审查上限" class={input+" h-[34px] w-[62px]"} value={d().reviewLimit} onChange={e=>p.change({reviewLimit:e.value})}/>
            <Text class={sub}>次 / 路 · 0 不限，手动复验可追加请求</Text>
          </View>
          <If when={p.engineering}>
            <View class={row}>
              <Button tight label="文本审查" hot={!d().nativeReview} run={()=>p.change({nativeReview:false})}/>
              <Button tight label="独立终端复测" hot={d().nativeReview} run={()=>p.change({nativeReview:true})}/>
            </View>
          </If>
          <If when={d().nativeReview}>
            <View class={row}><Text class={sub}>每次审查最多</Text>
              <Input accessibilityLabel="每次审查请求上限" class={input+" h-[34px] w-[62px]"} value={d().reviewCalls} onChange={e=>p.change({reviewCalls:e.value})}/>
              <Text class={sub}>次请求 · 1 至 90</Text>
            </View>
            <Input accessibilityLabel="复测命令" class={input+" h-[42px] font-mono"} value={d().reproduce} placeholder="可选，留空在干净副本中重跑单路验收命令" onChange={e=>p.change({reproduce:e.value})}/>
            <Text class={sub}>先复制提交并复测，再启动独立原生终端核对差异。审查模型可按本机权限使用工具，副本不限制系统访问。仅用于可信代码。审查最长 15 分钟。</Text>
          </If>
          <If when={!d().nativeReview}><Text class={sub}>本地通过后发起一次独立模型请求，发送任务、代码差异和测试输出片段，会消耗额度。审查模型不执行命令。</Text></If>
        </If>
        <View class={row}><Text class={sub}>自动返工上限</Text>
          <Input accessibilityLabel="自动返工上限" class={input+" h-[34px] w-[62px]"} value={d().repairs} onChange={e=>p.change({repairs:e.value})}/>
          <Text class={sub}>次 / 路 · 0 关闭，最多 10 次</Text>
        </View>
        <If when={d().repairs!=="0"}><Text class={sub}>自动交付失败时，向原终端发送失败摘要，会消耗额度。手动复验不触发返工。</Text></If>
        <If when={d().kind==="same"&&p.count>1&&d().sequence==="parallel"}>
          <Button hot={d().race} label={d().race?"✓ 多方案对比":"多方案对比"} run={()=>p.change({race:!d().race})}/>
          <Text class={sub}>不同引擎可在各路分工中选择。到联合验收页对比通过的方案，选一个集成。</Text>
          <If when={d().race&&p.engineering}>
            <View class={row}>
              <Each of={[["","自己选"],["small","改动最少"],["score","测试得分最高"]]}>{v=>
                <Button tight label={v()[1]} hot={d().ranking===v()[0]} run={()=>p.change({ranking:v()[0]})}/>}
              </Each>
            </View>
            <If when={!!d().ranking}><Text class={sub}>{d().ranking==="score"?"由可信验收命令单独输出一行 SEAM_SCORE=数字，越高越好。":"按 Git 新增和删除的行数之和比较。"}全部候选通过后评选。同分或数据不完整时手动选，不自动合并。</Text></If>
          </If>
        </If>
        <If when={p.engineering}>
          <View class={row}>
            <Text class={sub}>项目经验</Text>
            <Button tight hot={d().learn} label={d().learn?"✓ 通过后积累":"通过后积累"} run={()=>p.change({learn:!d().learn})}/>
            <Button tight hot={d().reuse} label={d().reuse?"✓ 启动时复用":"启动时复用"} run={()=>p.change({reuse:!d().reuse})}/>
            <Button tight label="查看经验" run={()=>p.remember("lessons")}/>
          </View>
          <If when={d().learn||d().reuse}><Text class={sub}>按原目录保存最近 20 条验证摘要。复用时会将最近 2400 字发给开发模型。手动规则单独保留。</Text></If>
          <If when={!!p.lessons}>
            <Text class={sub} style={{userSelect:"text"}}>{p.lessons}</Text>
            <View class={row}><Button tight label="清除自动经验" run={()=>p.remember("clearLessons")}/></View>
          </If>
        </If>
      </If>
    </If>
  </View>;
}
