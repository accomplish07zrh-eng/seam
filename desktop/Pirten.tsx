import { signal, Text, View, WebView, type WebViewNavigation, type WebViewRef } from "nsh";

const HOME="https://free.pirten.com/";
const PRESSABLE="button,[role=button],[role=tab],summary,a:not([href])";
const PAGE=`({url:location.origin+location.pathname,title:document.title,ready:document.readyState==="complete"&&!!document.body?.innerText.trim(),
  text:(document.body?.innerText||"").slice(0,60000),
  links:[...new Set([...document.querySelectorAll("a[href]")].filter(a=>a.origin===location.origin).map(a=>a.pathname+"  "+a.innerText.trim()))],
  buttons:[...new Set([...document.querySelectorAll(${JSON.stringify(PRESSABLE)})].filter(b=>b.offsetParent).map(b=>(b.innerText||b.ariaLabel||"").trim().replace(/\\s+/g," ")).filter(Boolean))]})`;

export type SitePage={url:string;title:string;text:string;links:string[];buttons:string[]};
export type ReadSite=(to:{path?:string;click?:string})=>Promise<SitePage>;

/** Press the one visible control with exactly this label. */
const press=(label:string)=>`(()=>{const all=[...document.querySelectorAll(${JSON.stringify(PRESSABLE+",a[href]")})]
  .filter(b=>b.offsetParent&&(b.innerText||b.ariaLabel||"").trim().replace(/\\s+/g," ")===${JSON.stringify(label)});
  if(all.length===1)all[0].click();return all.length;})()`;

/** Pirten's own site. The person signs in on the page; Seam never sees the password. */
export function Pirten(p:{ready:(read:ReadSite)=>void}) {
  let web!:WebViewRef;
  const nav=signal<WebViewNavigation|null>(null), failed=signal("");
  const pause=(ms:number)=>new Promise<void>(done=>{setTimeout(done,ms);});
  const look=async()=>(await web.evaluate(PAGE,{timeout:8000})).value as SitePage&{ready:boolean};
  /** Open a page or press a control first if asked to, then wait until the text stops changing. */
  const read:ReadSite=async({path,click})=>{
    if(path){web.load({src:HOME+path.replace(/^\/+/,"")});await pause(1500);}
    if(click){
      const found=(await web.evaluate(press(click),{timeout:8000})).value as number;
      if(found!==1)throw new Error(found?`「${click}」有 ${found} 处，分不清是哪一个`:`这页没有「${click}」`);
      await pause(900);
    }
    let now=await look();
    for(let i=0;(path||click||!now.ready)&&i<12;i++){
      await pause(900);
      const next=await look(), settled=next.ready&&next.text===now.text;
      now=next;
      if(settled)break;
    }
    const {ready:_,...row}=now;
    return row;
  };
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
        onLoad={()=>{failed.set("");p.ready(read);}}
        onError={e=>failed.set("页面没打开   "+e.message)}/>
    </View>
  </View>;
}
