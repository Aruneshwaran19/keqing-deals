import {commands} from "../src/commands.mjs";
const {DISCORD_APP_ID,DISCORD_BOT_TOKEN,GUILD_ID}=process.env;
if(!DISCORD_APP_ID||!DISCORD_BOT_TOKEN||!GUILD_ID) throw new Error("Set DISCORD_APP_ID, DISCORD_BOT_TOKEN and GUILD_ID first.");
const res=await fetch(`https://discord.com/api/v10/applications/${DISCORD_APP_ID}/guilds/${GUILD_ID}/commands`,{
  method:"PUT",headers:{"Authorization":"Bot "+DISCORD_BOT_TOKEN,"Content-Type":"application/json"},body:JSON.stringify(commands)
});
if(!res.ok) throw new Error("Command registration failed: HTTP "+res.status+" "+await res.text());
console.log("Registered /deals commands in your test guild.");
