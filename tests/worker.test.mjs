import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { test } from "node:test";
import { commands } from "../src/commands.mjs";
import worker, { verified } from "../src/worker.mjs";

const encoder = new TextEncoder();
const hex = array => Buffer.from(array).toString("hex");
const pair = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
const publicKey = hex(await crypto.subtle.exportKey("raw", pair.publicKey));
const origin = "https://keqing.example";
const guild = "140100000000000001";
const steamChannel = "140100000000000002";
const epicChannel = "140100000000000003";
const now = () => Math.floor(Date.now() / 1000);

function readSql(name) {
  return readFileSync(new URL("../" + name, import.meta.url), "utf8");
}

function setup(t, { legacy = false } = {}) {
  const sql = new DatabaseSync(":memory:");
  t.after(() => sql.close());
  if (legacy) {
    sql.exec(readSql("schema.sql"));
    sql.prepare("UPDATE settings SET channel=?, discount=63, enabled=1, max_posts=7").run(steamChannel);
    sql.prepare("INSERT INTO sent VALUES (?, ?)").run("456:60:5000", now() - 20);
  }
  const migrate = () => {
    sql.exec(readSql("migrations/0001_base.sql"));
    sql.exec(readSql("migrations/0002_store_announcements.sql"));
  };
  migrate();
  sql.exec(readSql("migrations/0003_steam_review_rating.sql"));
  const db = {
    prepare(query) {
      const statement = sql.prepare(query);
      let bindings = [];
      return {
        bind(...values) { bindings = values; return this; },
        first() { return statement.get(...bindings) ?? null; },
        all() { return { results: statement.all(...bindings) }; },
        run() { return statement.run(...bindings); },
      };
    },
    async batch(statements) {
      sql.exec("BEGIN");
      try {
        const results = statements.map(statement => statement.all());
        sql.exec("COMMIT");
        return results;
      } catch (error) {
        sql.exec("ROLLBACK");
        throw error;
      }
    },
  };
  const env = { GUILD_ID: guild, DISCORD_PUBLIC_KEY: publicKey, SCAN_SECRET: "scan-secret", DISCORD_BOT_TOKEN: "test-token", DB: db };
  const pending = [];
  const ctx = { waitUntil(promise) { pending.push(promise); } };
  return { sql, env, ctx, pending, migrate };
}

