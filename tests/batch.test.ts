import { strict as assert } from "node:assert";
import { test } from "node:test";
import { buildBatch, emptyPlan, splitTasks, taskCount } from "../desktop/batchPlan.ts";

test("blank lines delimit tasks, not hard returns or wrapped text",()=>{
  assert.deepEqual(splitTasks("\r\n A\r\nB  \r\n \t \r\n\r\nC\nD \n\n"),["A\nB","C\nD"]);
  assert.deepEqual(splitTasks(" \n\n\t "),[]);
  assert.deepEqual(splitTasks("一\n  二\n　\n 三 "),["一\n  二","三"]);
  assert.deepEqual(splitTasks("one\rtwo\r\rthree"),["one\ntwo","three"]);
});
test("split count, engines and custom predecessors",()=>{
  const p={...emptyPlan(),kind:"split" as const,text:"API\nverify\n\npage\n\ntest",count:"16",
    sequence:"custom" as const,engines:{2:"gemini"},needs:{3:"1，2,2"}};
  assert.equal(taskCount(p,"codex"),3);
  const out=buildBatch(p,"codex");
  assert.ok(typeof out!=="string");
  assert.equal(out.jobs[1].engine,"gemini");
  assert.equal(out.jobs[0].prompt,"API\nverify");
  assert.deepEqual(out.jobs[2].needs,[1,2]);
  assert.equal(typeof buildBatch({...p,needs:{1:"2"}},"codex"),"string");
});
test("fixed concurrency is independent of batch size",()=>{
  const p={...emptyPlan(),kind:"same" as const,text:"a\n\nb",count:"16",concurrency:"fixed" as const,slots:"6"};
  const b=buildBatch(p,"claude");
  assert.ok(typeof b!=="string");
  assert.equal(b.jobs.length,16);
  assert.equal(b.parallelism,6);
  assert.ok(b.jobs.every(j=>j.prompt===p.text));
  assert.equal(typeof buildBatch({...p,slots:"0"},"claude"),"string");
  const manual=buildBatch(p,"cmd");
  assert.ok(typeof manual!=="string" && manual.jobs.every(t=>!t.prompt));
});
test("invalid tasks rejected, single job ignores hidden batch settings",()=>{
  const p={...emptyPlan(),kind:"split" as const,sequence:"serial" as const};
  for(const text of ["","A\n\n-B","z".repeat(1801)])assert.equal(typeof buildBatch({...p,text},"codex"),"string");
  const b=buildBatch({...p,text:"single\nline"},"codex");
  assert.ok(typeof b!=="string"&&!b.serial&&b.count===1&&b.parallelism===0);
});
