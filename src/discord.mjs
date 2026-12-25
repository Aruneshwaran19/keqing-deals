export async function discord(method, path, body, token, { signal, deadline = Infinity } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (token) headers.Authorization = "Bot " + token;
  for (let attempt = 0; ; attempt++) {
    signal?.throwIfAborted();
    const response = await fetch("https://discord.com/api/v10" + path, {
      method,
      headers,
      body: JSON.stringify(body),
      // Workers need a compatibility flag for "error". Manual mode also keeps credentials on this URL.
      redirect: "manual",
      signal: signal ?? AbortSignal.timeout(4000),
    });
    if (response.status !== 429 || attempt === 2) return response;

    const header = response.headers.get("Retry-After");
    let seconds = header === null ? NaN : Number(header);
    if (!Number.isFinite(seconds) || seconds < 0) {
      const data = await response.clone().json().catch(() => null);
      seconds = data?.retry_after;
    }
    // Leave longer rate limits to the next invocation.
    if (!Number.isFinite(seconds) || seconds < 0 || seconds > 4
        || Date.now() + seconds * 1000 + 300 >= deadline) return response;
    await response.body?.cancel();
    await new Promise(resolve => setTimeout(resolve, Math.ceil(seconds * 1000)));
  }
}

const validationFields = new Set([
  "embeds", "fields", "title", "description", "url", "image", "thumbnail",
  "name", "value", "inline", "color", "footer", "author", "timestamp", "content", "allowed_mentions", "parse",
]);
const validationCodes = new Set([
  "BASE_TYPE_REQUIRED", "BASE_TYPE_BAD_LENGTH", "BASE_TYPE_MAX_LENGTH", "BASE_TYPE_MIN_LENGTH",
  "BASE_TYPE_CHOICES", "BASE_TYPE_INVALID_FORMAT", "BASE_TYPE_INT", "BASE_TYPE_BOOLEAN",
  "BASE_TYPE_STRING", "URL_TYPE_INVALID_URL", "URL_TYPE_INVALID_SCHEME", "NUMBER_TYPE_MAX",
  "NUMBER_TYPE_MIN", "MAX_EMBED_SIZE_EXCEEDED",
]);

export async function discordError(response) {
  const body = await response.json().catch(() => null);
  const validation = [];
  function collect(node, path = "", depth = 0) {
    if (!node || typeof node !== "object" || depth > 8 || validation.length >= 8) return;
    if (Array.isArray(node._errors)) {
      for (const error of node._errors.slice(0, 8 - validation.length)) {
        validation.push({
          field: path || "payload",
          code: validationCodes.has(error?.code) ? error.code : "VALIDATION_ERROR",
        });
      }
    }
    for (const [key, value] of Object.entries(node)) {
      if (validationFields.has(key)) collect(value, path ? path + "." + key : key, depth + 1);
      else if (/^\d{1,3}$/.test(key)) collect(value, path + "[" + key + "]", depth + 1);
    }
  }
  // Keep Discord's numeric codes and known field paths. Error messages can echo request data.
  collect(body?.errors);
  return { status: response.status, code: Number.isSafeInteger(body?.code) ? body.code : null, validation };
}
