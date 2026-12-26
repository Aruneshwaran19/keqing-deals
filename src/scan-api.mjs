export function json(value, status = 200, headers = {}) {
  return Response.json(value, { status, headers: { "Cache-Control": "no-store", ...headers } });
}

export async function readBytes(request, limit = 131072) {
  if (Number(request.headers.get("Content-Length")) > limit) return null;
  if (!request.body) return new Uint8Array();
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > limit) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

export const steamSettings = env =>
  env.DB.prepare("SELECT channel, discount, enabled, max_posts, min_rating FROM settings WHERE id=1").first();
export const epicSettings = env =>
  env.DB.prepare("SELECT channel, enabled FROM epic_settings WHERE id=1").first();

const legacyKey = /^\d{1,10}:\d{1,3}:\d{1,14}$/;
const appId = /^[1-9]\d{0,9}$/;
const hexId = /^[a-f0-9]{32}$/;
const unix = () => Math.floor(Date.now() / 1000);
const legacyCutoff = now => now - 30 * 86400;
const encoder = new TextEncoder();

async function authorized(request, secret) {
  const header = request.headers.get("Authorization");
  if (!secret || !header?.startsWith("Bearer ") || header.length > 4096) return false;
  const [actual, expected] = await Promise.all([header.slice(7), secret].map(
    async value => new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(value))),
  ));
  let difference = 0;
  for (let index = 0; index < expected.length; index++) difference |= actual[index] ^ expected[index];
  return difference === 0;
}

function parseOffer(platform, offer) {
  if (!offer || typeof offer.id !== "string" || !Number.isSafeInteger(offer.end) || offer.end <= 0) return null;
  if (platform === "steam" && appId.test(offer.id) && typeof offer.legacy === "string"
      && legacyKey.test(offer.legacy) && offer.legacy.startsWith(offer.id + ":")) {
    return { id: offer.id, key: offer.id + ":" + offer.end, end: offer.end, legacy: offer.legacy };
  }
  if (platform === "epic" && hexId.test(offer.id) && Number.isSafeInteger(offer.start)
      && offer.start > 0 && offer.start < offer.end && offer.start <= unix()) {
    return { id: offer.id, key: offer.id + ":" + offer.start, start: offer.start, end: offer.end };
  }
  return null;
}

const incoming = `WITH incoming AS (
  SELECT value ->> '$.id' AS id, value ->> '$.key' AS key,
         value ->> '$.start' AS start, value ->> '$.end' AS end, value ->> '$.legacy' AS legacy
  FROM json_each(?)
)`;
const matchesLegacy = `
  EXISTS (SELECT 1 FROM sent WHERE fingerprint=i.legacy AND posted_at>=?)
  AND NOT EXISTS (SELECT 1 FROM offer_announcements
                  WHERE platform='steam' AND offer_id=i.id)
`;
// Featured and catalog metadata can give the same promotion different start times.
// Read the previously stored start out of its existing offer key.
const overlapsEpic = `EXISTS (
  SELECT 1 FROM offer_announcements
  WHERE platform='epic' AND offer_id=i.id AND expires_at>i.start
    AND CAST(substr(offer_key, instr(offer_key, ':') + 1) AS INTEGER)<i.end
)`;

async function seen(db, { platform, offers, observe }) {
  if (!["steam", "epic"].includes(platform) || typeof observe !== "boolean"
      || !Array.isArray(offers) || offers.length > 500) return json({ error: "invalid_offers" }, 400);
  const parsed = offers.map(offer => parseOffer(platform, offer));
  if (parsed.includes(null) || new Set(parsed.map(offer => offer.id)).size !== parsed.length) {
    return json({ error: "invalid_offers" }, 400);
  }
  if (!parsed.length) return json({ seen: [] });

  const now = unix();
  const encoded = JSON.stringify(parsed);
  const statements = [];
  let query = incoming + ` SELECT i.key FROM incoming i WHERE EXISTS (
    SELECT 1 FROM offer_announcements WHERE platform=? AND offer_key=i.key
  )`;
  const bindings = [encoded, platform];

  if (platform === "steam") {
    query += ` OR EXISTS (
      SELECT 1 FROM offer_announcements
      WHERE platform='steam' AND offer_id=i.id AND expires_at>?
    )`;
    bindings.push(now);
    if (observe) {
      // Track changes to the announced sale's expiry while it is still active.
      statements.push(db.prepare(incoming + `
        UPDATE offer_announcements SET expires_at=(
          SELECT end FROM incoming WHERE id=offer_id
        )
        WHERE platform='steam' AND offer_id IN (SELECT id FROM incoming WHERE end>?)
          AND expires_at>? AND expires_at<>(SELECT end FROM incoming WHERE id=offer_id)
      `).bind(encoded, now, now));
      // Attach a recently announced legacy fingerprint to the first dated sale we observe.
      statements.push(db.prepare(incoming + `
        INSERT OR IGNORE INTO offer_announcements
          (platform, offer_key, offer_id, expires_at, recorded_at)
        SELECT 'steam', i.key, i.id, i.end, sent.posted_at
        FROM incoming i JOIN sent ON sent.fingerprint=i.legacy
        WHERE i.end>? AND sent.posted_at>=? AND NOT EXISTS (
          SELECT 1 FROM offer_announcements WHERE platform='steam' AND offer_id=i.id
        )
      `).bind(encoded, now, legacyCutoff(now)));
    } else {
      query += " OR (" + matchesLegacy + ")";
      bindings.push(legacyCutoff(now));
    }
  } else {
    query += " OR " + overlapsEpic;
  }
  const select = db.prepare(query).bind(...bindings);
  const result = statements.length ? (await db.batch([...statements, select])).at(-1) : await select.all();
  return json({ seen: result.results.map(row => row.key) });
}

