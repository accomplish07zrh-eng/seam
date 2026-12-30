import { test } from "node:test";
import { strict as assert } from "node:assert";
import { taskFeed } from "../desktop/taskFeed.ts";

test("silent task stream falls back to local reads and push wins over late polls",async()=>{
  let time=0, calls=0, note="", resolve!:(v:string)=>void;
  const seen:string[]=[];
  const feed=taskFeed(signal=>{
    calls++;
    if(calls===1)return Promise.resolve("waiting");
    return new Promise<string>(r=>{resolve=r;});
  },value=>seen.push(value),text=>note=text,()=>time);
  time=6000;
  await feed.check();
  assert.equal(calls,0);
  time=8000;
  await feed.check();
  assert.deepEqual(seen,["waiting"]);
  assert.match(note,/本机/);
  const late=feed.check();
  await feed.check();
  assert.equal(calls,2);
  feed.pushed();
  resolve("retrying");
  await late;
  assert.equal(note,"");
  assert.deepEqual(seen,["waiting"]);
  await feed.check();
  assert.equal(calls,2);
});

test("failed read preserves the last snapshot and reports staleness until recovery",async()=>{
  let time=0, note="";
  const feed=taskFeed(async()=>{throw Error();},()=>assert.fail(),v=>note=v,()=>time);
  time=9000;
  await feed.check();
  assert.match(note,/上次记录/);
  feed.pushed();
  assert.equal(note,"");
});
