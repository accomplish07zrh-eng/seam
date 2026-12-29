import { strict as assert } from "node:assert";
import { test } from "node:test";
import { layout, reorder, railWidth, islandLeft } from "../desktop/layout.ts";

test("four rows at most, every task appears, no duplicate visible cells", () => {
  for (const width of [600, 990, 1660]) {
    for (const count of [0, 1, 2, 3, 4, 5, 8, 12, 15, 16, 17, 33, 100]) {
      const ids=Array.from({length:count}, (_,i)=>i);
      const seen=new Set<number>();
      for (let step=0;step<=Math.ceil(count/4);step++) {
        const rows=layout(ids,width,Array(4).fill(step));
        assert.ok(rows.length<=4);
        const visible=rows.flatMap(b=>b.row%2?b.cells.slice(0,b.columns):b.cells.slice(-b.columns));
        assert.equal(new Set(visible).size,visible.length);
        if(width>=990 && count<=16) assert.equal(visible.length,count);
        visible.forEach(id=>seen.add(id));
      }
      assert.deepEqual(seen,new Set(ids));
    }
  }
});

test("odd and even rows slide opposite ways, independent of other rows", () => {
  const rows=layout(Array.from({length:16},(_,i)=>i+1),1000,[1,1,0,0]);
  assert.deepEqual(rows.map(b=>b.cells),[[1,2,3,4,1],[8,5,6,7,8],[9,10,11,12],[13,14,15,16]]);
});

test("pin stays fixed without hiding other lanes, even in a one-column view",()=>{
  for(const width of [230,570,990,1600]) for(const count of [1,2,4,7,16,29,61]){
    const tasks=Array.from({length:count},(_,i)=>i);
    for(const compact of [true,false]){
      const seen=new Set<number>();
      for(let step=0;step<count;step++){
        const bands=layout(tasks,width,Array(4).fill(step),0,compact);
        assert.equal(bands[0].pinned,0);
        assert.ok(bands.length<=4);
        const visible=[0,...bands.flatMap(b=>b.row%2?b.cells.slice(0,b.columns):b.cells.slice(-b.columns))];
        assert.equal(visible.length,new Set(visible).size);
        visible.forEach(id=>seen.add(id));
      }
      assert.deepEqual(seen,new Set(tasks));
    }
  }
});

test("drag reorders in either direction and ignores expired tasks",()=>{
  const ids=["a","b","c"];
  assert.deepEqual(reorder(ids,"a","b"),["b","a","c"]);
  assert.deepEqual(reorder(ids,"c","a"),["c","a","b"]);
  assert.equal(reorder(ids,"missing","a"),ids);
});

test("capsule follows the workspace center and stops before the toolbar buttons",()=>{
  for(const w of [900,1099,1100,1260,1920]){
    const left=w<1100?260:418,width=w<1100?138:188;
    const center=(open:boolean,focus=false)=>left+width/2+
      islandLeft(w,railWidth(open,focus),left,w-left-106,width);
    assert.equal(center(true),w/2+124);
    assert.equal(center(false),w/2+12);
    assert.equal(center(false,true),w/2);
    assert.equal(center(true)-center(false),112);
  }
  assert.equal(islandLeft(900,248,342,170,138),32);
  assert.ok(islandLeft(900,248,342,244,138)>islandLeft(900,24,342,244,138));
  assert.equal(islandLeft(900,0,410,270,138),0);
});
