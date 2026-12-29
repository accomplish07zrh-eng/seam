import { signal, Text, View, Scroll } from "nsh";
import { Input } from "nsh/base";
import { Badge, Button, glass } from "./Flow";

export type Connection={engine:string;url:string;configured:boolean;format:string;model:string};
const names:Record<string,string>={codex:"Codex",claude:"Claude Code",gemini:"Gemini"};
const field="h-[42px] rounded-[16px] px-4 text-[14px] text-[#151515] bg-[#ffffffcc] border border-[#0000000a]";
const caption="text-[13px] text-[#535353]";

export type Probe={requestId:string;ok:boolean;message:string;models?:string[]};
type Props={
  rows:Connection[];saved:string;back:()=>void;save:(fields:Record<string,unknown>)=>void;
  probe:(op:string,fields:Record<string,unknown>)=>void;result:Probe|null;reset:()=>void;
};
const formats:Record<string,string[]>={codex:["responses","chat"],claude:["auto","messages","responses","chat"],gemini:["gemini","chat"]};
const labels:Record<string,string>={auto:"自动",messages:"Anthropic Messages",responses:"OpenAI Responses",chat:"Chat Completions",gemini:"Gemini 原生"};
const routes:Record<string,string>={auto:"根据模型自动选择 Messages 或 Responses",messages:"/v1/messages",responses:"/v1/responses",chat:"/v1/chat/completions",gemini:"/v1beta/models"};
let sequence=0;

function Editor(p:{row:Connection;actions:Props}) {
  const engine=p.row.engine;
  const url=signal(p.row.url),key=signal(""),armed=signal(false),model=signal(p.row.model),fmt=signal(p.row.format);
  const filter=signal(""),id=signal(""),op=signal(""),dirty=signal(false);
  const result=()=>id() && p.actions.result?.requestId===id()?p.actions.result:null;
  const pending=()=>!!id() && !result();
  const models=()=>result()?.models||[];
  const matches=()=>models().filter(m=>m.toLowerCase().includes(filter().trim().toLowerCase()));
  function changed(clear=true){
    dirty.set(true);armed.set(false);
    if(clear){filter.set("");id.set("");p.actions.reset();}
  }
  function fields(){return {engine,url:url().trim(),key:key().trim(),format:fmt(),model:model().trim()};}
  function check(kind:string){
    armed.set(false);filter.set("");op.set(kind);
    id.set("provider-"+(++sequence));
    p.actions.probe(kind==="models"?"models":"probe",{...fields(),requestId:id(),addressOnly:kind==="address"});
  }
  function submit(clear=false) {
    if(clear && !armed()){armed.set(true);return;}
    p.actions.save(clear?{engine,clear}:fields());
    armed.set(false);
  }
  return <View class="gap-3">
    <View class="flex-row items-center gap-2">
      <Each of={formats[engine]} key={f=>f}>{f=>
        <Button tight hot={fmt()===f()} label={labels[f()]} run={()=>{if(fmt()!==f()){fmt.set(f());changed();}}}/>}
      </Each>
    </View>
    <If when={fmt()==="chat"}>
      <Text class={caption}>兼容文本与函数工具，部分原生功能（如内置联网搜索）不可用。</Text>
    </If>
    <Text class={caption}>{"接口地址    "+routes[fmt()]}</Text>
    <Input class={field} accessibilityLabel="接口地址" value={url()} placeholder="https://…" onChange={e=>{url.set(e.value);changed();}}/>
    <Text class={caption}>{names[engine]+"  API Key    ·    更换地址时需重新填写"}</Text>
    <Input masked class={field} accessibilityLabel="API Key" value={key()} onChange={e=>{key.set(e.value);changed();}}
      placeholder={p.row.configured?"已配置，留空沿用当前密钥":"粘贴该引擎的密钥"}/>
    <View class="flex-row gap-2 items-center">
      <Button label={pending() && op()==="probe"?"测试中…":"测试连通性"} run={()=>check("probe")}/>
      <Button label={pending() && op()==="models"?"拉取中…":"拉取模型"} run={()=>check("models")}/>
      <Button label="仅测地址" run={()=>check("address")}/>
    </View>
    <Text style={{fontSize:13,color:result()?.ok===false?"#a63327":"#535353"}}>{pending()?"正在连接…":result()?.message||"测试和拉取只读取模型目录。仅测地址不会发送密钥。"}</Text>
    <Text class={caption}>默认模型</Text>
    <Input class={field} accessibilityLabel="默认模型" value={model()} placeholder="输入模型 ID 或从下方选择" onChange={e=>{model.set(e.value);changed(fmt()==="auto" && !models().length);}}/>
    <If when={models().length>0}>
      <Input class={field} accessibilityLabel="搜索模型" value={filter()} placeholder={"搜索 "+models().length+" 个模型"} onChange={e=>filter.set(e.value)}/>
      <Scroll style={{height:Math.min(144,Math.max(1,matches().length)*42)}}>
        <View class="gap-1">
          <Each of={matches()} key={m=>m}>{m=>
            <Button label={m()} hot={model()===m()} run={()=>{model.set(m());changed(false);}}/>}
          </Each>
          <If when={!matches().length}><Text class={caption}>没有匹配的模型，可直接填写 ID</Text></If>
        </View>
      </Scroll>
    </If>
    <View class="flex-row items-center gap-2 pt-2">
      <Button hot label={"保存 "+names[engine]} run={()=>submit()}/>
      <If when={p.row.configured}>
        <If when={armed()}><Button label="取消" run={()=>armed.set(false)}/></If>
        <Button danger={armed()} label={armed()?"确认清除密钥":"清除密钥"} run={()=>submit(true)}/>
      </If>
      <If when={!dirty() && p.actions.saved===engine}><Text class={caption}>已保存</Text></If>
    </View>
  </View>;
}

export function Connections(p:Props) {
  const engine=signal("codex");
  return <Scroll class="flex-1">
    <View class="items-center px-5 py-4">
      <View class="w-full max-w-[720px] p-6 gap-3" style={glass}>
        <View class="flex-row items-center justify-between">
          <Text class="text-[26px] text-[#111111] font-semibold">API 设置</Text>
          <Button label="返回" run={p.back}/>
        </View>
        <Text class={caption}>各引擎独立保存。新任务使用默认模型，恢复时沿用会话模型，运行中的任务不受影响。</Text>
        <View class="flex-row gap-2">
          <Each of={p.rows} key={r=>r.engine}>{row=>
            <View class="flex-1 rounded-[20px] p-3 gap-2" role="button" accessibilityLabel={names[row().engine]}
              style={{backgroundColor:engine()===row().engine?"#161616":"#ffffffae"}} onPress={()=>engine.set(row().engine)}>
              <View class="flex-row items-center gap-2">
                <Badge name={row().engine} size={27}/>
                <Text style={{fontSize:14,color:engine()===row().engine?"#ffffff":"#111111",fontWeight:"600"}}>{names[row().engine]}</Text>
              </View>
              <Text style={{fontSize:12,color:engine()===row().engine?"#dadada":"#535353"}}>{row().configured?"●  已配置":"○  未配置"}</Text>
            </View>}
          </Each>
        </View>
        <Each of={p.rows.filter(r=>r.engine===engine())} key={r=>r.engine+"-"+r.format+"-"+r.model+"-"+r.url+"-"+p.saved}>{row=>
          <Editor row={row()} actions={p}/>}
        </Each>
        <If when={!p.rows.length}><Text class={caption}>正在读取配置…</Text></If>
      </View>
    </View>
  </Scroll>;
}
