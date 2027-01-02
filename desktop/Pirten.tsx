import { signal, Text, View, WebView, type WebViewNavigation, type WebViewRef } from "nsh";

const HOME="https://free.pirten.com/";

/** Pirten's own site. The person signs in on the page; Seam never sees the password. */
export function Pirten(p:{ready:(read:(()=>Promise<{url:string;title:string;text:string}>)|undefined)=>void}) {
  let web!:WebViewRef;
  const nav=signal<WebViewNavigation|null>(null), failed=signal("");
  const tool=(label:string,run:()=>void,on=true)=><View role="button" accessibilityLabel={label} onPress={run}
    class="h-8 px-3 rounded-full bg-[#ffffffd9] items-center justify-center" style={{opacity:on?1:.4}}>
    <Text class="text-[13px] text-[#202020]">{label}</Text>
  </View>;
  return <View class="flex-1 gap-2 px-4 pb-4">
    <View class="flex-row items-center gap-2">
      {tool("后退",()=>web.goBack(),!!nav()?.canGoBack)}
      {tool("刷新",()=>{failed.set("");web.reload();})}
      {tool("首页",()=>web.load({src:HOME}))}
      <Text style={{numberOfLines:1}} class="flex-1 text-[12px] text-[#535353]">{failed()||nav()?.url||"正在打开…"}</Text>
    </View>
    <View class="flex-1 rounded-[22px] overflow-hidden bg-[#ffffff]">
      <WebView ref={web} src={HOME} class="rounded-[22px]" style={{flex:1}} onNavigationStateChange={n=>nav.set(n)}
        onLoad={()=>{failed.set("");p.ready(async()=>{
          const {value}=await web.evaluate("({url:location.origin+location.pathname,title:document.title,text:document.body.innerText.slice(0,60000)})",{timeout:8000});
          return value as {url:string;title:string;text:string};
        });}}
        onError={e=>failed.set("页面没打开   "+e.message)}/>
    </View>
  </View>;
}
