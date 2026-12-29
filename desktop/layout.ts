export type Band<T> = {
  row: number;
  step: number;
  columns: number;
  cells: T[];
};

// Keep a task in one row. An extra, clipped cell carries the old edge through a slide.
export function layout<T>(items:T[], width:number, steps:number[]):Band<T>[] {
  if (!items.length) return [];
  const capacity=Math.max(1,Math.floor((width+10)/233));
  const rows=Math.min(4,Math.max(Math.ceil(items.length/capacity),Math.round(Math.sqrt(items.length))));
  const result:Band<T>[]=[];
  for (let row=0;row<rows;row++) {
    const begin=Math.ceil(row*items.length/rows);
    const count=Math.ceil((row+1)*items.length/rows)-begin;
    const columns=Math.min(count,capacity);
    const step=count===1?0:steps[row];
    const dir=row%2?-1:1;
    const start=(dir*step-(step && dir===1?1:0))%count;
    const cells=Array.from({length:columns+(step?1:0)},(_,i)=>items[begin+(start+i+count)%count]);
    result.push({row,step,columns,cells});
  }
  return result;
}