async function signed(body, { timestamp = String(now()), transmitted = body } = {}) {
  const raw = typeof body === "string" ? body : JSON.stringify(body);
  const signature = hex(await crypto.subtle.sign("Ed25519", pair.privateKey, encoder.encode(timestamp + raw)));
  return new Request(origin + "/interactions", {
    method: "POST",
    body: typeof transmitted === "string" ? transmitted : JSON.stringify(transmitted),
    headers: { "X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp },
  });
}

function command(platform, name, value, extra = {}) {
  const data = { name: platform, options: [{ name, options: [{ value }] }] };
  if (name === "channel") data.resolved = { channels: { [value]: { type: 0, guild_id: guild } } };
  return { type: 2, guild_id: guild, member: { permissions: "32" }, data, ...extra };
}

async function dispatch(fixture, body) {
  return (await worker.fetch(await signed(body), fixture.env, fixture.ctx)).json();
}

async function internal(fixture, route, data, options = {}) {
  const request = new Request(origin + "/internal/" + route, {
    method: options.method ?? (data === undefined ? "GET" : "POST"),
    headers: {
      Authorization: options.authorization ?? "Bearer scan-secret",
      "Content-Type": options.contentType ?? "application/json",
    },
    body: options.raw ?? (data === undefined ? undefined : JSON.stringify(data)),
  });
  return worker.fetch(request, fixture.env, fixture.ctx);
}

test("signature verification uses the raw bytes and rejects unsigned, stale, and altered requests", async t => {
  const fixture = setup(t);
  const req = await signed('{"type":1,"name":"₹"}');
  assert.ok(await verified(req, await req.clone().text(), publicKey));
  assert.deepEqual(await (await worker.fetch(req, fixture.env, fixture.ctx)).json(), { type: 1 });
  for (const invalid of [
    await signed({ type: 1 }, { timestamp: "1" }),
    await signed({ type: 1 }, { transmitted: { type: 2 } }),
    new Request(origin + "/interactions", { method: "POST", body: '{"type":1}' }),
  ]) {
    assert.equal((await worker.fetch(invalid, fixture.env, fixture.ctx)).status, 401);
  }
  assert.equal((await worker.fetch(await signed("{"), fixture.env, fixture.ctx)).status, 400);
  assert.equal((await worker.fetch(new Request(origin + "/interactions"), fixture.env, fixture.ctx)).status, 405);
});

test("internal routes authenticate, validate methods, media type and JSON, and return JSON errors", async t => {
  const fixture = setup(t);
  const { env } = fixture;
  assert.equal((await internal(fixture, "config", undefined, { authorization: "" })).status, 403);
  assert.equal((await internal(fixture, "config", undefined, { authorization: "Bearer wrong" })).status, 403);
  env.SCAN_SECRET = "";
  assert.equal((await internal(fixture, "config")).status, 403);
  env.SCAN_SECRET = "scan-secret";
  assert.equal((await internal(fixture, "missing")).status, 404);
  const wrong = await internal(fixture, "config", {});
  assert.equal(wrong.status, 405);
  assert.equal(wrong.headers.get("Allow"), "GET");
  for (const raw of ["", "{", "null", "[]"]) {
    const response = await internal(fixture, "offers/seen", {}, { raw });
    assert.equal(response.status, 400);
    assert.match(response.headers.get("Content-Type"), /application\/json/);
  }
  assert.equal((await internal(fixture, "offers/seen", {}, { contentType: "text/html" })).status, 415);
  assert.equal((await internal(fixture, "offers/seen", {}, { raw: " ".repeat(132000) })).status, 413);
  assert.equal((await internal(fixture, "offers/claim", { platform: "steam", offer: { id: "bad" } })).status, 400);
  const config = await internal(fixture, "config");
  assert.equal(config.headers.get("Cache-Control"), "no-store");
  assert.deepEqual(await config.json(), {
    channel: null, discount: 80, enabled: 0, max_posts: 5, min_rating: 7, epic: { channel: null, enabled: 0 },
  });
});

test("missing settings and D1 errors are distinguishable without database details", async t => {
  const fixture = setup(t);
  t.mock.method(console, "error", () => {});
  fixture.sql.exec("DELETE FROM epic_settings");
  const noRow = await internal(fixture, "config");
  assert.equal(noRow.status, 503);
  assert.deepEqual(await noRow.json(), { error: "settings_not_initialized" });
  fixture.sql.exec("DROP TABLE epic_settings");
  const d1Error = await internal(fixture, "config");
  assert.equal(d1Error.status, 500);
  assert.deepEqual(await d1Error.json(), { error: "internal_error" });
});

test("command permissions, checks for channels and Steam limits, and independent store settings", async t => {
  const fixture = setup(t);
  let reply = await dispatch(fixture, command("deals", "discount", 65));
  assert.match(reply.data.content, /65%/);
  reply = await dispatch(fixture, command("deals", "discount", 101));
  assert.match(reply.data.content, /1 to 100/);
  for (const permissions of ["0", "invalid"]) {
    reply = await dispatch(fixture, command("deals", "discount", 10, { member: { permissions } }));
    assert.match(reply.data.content, /permission/);
  }
  reply = await dispatch(fixture, command("deals", "discount", 10, { guild_id: "999" }));
  assert.match(reply.data.content, /different test server/);
  reply = await dispatch(fixture, command("epic", "toggle", true));
  assert.match(reply.data.content, /Set a channel first with \/epic channel/);
  reply = await dispatch(fixture, command("epic", "channel", "100"));
  assert.match(reply.data.content, /Choose a server text/);

  await dispatch(fixture, command("deals", "channel", steamChannel, { member: { permissions: "8" } }));
  await dispatch(fixture, command("epic", "channel", epicChannel));
  await dispatch(fixture, command("epic", "toggle", true));
  await dispatch(fixture, command("deals", "toggle", true));
  await dispatch(fixture, command("deals", "toggle", false));
  await dispatch(fixture, command("deals", "limit", 7));
  assert.match((await dispatch(fixture, command("epic", "limit", 1))).data.content, /Unknown/);
  assert.deepEqual(await (await internal(fixture, "config")).json(), {
    channel: steamChannel, discount: 65, enabled: 0, max_posts: 7, min_rating: 7,
    epic: { channel: epicChannel, enabled: 1 },
  });
  assert.match((await dispatch(fixture, command("epic", "status"))).data.content, /Epic Games settings/);
  assert.deepEqual(commands.map(({ name, options }) => [name, options.map(option => option.name)]), [
    ["deals", ["channel", "discount", "rating", "limit", "toggle", "status", "test"]],
    ["epic", ["channel", "toggle", "status", "test"]],
  ]);
});

test("rating choices, permissions, persistence, and Steam status", async t => {
  const fixture = setup(t);
  const rating = commands[0].options.find(option => option.name === "rating");
  assert.deepEqual(rating.options[0].choices.map(choice => choice.name), [
    "Any", "Mostly Positive", "Positive", "Very Positive", "Overwhelmingly Positive",
  ]);
  assert.match((await dispatch(fixture, command("deals", "status"))).data.content, /Positive and above/);
  assert.match((await dispatch(fixture, command("deals", "rating", 9, { member: { permissions: "0" } }))).data.content, /permission/);
  assert.match((await dispatch(fixture, command("deals", "rating", 5))).data.content, /Choose a minimum rating/);
  assert.match((await dispatch(fixture, command("epic", "rating", 9))).data.content, /Unknown/);
  assert.match((await dispatch(fixture, command("deals", "rating", 9))).data.content, /Overwhelmingly Positive and above/);
  assert.equal((await (await internal(fixture, "config")).json()).min_rating, 9);
  assert.match((await dispatch(fixture, command("deals", "rating", 0))).data.content, /Minimum review rating: Any\n/);
  assert.doesNotMatch((await dispatch(fixture, command("epic", "status"))).data.content, /rating/);
});

test("both test commands send their embed and return a final ephemeral confirmation", async t => {
  const fixture = setup(t);
  await dispatch(fixture, command("deals", "channel", steamChannel));
  await dispatch(fixture, command("epic", "channel", epicChannel));
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options.method === "PATCH") throw new TypeError("simulated deferred webhook transport failure");
    calls.push({ url, ...options, body: JSON.parse(options.body) });
    if (calls.length === 1) return Response.json({ retry_after: 0 }, { status: 429 });
    return Response.json({});
  });
  for (const [name, channel] of [["deals", steamChannel], ["epic", epicChannel]]) {
    const response = await dispatch(fixture, command(name, "test", undefined, {
      application_id: "140100000000000004", token: "test-interaction",
    }));
    assert.deepEqual(response, {
      type: 4, data: { content: "Test announcement sent to <#" + channel + ">.", flags: 64, allowed_mentions: { parse: [] } },
    });
  }
  assert.equal(fixture.pending.length, 0);
  assert.equal(calls.length, 3);
  assert.equal(calls[0].url, calls[1].url);
  assert.equal(calls[1].url, "https://discord.com/api/v10/channels/" + steamChannel + "/messages");
  assert.equal(calls[2].url, "https://discord.com/api/v10/channels/" + epicChannel + "/messages");
  assert.ok(calls.every(call => call.method === "POST" && call.headers.Authorization === "Bot test-token"));
  assert.ok(calls.every(call => call.redirect === "manual"));
  const steam = calls[1].body.embeds[0];
  const epic = calls[2].body.embeds[0];
  assert.notEqual(steam.color, epic.color);
  assert.equal(epic.description, "**FREE TO KEEP**");
  assert.deepEqual(steam.fields.map(field => field.name),
    ["India (INR)", "United States (USD)", "Steam reviews", "Offer ends", "Official store"]);
  assert.deepEqual(epic.fields.map(field => field.name), ["Price", "Offer ends", "Official store"]);
  assert.equal(epic.fields[0].value, "**FREE**");
  for (const embed of [steam, epic]) {
    assert.match(embed.title, /^\[Test\]/);
    assert.match(embed.image.url, /^https:\/\//);
    assert.equal(embed.fields.at(-2).value, "Sample only");
    assert.equal(embed.thumbnail, undefined);
    for (const field of embed.fields) {
      assert.ok(typeof field.name === "string" && field.name.length > 0);
      assert.ok(typeof field.value === "string" && field.value.length > 0);
    }
  }
});

