// The rail includes the handle. Equal gutters on either side cancel out.
export const railWidth=(open:boolean,focus:boolean)=>focus?0:open?248:24;

export function islandLeft(windowWidth:number, rail:number, slotX:number, slotWidth:number, width:number){
  const centered=(windowWidth+rail-width)/2-slotX;
  return Math.max(0,Math.min(centered,slotWidth-width));
}

export type Band<T> = {
  row: number;
  step: number;
  columns: number;
  cells: T[];
  pinned?: T;
};

// Keep a task in one row. An extra, clipped cell carries the old edge through a slide.
export function layout<T>(items:T[], width:number, steps:number[],pin?:T,compact=false):Band<T>[] {
  if (!items.length) return [];
  const capacity=Math.max(1,Math.floor((width+10)/(compact?185:233)));
  const fixed=pin!==undefined && items.includes(pin);
  if(fixed) items=[pin!,...items.filter(x=>x!==pin)];
  const rows=Math.min(4,Math.max(Math.ceil(items.length/capacity),Math.round(Math.sqrt(items.length))));
  const boundary=(i:number)=>fixed && capacity===1 && rows>1
    ? (i===0?0:1+Math.ceil((i-1)*(items.length-1)/(rows-1))) : Math.ceil(i*items.length/rows);
  const result:Band<T>[]=[];
  for (let row=0;row<rows;row++) {
    const pinned=fixed && row===0;
    const begin=boundary(row)+Number(pinned);
    const count=boundary(row+1)-begin;
    const columns=Math.min(count,capacity-Number(pinned));
    if(!columns){
      result.push({row,step:0,columns:0,cells:[],pinned:pin});
      continue;
    }
    const step=count===1?0:steps[row];
    const dir=row%2?-1:1;
    const start=(dir*step-(step && dir===1?1:0))%count;
    const cells=Array.from({length:columns+(step?1:0)},(_,i)=>items[begin+(start+i+count)%count]);
    result.push({row,step,columns,cells,pinned:pinned?pin:undefined});
  }
  return result;
}

export function reorder(order:string[],from:string,to:string) {
  if(from===to || !order.includes(from) || !order.includes(to)) return order;
  const next=order.filter(id=>id!==from);
  next.splice(order.indexOf(to),0,from);
  return next;
}
