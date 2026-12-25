const textEncoder = new TextEncoder();
const json = (value, status=200) => Response.json(value,{status});
const reply = (content) => json({type:4,data:{content,flags:64,allowed_mentions:{parse:[]}}});
const hex = (value) => Uint8Array.from(value.match(/.{2}/g)||[], s=>parseInt(s,16));
export async function verified(request, raw, publicKey, now=Date.now()) {
  const signature=request.headers.get("X-Signature-Ed25519")||"";
  const timestamp=request.headers.get("X-Signature-Timestamp")||"";
  if (!/^[a-f0-9]{128}$/i.test(signature)||!/^[a-f0-9]{64}$/i.test(publicKey||"")||!/^\d+$/.test(timestamp)) return false;
  if (Math.abs(now/1000-Number(timestamp))>300) return false;
  try {
    const key=await crypto.subtle.importKey("raw",hex(publicKey),{name:"Ed25519"},false,["verify"]);
    return await crypto.subtle.verify("Ed25519",key,hex(signature),textEncoder.encode(timestamp+raw));
  } catch { return false; }
}
const unix = () => Math.floor(Date.now()/1000);
const cutoff = () => unix()-30*86400;
const settings = env => env.DB.prepare("SELECT channel, discount, enabled, max_posts FROM settings WHERE id=1").first();
const update = (env, sql, value) => env.DB.prepare(sql).bind(value).run();
function status(s) {
  return `**Steam deals settings**\nStatus: ${s.enabled?"Enabled":"Paused"}\nChannel: ${s.channel?"<#"+s.channel+">":"Not selected"}\nMinimum discount: ${s.discount}%\nCurrency: INR (India)\nMaximum posts: ${s.max_posts} per scan`;
}
async function discord(token, path, body) {
  return fetch("https://discord.com/api/v10"+path,{method:"POST",headers:{"Authorization":"Bot "+token,"Content-Type":"application/json"},body:JSON.stringify(body)});
}
async function testMessage(env, interaction, channel) {
  let message;
  try {
    const response=await discord(env.DISCORD_BOT_TOKEN,"/channels/"+channel+"/messages",{
      allowed_mentions:{parse:[]},embeds:[{title:"Steam alert test — not an actual offer",description:"Your Steam deals channel is configured correctly.",color:0x1b9bf0,fields:[{name:"Discount",value:"80% (example)",inline:true},{name:"Original price",value:"₹1,000",inline:true},{name:"Sale price",value:"₹200",inline:true}]}]
    });
    message=response.ok?"Test alert sent to <#"+channel+">.":"Test failed (Discord HTTP "+response.status+"). Check the bot's channel permissions.";
  } catch {message="Test failed: Discord request could not be completed.";}
  await fetch(`https://discord.com/api/v10/webhooks/${interaction.application_id}/${interaction.token}/messages/@original`,{
    method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({content:message,allowed_mentions:{parse:[]}})
  });
}
async function handleCommand(i,env,ctx) {
  if(i.guild_id!==env.GUILD_ID) return reply("This bot is configured for a different test server.");
  if(!i.member || (BigInt(i.member.permissions||"0") & 40n)===0n) return reply("Manage Server permission is required.");
  if(i.data?.name!=="deals") return reply("Unknown command.");
  const sub=i.data.options?.[0], value=sub?.options?.[0]?.value;
  switch(sub?.name) {
    case "discount":
      if(!Number.isInteger(value)||value<1||value>100) return reply("Enter a discount from 1 to 100.");
      await update(env,"UPDATE settings SET discount=? WHERE id=1",value); break;
    case "channel": {
      const channel=i.data.resolved?.channels?.[value];
      if(!/^\d{17,20}$/.test(value||"")||![0,5].includes(channel?.type)) return reply("Choose a server text or announcement channel.");
      await update(env,"UPDATE settings SET channel=? WHERE id=1",value); break;
    }
    case "toggle":
      if(typeof value!=="boolean") return reply("Choose true or false.");
      if(value && !(await settings(env)).channel) return reply("Set a channel first with /deals channel.");
      await update(env,"UPDATE settings SET enabled=? WHERE id=1",value?1:0); break;
    case "limit":
      if(!Number.isInteger(value)||value<1||value>10) return reply("Enter a limit from 1 to 10.");
      await update(env,"UPDATE settings SET max_posts=? WHERE id=1",value); break;
    case "status": break;
    case "test": {
      const s=await settings(env);
      if(!s.channel) return reply("Set a channel first with /deals channel.");
      ctx.waitUntil(testMessage(env,i,s.channel).catch(()=>{}));
      return json({type:5,data:{flags:64}});
    }
    default: return reply("Unknown subcommand.");
  }
  return reply(status(await settings(env)));
}
export default {async fetch(request,env,ctx) {
  const path=new URL(request.url).pathname;
  if(path==="/interactions" && request.method==="POST") {
    const raw=await request.text();
    if(!await verified(request,raw,env.DISCORD_PUBLIC_KEY)) return new Response("Invalid signature",{status:401});
    let interaction;
    try {interaction=JSON.parse(raw);} catch{return json({error:"invalid JSON"},400);}
    if(interaction.type===1) return json({type:1});
    if(interaction.type!==2) return reply("Unsupported interaction.");
    try{return await handleCommand(interaction,env,ctx);} catch{return reply("Could not update settings. Check Worker/D1 configuration.");}
  }
  if(path.startsWith("/internal/")) {
    if(!env.SCAN_SECRET || request.headers.get("Authorization")!=="Bearer "+env.SCAN_SECRET) return json({error:"Forbidden"},403);
    if(path==="/internal/config"&&request.method==="GET") return json(await settings(env));
    if(path==="/internal/seen"&&request.method==="POST") {
      const {keys}=await request.json();
      if(!Array.isArray(keys)||keys.length>500||keys.some(k=>typeof k!=="string"||k.length>128)) return json({error:"Invalid keys"},400);
      const results=[];
      for(let n=0;n<keys.length;n+=50) {
        const group=keys.slice(n,n+50);
        const r=await env.DB.prepare("SELECT fingerprint FROM sent WHERE posted_at>=? AND fingerprint IN ("+group.map(()=>"?").join(",")+")").bind(cutoff(),...group).all();
        results.push(...r.results.map(x=>x.fingerprint));
      }
      return json({seen:results});
    }
    if(path==="/internal/sent"&&request.method==="POST") {
      const {key}=await request.json();
      if(typeof key!=="string"||!/^\d+:\d+:\d+$/.test(key)||key.length>128) return json({error:"Invalid key"},400);
      await env.DB.batch([
        env.DB.prepare("INSERT INTO sent(fingerprint,posted_at) VALUES (?,?) ON CONFLICT(fingerprint) DO UPDATE SET posted_at=excluded.posted_at").bind(key,unix()),
        env.DB.prepare("DELETE FROM sent WHERE posted_at<?").bind(cutoff())
      ]);
      return json({saved:true});
    }
  }
  return new Response("Not found",{status:404});
}};