test("both test commands surface Discord rejections with sanitized validation logs", async t => {
  const fixture = setup(t);
  await dispatch(fixture, command("deals", "channel", steamChannel));
  await dispatch(fixture, command("epic", "channel", epicChannel));
  const logs = t.mock.method(console, "error", () => {});
  const fetch = t.mock.method(globalThis, "fetch", async url => {
    if (url.includes(steamChannel)) {
      return Response.json({
        code: 50035, message: "could contain test-token",
        errors: {
          embeds: { 0: { image: { url: { _errors: [
            { code: "URL_TYPE_INVALID_URL", message: "could contain synthetic-interaction-token" },
          ] } } } },
          "synthetic-interaction-token": { _errors: [{ code: "test-token" }] },
        },
      }, { status: 400 });
    }
    return Response.json({ code: 50013, message: "Missing Permissions" }, { status: 403 });
  });
  for (const [name, text] of [["deals", /rejected the test announcement payload/], ["epic", /Send Messages/]]) {
    const response = await dispatch(fixture, command(name, "test", undefined, { token: "synthetic-interaction-token" }));
    assert.equal(response.type, 4);
    assert.equal(response.data.flags, 64);
    assert.match(response.data.content, text);
  }
  assert.deepEqual(logs.mock.calls.map(call => call.arguments[1]), [
    { store: "Steam", status: 400, code: 50035, validation: [{ field: "embeds[0].image.url", code: "URL_TYPE_INVALID_URL" }] },
    { store: "Epic Games", status: 403, code: 50013, validation: [] },
  ]);
  assert.doesNotMatch(JSON.stringify(logs.mock.calls.map(call => call.arguments)), /test-token|synthetic-interaction-token/);
  assert.equal(fetch.mock.callCount(), 2);
  assert.equal(fixture.pending.length, 0);
});