async function claim(db, { platform, offer, reservation }) {
  const parsed = parseOffer(platform, offer);
  if (!parsed || typeof reservation !== "string" || !hexId.test(reservation)) {
    return json({ error: "invalid_offer" }, 400);
  }
  const now = unix();
  if (parsed.end <= now) return json({ claimed: false });
  const epicGuard = platform === "epic" ? " AND NOT " + overlapsEpic : "";
  // Insert the reservation before posting. A retry with the same token can recover
  // a successful insert even if the scanner did not see the original response.
  const row = await db.prepare(incoming + `
    INSERT INTO offer_announcements
      (platform, offer_key, offer_id, expires_at, recorded_at, reservation)
    SELECT ?, i.key, i.id, i.end, ?, ? FROM incoming i
    WHERE NOT EXISTS (
      SELECT 1 FROM offer_announcements WHERE platform='steam' AND offer_id=i.id AND expires_at>?
    ) AND NOT (` + matchesLegacy + ")" + epicGuard + `
    ON CONFLICT(platform, offer_key) DO NOTHING
    RETURNING reservation
  `).bind(JSON.stringify([parsed]), platform, now, reservation, now, legacyCutoff(now)).first();
  const existing = row ?? await db.prepare(
    "SELECT reservation FROM offer_announcements WHERE platform=? AND offer_key=?",
  ).bind(platform, parsed.key).first();
  return json({ claimed: existing?.reservation === reservation });
}

async function release(db, { platform, offer, reservation }) {
  const parsed = parseOffer(platform, offer);
  if (!parsed || typeof reservation !== "string" || !hexId.test(reservation)) {
    return json({ error: "invalid_offer" }, 400);
  }
  await db.prepare("DELETE FROM offer_announcements WHERE platform=? AND offer_key=? AND reservation=?")
    .bind(platform, parsed.key, reservation).run();
  return json({ released: true });
}

const routes = new Map([
  ["/internal/config", "GET"],
  ["/internal/seen", "POST"],
  ["/internal/sent", "POST"],
  ["/internal/offers/seen", "POST"],
  ["/internal/offers/claim", "POST"],
  ["/internal/offers/release", "POST"],
]);

export async function scanApi(request, path, env) {
  if (!await authorized(request, env.SCAN_SECRET)) return json({ error: "forbidden" }, 403);
  const method = routes.get(path);
  if (!method) return json({ error: "not_found" }, 404);
  if (request.method !== method) return json({ error: "method_not_allowed" }, 405, { Allow: method });
  try {
    if (path === "/internal/config") {
      const steam = await steamSettings(env);
      const epic = await epicSettings(env);
      if (!steam || !epic) return json({ error: "settings_not_initialized" }, 503);
      // Keep Steam fields at the top level for scanners deployed before Epic support.
      return json({ ...steam, epic });
    }

    if (request.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() !== "application/json") {
      return json({ error: "expected_json" }, 415);
    }
    const bytes = await readBytes(request);
    if (!bytes) return json({ error: "body_too_large" }, 413);
    let data;
    try {
      data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    } catch {
      return json({ error: "invalid_json" }, 400);
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) return json({ error: "expected_object" }, 400);
    switch (path) {
      case "/internal/offers/seen": return await seen(env.DB, data);
      case "/internal/offers/claim": return await claim(env.DB, data);
      case "/internal/offers/release": return await release(env.DB, data);
      // Keep these routes available while the old scheduled scanner is still running.
      case "/internal/seen": {
        if (!Array.isArray(data.keys) || data.keys.length > 500
            || data.keys.some(key => typeof key !== "string" || !legacyKey.test(key))) {
          return json({ error: "invalid_keys" }, 400);
        }
        const result = await env.DB.prepare(
          "SELECT fingerprint FROM sent WHERE posted_at>=? AND fingerprint IN (SELECT value FROM json_each(?))",
        ).bind(legacyCutoff(unix()), JSON.stringify(data.keys)).all();
        return json({ seen: result.results.map(row => row.fingerprint) });
      }
      case "/internal/sent": {
        if (typeof data.key !== "string" || !legacyKey.test(data.key)) return json({ error: "invalid_key" }, 400);
        await env.DB.prepare(
          "INSERT INTO sent(fingerprint,posted_at) VALUES (?,?) ON CONFLICT(fingerprint) DO UPDATE SET posted_at=excluded.posted_at",
        ).bind(data.key, unix()).run();
        return json({ saved: true });
      }
    }
  } catch {
    console.error("D1 or request processing failed", path);
    return json({ error: "internal_error" }, 500);
  }
}
