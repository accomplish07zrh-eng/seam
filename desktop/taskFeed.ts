// PTY previews can keep arriving after the task feed stops. Only task frames
// reset the deadline. A late poll must never replace a newer push or reconnect.
export function taskFeed<T>(read:(signal:AbortSignal)=>Promise<T>, apply:(rows:T)=>void,
                            note:(text:string)=>void, now=Date.now) {
  let last=now(), pending:AbortController|undefined;
  return {
    pushed(){
      last=now();
      pending?.abort();
      pending=undefined;
      note("");
    },
    async check(){
      if(pending || now()-last<7000)return;
      const request=pending=new AbortController();
      const timer=setTimeout(()=>request.abort(),5000);
      try {
        const rows=await read(request.signal);
        if(pending!==request)return;
        apply(rows);
        note("状态推送中断，正在从本机刷新任务。自动验收可能暂停。");
      } catch {
        if(pending===request)note("任务状态暂时无法刷新，当前显示的是上次记录。");
      } finally {
        clearTimeout(timer);
        if(pending===request)pending=undefined;
      }
    }
  };
}