test("test commands return a final result for network errors and rate limits beyond the deadline", async t => {
  const fixture = setup(t);
  await dispatch(fixture, command("deals", "channel", steamChannel));
  await dispatch(fixture, command("epic", "channel", epicChannel));
  const logs = t.mock.method(console, "error", () => {});
  const fetch = t.mock.method(globalThis, "fetch", async url => {
    if (url.includes(steamChannel)) throw new TypeError("transport included test-token");
    return Response.json({ code: 20028, retry_after: 3 }, { status: 429 });
  });
  const steam = await dispatch(fixture, command("deals", "test"));
  const epic = await dispatch(fixture, command("epic", "test"));
  assert.equal(steam.type, 4);
  assert.match(steam.data.content, /could not be confirmed/);
  assert.equal(epic.type, 4);
  assert.match(epic.data.content, /rate limited/);
  assert.equal(fetch.mock.callCount(), 2);
  assert.doesNotMatch(JSON.stringify(logs.mock.calls.map(call => call.arguments)), /test-token/);
});

test("a slow send is aborted at the test deadline and receives a final timeout message", async t => {
  const fixture = setup(t);
  await dispatch(fixture, command("epic", "channel", epicChannel));
  t.mock.method(console, "error", () => {});
  let signal;
  t.mock.method(globalThis, "fetch", (_url, options) => {
    signal = options.signal;
    return new Promise((_resolve, reject) => signal.addEventListener("abort", () => reject(signal.reason), { once: true }));
  });
  const response = await dispatch(fixture, command("epic", "test"));
  assert.equal(response.type, 4);
  assert.equal(response.data.flags, 64);
  assert.match(response.data.content, /did not finish in time/);
  assert.equal(signal.aborted, true);
  assert.equal(fixture.pending.length, 0);
});

test("a Discord redirect is returned as a final error and its destination stays out of logs", async t => {
  const fixture = setup(t);
  await dispatch(fixture, command("deals", "channel", steamChannel));
  const logs = t.mock.method(console, "error", () => {});
  const fetch = t.mock.method(globalThis, "fetch", (_url, options) => {
    assert.equal(options.redirect, "manual");
    return new Response(null, { status: 302, headers: { Location: "https://example.test/sensitive" } });
  });
  const response = await dispatch(fixture, command("deals", "test"));
  assert.equal(response.type, 4);
  assert.match(response.data.content, /unexpected redirect/);
  assert.equal(fetch.mock.callCount(), 1);
  assert.deepEqual(logs.mock.calls[0].arguments[1], { store: "Steam", status: 302, code: null, validation: [] });
});

test("migrations preserve legacy settings and history and can run twice", async t => {
  const fixture = setup(t, { legacy: true });
  fixture.sql.exec("UPDATE epic_settings SET enabled=1");
  fixture.migrate();
  assert.deepEqual(await (await internal(fixture, "config")).json(), {
    channel: steamChannel, discount: 63, enabled: 1, max_posts: 7, min_rating: 7, epic: { channel: null, enabled: 1 },
  });
  assert.deepEqual(await (await internal(fixture, "seen", { keys: ["456:60:5000"] })).json(), {
    seen: ["456:60:5000"],
  });
  await internal(fixture, "sent", { key: "789:10:9000" });
  assert.equal(fixture.sql.prepare("SELECT count(*) AS n FROM sent").get().n, 2);
});

