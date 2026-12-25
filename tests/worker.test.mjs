import {test} from "node:test";
import assert from "node:assert/strict";
import worker,{verified} from "../src/worker.mjs";
import {commands} from "../src/commands.mjs";
const te=new TextEncoder();
const hex=a=>Buffer.from(a).toString("hex");
const pair=await crypto.subtle.generateKey("Ed25519",true,["sign","verify"]);
const key=hex(await crypto.subtle.exportKey("raw",pair.publicKey));
const request=async (body, timestamp=String(Math.floor(Date.now()/1000)))=>{
  const raw=JSON.stringify(body);
  const sig=hex(await crypto.subtle.sign("Ed25519",pair.privateKey,te.encode(timestamp+raw)));
  return new Request("https://example.com/interactions",{method:"POST",body:raw,headers:{"X-Signature-Ed25519":sig,"X-Signature-Timestamp":timestamp}});
};
let state={enabled:0,channel:null,discount:80,max_posts:5};
const env={GUILD_ID:"123",DISCORD_PUBLIC_KEY:key,SCAN_SECRET:"secret",DB:{
  prepare(sql){let vals=[];return {
    bind(...v){vals=v;return this;},async first(){return {...state};},
    async run(){const field=sql.match(/SET (\w+)=/)[1];state[field]=vals[0];return {success:true};}
  };}
}};
const context={waitUntil(){}};
const cmd=(name,value,extra={})=>({type:2,guild_id:"123",member:{permissions:"32"},data:{name:"deals",options:[{name,options:[{value}]}]},...extra});
const dispatch=async body=>(await worker.fetch(await request(body),env,context)).json();
test("signature and PING",async()=>{
  const req=await request({type:1});
  assert.ok(await verified(req,await req.clone().text(),key));
  assert.deepEqual(await (await worker.fetch(req,env,context)).json(),{type:1});
  const stale=await request({type:1},"1");
  assert.equal((await worker.fetch(stale,env,context)).status,401);
  const unsigned=new Request("https://example.com/interactions",{method:"POST",body:'{"type":1}'});
  assert.equal((await worker.fetch(unsigned,env,context)).status,401);
});
test("commands dynamically set discount",async()=>{
  let r=await dispatch(cmd("discount",65));
  assert.match(r.data.content,/65%/);
  assert.equal(state.discount,65);
  r=await dispatch(cmd("discount",101));
  assert.match(r.data.content,/1 to 100/);
  assert.equal(state.discount,65);
  r=await dispatch(cmd("discount",10,{member:{permissions:"0"}}));
  assert.match(r.data.content,/permission/);
  r=await dispatch(cmd("discount",10,{guild_id:"999"}));
  assert.match(r.data.content,/different test server/);
  assert.equal(state.discount,65);
});
test("config endpoint requires secret",async()=>{
  assert.equal((await worker.fetch(new Request("https://example.com/internal/config"),env,context)).status,403);
  const r=await worker.fetch(new Request("https://example.com/internal/config",{headers:{Authorization:"Bearer secret"}}),env,context);
  assert.equal((await r.json()).discount,65);
});
test("toggle requires channel, supports pause and limits",async()=>{
  assert.match((await dispatch(cmd("toggle",true))).data.content,/Set a channel first/);
  const c=cmd("channel","123456789012345678");
  c.data.resolved={channels:{"123456789012345678":{type:0}}};
  await dispatch(c);
  assert.equal(state.channel,"123456789012345678");
  await dispatch(cmd("toggle",true)); assert.equal(state.enabled,1);
  await dispatch(cmd("toggle",false)); assert.equal(state.enabled,0);
  await dispatch(cmd("limit",7)); assert.equal(state.max_posts,7);
  assert.ok(commands[0].options.some(x=>x.name==="test"));
});
