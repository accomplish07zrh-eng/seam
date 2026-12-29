import { strict as assert } from "node:assert";
import { test } from "node:test";
import { buildBatch, emptyPlan, splitTasks, taskCount } from "../desktop/batchPlan.ts";

test("strict delivery uses explicit budgets and requires a local gate",()=>{
  const p={...emptyPlan(),kind:"same" as const,text:"api",strict:true,reviewer:"claude",repairs:"2"};
  assert.equal(typeof buildBatch(p,"codex"),"string");
  const passed=buildBatch({...p,laneCommand:"npm test"},"codex");
  assert.ok(typeof passed!=="string" && passed.finish && passed.repairs===2 && passed.reviewLimit===3);
  assert.equal(typeof buildBatch({...p,laneCommand:"npm test",repairs:"11"},"codex"),"string");
  const shell=buildBatch({...p,laneCommand:"echo oops"},"cmd");
  assert.ok(typeof shell!=="string" && !shell.strict && !shell.laneCommand && !shell.reviewer && !shell.repairs);
});
test("candidate groups require a common brief and parallel scheduling",()=>{
  const p={...emptyPlan(),kind:"same" as const,text:"api",strict:true,laneCommand:"npm test",count:"2",race:true};
  assert.equal(typeof buildBatch(p,"gemini"),"object");
  assert.equal(typeof buildBatch({...p,sequence:"serial"},"gemini"),"string");
  assert.equal(typeof buildBatch({...p,kind:"split"},"gemini"),"string");
});
test("custom workflow cannot launch without instructions",()=>{
  const p={...emptyPlan(),kind:"same" as const,text:"api",workflow:"自定义"};
  assert.equal(typeof buildBatch(p,"codex"),"string");
  const plan=buildBatch({...p,rules:" first verify "},"codex");
  assert.ok(typeof plan!=="string" && plan.rules==="first verify");
});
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

test("advanced options only run for visible lane types",()=>{
  const plan={...emptyPlan(),kind:"same" as const,text:"test",count:"2",strict:true,laneCommand:"npm test",
    budget:{calls:"30",batch:"50"},nativeReview:true,reviewer:"claude",race:true,ranking:"score",learn:true,reuse:true};
  const a=buildBatch(plan,"codex");
  assert.ok(typeof a!=="string"&&a.nativeReview&&a.ranking==="score"&&a.learn&&a.reuse);
  assert.deepEqual(a.budget,{calls:30,batch:50});
  assert.equal(typeof buildBatch({...plan,reviewCalls:"0"},"codex"),"string");
  assert.equal(typeof buildBatch({...plan,budget:{calls:"-1"}},"codex"),"string");
  const b=buildBatch({...plan,kind:"manual",count:"1"},"codex");
  assert.ok(typeof b!=="string"&&!b.nativeReview&&!b.learn&&!b.ranking&&!b.reuse&&!b.budget.batch);
});