const steamOffer = (end = now() + 600) => ({ id: "456", end, legacy: "456:60:5000" });
const epicOffer = (start = now() - 1) => ({ id: "b".repeat(32), start, end: now() + 600 });

async function offerCall(fixture, route, platform, offer, reservation = "a".repeat(32)) {
  const response = await internal(fixture, route, { platform, offer, reservation });
  assert.equal(response.status, 200);
  return response.json();
}

test("Steam preview reads legacy history and live scans track sale extensions and later sales", async t => {
  const fixture = setup(t, { legacy: true });
  const first = steamOffer();
  async function seen(offer, observe) {
    const result = await internal(fixture, "offers/seen", { platform: "steam", offers: [offer], observe });
    assert.equal(result.status, 200);
    return (await result.json()).seen;
  }
  assert.deepEqual(await seen(first, false), ["456:" + first.end]);
  assert.equal(fixture.sql.prepare("SELECT count(*) AS n FROM offer_announcements").get().n, 0);
  assert.deepEqual(await seen(first, true), ["456:" + first.end]);
  const extended = steamOffer(first.end + 600);
  assert.deepEqual(await seen(extended, true), ["456:" + extended.end]);
  assert.equal(fixture.sql.prepare("SELECT expires_at FROM offer_announcements").get().expires_at, extended.end);
  assert.deepEqual(await offerCall(fixture, "offers/claim", "steam", extended), { claimed: false });

  fixture.sql.exec("UPDATE offer_announcements SET expires_at=1");
  const later = steamOffer(extended.end + 86400);
  assert.deepEqual(await seen(later, false), []);
  assert.deepEqual(await offerCall(fixture, "offers/claim", "steam", later), { claimed: true });
  assert.deepEqual(await seen(later, false), ["456:" + later.end]);
  const expired = steamOffer(now() - 10);
  assert.deepEqual(await offerCall(fixture, "offers/claim", "steam", expired), { claimed: false });
});

test("Epic reservations deduplicate overlapping sources and allow the next giveaway after expiry", async t => {
  const fixture = setup(t);
  const first = epicOffer();
  const older = { ...first, start: first.start - 86400, end: first.start };
  const priorKey = older.id + ":" + older.start;
  fixture.sql.prepare(
    "INSERT INTO offer_announcements(platform, offer_key, offer_id, expires_at, recorded_at) VALUES ('epic', ?, ?, ?, ?)",
  ).run(priorKey, older.id, older.end, older.start);
  const seen = async offer =>
    (await internal(fixture, "offers/seen", { platform: "epic", offers: [offer], observe: false })).json();
  assert.deepEqual(await seen(first), { seen: [] });
  const claims = await Promise.all(["a", "c"].map(c => offerCall(fixture, "offers/claim", "epic", first, c.repeat(32))));
  assert.equal(claims.filter(result => result.claimed).length, 1);
  const winner = claims[0].claimed ? "a".repeat(32) : "c".repeat(32);
  const loser = claims[1].claimed ? "a".repeat(32) : "c".repeat(32);
  assert.deepEqual(await offerCall(fixture, "offers/claim", "epic", first, winner), { claimed: true });
  await offerCall(fixture, "offers/release", "epic", first, loser);
  assert.deepEqual(await offerCall(fixture, "offers/claim", "epic", first, loser), { claimed: false });
  await offerCall(fixture, "offers/release", "epic", first, winner);
  assert.deepEqual(await offerCall(fixture, "offers/claim", "epic", first, loser), { claimed: true });
  const alternate = epicOffer(first.start - 300);
  assert.deepEqual(await seen(alternate), { seen: [alternate.id + ":" + alternate.start] });
  assert.deepEqual(await offerCall(fixture, "offers/claim", "epic", alternate), { claimed: false });
  assert.deepEqual(await offerCall(fixture, "offers/claim", "steam", steamOffer()), { claimed: true });
  assert.deepEqual(await seen(first), { seen: [first.id + ":" + first.start] });
  assert.equal(fixture.sql.prepare("SELECT expires_at FROM offer_announcements WHERE offer_key=?").get(priorKey).expires_at,
    older.end);
  assert.equal(fixture.sql.prepare("SELECT count(*) AS n FROM offer_announcements").get().n, 3);
});
