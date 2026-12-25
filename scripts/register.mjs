import { commands } from "../src/commands.mjs";
import { discord } from "../src/discord.mjs";

const { DISCORD_APP_ID, DISCORD_BOT_TOKEN, GUILD_ID } = process.env;
const snowflake = /^\d{17,20}$/;
if (!snowflake.test(DISCORD_APP_ID ?? "") || !snowflake.test(GUILD_ID ?? "") || !DISCORD_BOT_TOKEN) {
  console.error("Set DISCORD_APP_ID, DISCORD_BOT_TOKEN and GUILD_ID first.");
  process.exit(1);
}

try {
  const response = await discord("PUT", `/applications/${DISCORD_APP_ID}/guilds/${GUILD_ID}/commands`, commands, DISCORD_BOT_TOKEN);
  if (!response.ok) {
    console.error(`Command registration failed (Discord HTTP ${response.status}).`);
    process.exitCode = 1;
  } else {
    console.log("Registered /deals and /epic in your test guild.");
  }
} catch {
  console.error("Command registration could not reach Discord.");
  process.exitCode = 1;
}
