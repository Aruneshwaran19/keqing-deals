import { discord, discordError } from "./discord.mjs";
import { steamRatings } from "./commands.mjs";
import { epicSettings, json, readBytes, scanApi, steamSettings } from "./scan-api.mjs";

const encoder = new TextEncoder();
const reply = content => json({ type: 4, data: { content, flags: 64, allowed_mentions: { parse: [] } } });
const hex = value => Uint8Array.from(value.match(/../g), part => parseInt(part, 16));
const snowflake = /^\d{17,20}$/;
const manageGuild = 32n;
const administrator = 8n;
// Reserve time for the response to reach Discord within its three-second deadline.
const testResponseBudget = 2300;

export async function verified(request, body, publicKey, now = Date.now()) {
  const signature = request.headers.get("X-Signature-Ed25519") ?? "";
  const timestamp = request.headers.get("X-Signature-Timestamp") ?? "";
  if (!/^[a-f0-9]{128}$/i.test(signature) || !/^[a-f0-9]{64}$/i.test(publicKey ?? "")
      || !/^\d{1,12}$/.test(timestamp) || Math.abs(now / 1000 - Number(timestamp)) > 300) return false;
  try {
    const prefix = encoder.encode(timestamp);
    const raw = typeof body === "string" ? encoder.encode(body) : body;
    const signed = new Uint8Array(prefix.length + raw.length);
    signed.set(prefix);
    signed.set(raw, prefix.length);
    const key = await crypto.subtle.importKey("raw", hex(publicKey), { name: "Ed25519" }, false, ["verify"]);
    return await crypto.subtle.verify("Ed25519", key, hex(signature), signed);
  } catch {
    return false;
  }
}

const platforms = {
  deals: { name: "Steam", table: "settings", settings: steamSettings, color: 0x1b9bf0 },
  epic: { name: "Epic Games", table: "epic_settings", settings: epicSettings, color: 0x673ab7 },
};
function testEmbed(platform) {
  const steam = platform === platforms.deals;
  const url = steam
    ? "https://store.steampowered.com/app/1091500/"
    : "https://store.epicgames.com/en-US/p/sea-of-stars-sunset-edition-c9cf97";
  const fields = [
    { name: "India (INR)", value: steam ? "~~₹1,000~~ → **₹200** (80% off)" : "~~₹1,000~~ → **₹0**", inline: true },
    { name: "United States (USD)", value: steam ? "~~$49.99~~ → **$14.99** (70% off)" : "~~$34.99~~ → **$0**", inline: true },
  ];
  if (steam) fields.push({ name: "Steam reviews", value: "Very Positive · 89% positive · 12,345 reviews", inline: false });
  fields.push(
    { name: "Offer ends", value: "Sample only", inline: false },
    { name: "Official store", value: `[View on ${steam ? "Steam" : "Epic Games Store"}](${url})`, inline: false },
  );
  return {
    title: steam ? "[Test] Cyberpunk 2077" : "[Test] Sea of Stars: Sunset Edition",
    url,
    color: platform.color,
    description: steam ? "**-80%**" : "**FREE TO KEEP**",
    fields,
    image: { url: steam
      ? "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/1091500/a757b56d2078be8b09a04e2ad531f1fefafaa129/capsule_616x353.jpg"
      : "https://cdn1.epicgames.com/spt-assets/97b217e3fcfc497b8b465e415e100e91/sea-of-stars-sunset-edition-e1dt5.jpg" },
  };
}

function status(platform, settings) {
  const lines = [
    "**" + platform.name + " settings**",
    "Status: " + (settings.enabled ? "Enabled" : "Paused"),
    "Channel: " + (settings.channel ? "<#" + settings.channel + ">" : "Not selected"),
    "Region: India",
  ];
  if (platform === platforms.deals) {
    const rating = steamRatings.get(settings.min_rating);
    lines.push(
      "Minimum discount: " + settings.discount + "%",
      "Minimum review rating: " + rating + (settings.min_rating ? " and above" : ""),
      "Maximum posts: " + settings.max_posts + " per scan",
    );
  }
  return lines.join("\n");
}

async function sendTest(env, channel, platform, signal, deadline) {
  try {
    const response = await discord("POST", "/channels/" + channel + "/messages", {
      allowed_mentions: { parse: [] },
      embeds: [testEmbed(platform)],
    }, env.DISCORD_BOT_TOKEN, { signal, deadline });
    if (response.ok) return reply("Test announcement sent to <#" + channel + ">.");

    const details = await discordError(response);
    if (!signal.aborted) console.error("Discord test message rejected", { store: platform.name, ...details });
    if (details.status >= 300 && details.status < 400) {
      return reply("Discord returned an unexpected redirect. Check the Worker logs.");
    }
    if (details.status === 429) return reply("Discord rate limited the test. Try again later.");
    if (details.code === 50035 || details.status === 400) {
      return reply("Discord rejected the test announcement payload. Check the Worker logs for validation details.");
    }
    if (details.status === 403 || details.status === 404) {
      return reply("Discord could not send to the configured channel. Check the channel and the bot's View Channel, Send Messages, and Embed Links permissions.");
    }
    return reply("Discord rejected the test announcement (HTTP " + details.status + "). Check the Worker logs.");
  } catch {
    if (!signal.aborted) console.error("Discord test message transport failed", { store: platform.name });
    return reply("The Discord request could not be confirmed. Check the configured channel before retrying.");
  }
}

