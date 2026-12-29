import { strict as assert } from "node:assert";
import { test } from "node:test";
import { layout, reorder } from "../desktop/layout.ts";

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
