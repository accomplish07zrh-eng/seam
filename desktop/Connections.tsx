import { signal, Text, View, Scroll } from "nsh";
import { Input } from "nsh/base";
import { Badge, Button, glass } from "./Flow";

export type Connection={engine:string;url:string;configured:boolean};
const names:Record<string,string>={codex:"Codex",claude:"Claude Code",gemini:"Gemini"};
const field="h-[46px] rounded-[16px] px-4 text-[14px] text-[#151515] bg-[#ffffffcc] border border-[#0000000a]";
const caption="text-[13px] text-[#535353]";

function Editor(p:{row:Connection;save:(fields:Record<string,unknown>)=>void}) {
  const url=signal(p.row.url),key=signal(""),armed=signal(false);
  function submit(clear=false) {
    if(clear && !armed()){armed.set(true);return;}
    p.save({engine:p.row.engine,url:url().trim(),key:clear?"":key().trim(),clear});
    key.set("");armed.set(false);
  }
  return <View class="gap-3">
    <Text class={caption}>接口根地址（不含 /v1 或 /v1beta）</Text>
    <Input class={field} accessibilityLabel="接口根地址" value={url()} placeholder="https://…" onChange={e=>{armed.set(false);url.set(e.value);}}/>
    <Text class={caption}>{names[p.row.engine]+"  API Key"}</Text>
    <Input masked class={field} accessibilityLabel="API Key" value={key()} onChange={e=>{armed.set(false);key.set(e.value);}}
      placeholder={p.row.configured?"已配置，输入新密钥可替换":"粘贴该引擎的密钥"}/>
    <Text class={caption}>密钥保存在本机 Seam 配置中。更换地址时，请重新填写密钥。</Text>
    <View class="flex-row items-center gap-2 pt-2">
      <Button hot label={"保存 "+names[p.row.engine]} run={()=>submit()}/>
      <If when={p.row.configured}>
        <If when={armed()}><Button label="取消" run={()=>armed.set(false)}/></If>
        <Button danger={armed()} label={armed()?"确认清除密钥":"清除密钥"} run={()=>submit(true)}/>
      </If>
    </View>
  </View>;
}

export function Connections(p:{probe:(engine:string)=>void;rows:Connection[];saved:string;back:()=>void;save:(fields:Record<string,unknown>)=>void}) {
  const engine=signal("codex");
  return <Scroll class="flex-1">
    <View class="items-center px-5 py-4">
      <View class="w-full max-w-[720px] p-7 gap-5" style={glass}>
        <View class="flex-row items-center justify-between">
          <Text class="text-[26px] text-[#111111] font-semibold">API 设置</Text>
          <Button label="返回" run={p.back}/>
        </View>
        <Text class={caption}>每个引擎独立连接。保存后，新建和恢复的任务会使用新配置，正在运行的任务保持原连接。</Text>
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
        <Each of={p.rows.filter(r=>r.engine===engine())} key={r=>r.engine}>{row=>
          <Editor row={row()} save={p.save}/>}
        </Each>
        <Button label="测试已保存地址的连通性" run={()=>p.probe(engine())}/>
        <If when={p.saved===engine()}><Text class={caption}>{names[engine()]+" 的设置已保存"}</Text></If>
        <If when={!p.rows.length}><Text class={caption}>正在读取配置…</Text></If>
      </View>
    </View>
  </Scroll>;
}