async function testCommand(env, platform, command, deadline) {
  const controller = new AbortController();
  const { signal } = controller;
  let timer;
  const expired = new Promise(resolve => {
    timer = setTimeout(() => {
      console.error("Discord test response deadline exceeded", { store: platform.name });
      resolve(reply("The test did not finish in time. Check the configured channel before retrying."));
      controller.abort();
    }, Math.max(0, deadline - Date.now()));
  });
  try {
    const send = async () => {
      const settings = await platform.settings(env);
      if (!snowflake.test(settings?.channel ?? "")) {
        return reply("Set a channel first with /" + command + " channel.");
      }
      if (!env.DISCORD_BOT_TOKEN) return reply("The Discord bot token is missing from the Worker configuration.");
      if (signal.aborted || Date.now() >= deadline) return expired;
      return sendTest(env, settings.channel, platform, signal, deadline);
    };
    return await Promise.race([expired, send()]);
  } finally {
    clearTimeout(timer);
  }
}

async function handleCommand(interaction, env, deadline) {
  if (!env.GUILD_ID || interaction.guild_id !== env.GUILD_ID) {
    return reply("This bot is configured for a different test server.");
  }
  const permissions = interaction.member?.permissions;
  if (typeof permissions !== "string" || !/^\d{1,30}$/.test(permissions)
      || (BigInt(permissions) & (manageGuild | administrator)) === 0n) {
    return reply("Manage Server permission is required.");
  }
  const command = interaction.data?.name;
  if (!Object.hasOwn(platforms, command)) return reply("Unknown command.");
  const platform = platforms[command];
  const sub = interaction.data.options?.[0];
  const value = sub?.options?.[0]?.value;
  const set = (column, value) => env.DB.prepare("UPDATE " + platform.table + " SET " + column + "=? WHERE id=1")
    .bind(value).run();
  switch (sub?.name) {
    case "discount":
      if (command !== "deals") return reply("Unknown subcommand.");
      if (!Number.isInteger(value) || value < 1 || value > 100) return reply("Enter a discount from 1 to 100.");
      await set("discount", value);
      break;
    case "rating":
      if (command !== "deals") return reply("Unknown subcommand.");
      if (!steamRatings.has(value)) return reply("Choose a minimum rating from the list.");
      await set("min_rating", value);
      break;
    case "limit":
      if (command !== "deals") return reply("Unknown subcommand.");
      if (!Number.isInteger(value) || value < 1 || value > 10) return reply("Enter a limit from 1 to 10.");
      await set("max_posts", value);
      break;
    case "channel": {
      const channel = interaction.data.resolved?.channels?.[value];
      if (typeof value !== "string" || !snowflake.test(value) || ![0, 5].includes(channel?.type)
          || (channel.guild_id && channel.guild_id !== env.GUILD_ID)) {
        return reply("Choose a server text or announcement channel.");
      }
      await set("channel", value);
      break;
    }
    case "toggle":
      if (typeof value !== "boolean") return reply("Choose true or false.");
      if (value && !(await platform.settings(env))?.channel) {
        return reply("Set a channel first with /" + command + " channel.");
      }
      await set("enabled", value ? 1 : 0);
      break;
    case "status":
      break;
    case "test":
      return testCommand(env, platform, command, deadline);
    default:
      return reply("Unknown subcommand.");
  }
  const settings = await platform.settings(env);
  return settings ? reply(status(platform, settings)) : reply("Settings are unavailable. Apply the D1 migrations.");
}

export default {
  async fetch(request, env) {
    const deadline = Date.now() + testResponseBudget;
    const path = new URL(request.url).pathname;
    if (path.startsWith("/internal/") || path === "/internal") return scanApi(request, path, env);
    if (path !== "/interactions") return json({ error: "not_found" }, 404);
    if (request.method !== "POST") return json({ error: "method_not_allowed" }, 405, { Allow: "POST" });
    if (!request.headers.has("X-Signature-Ed25519") || !request.headers.has("X-Signature-Timestamp")) {
      return json({ error: "invalid_signature" }, 401);
    }
    const bytes = await readBytes(request);
    if (!bytes) return json({ error: "body_too_large" }, 413);
    if (!await verified(request, bytes, env.DISCORD_PUBLIC_KEY)) return json({ error: "invalid_signature" }, 401);
    let interaction;
    try {
      interaction = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    } catch {
      return json({ error: "invalid_json" }, 400);
    }
    if (interaction?.type === 1) return json({ type: 1 });
    if (interaction?.type !== 2) return reply("Unsupported interaction.");
    try {
      return await handleCommand(interaction, env, deadline);
    } catch {
      return reply("Could not read or update settings. Check the Worker D1 binding and migrations.");
    }
  },
};
