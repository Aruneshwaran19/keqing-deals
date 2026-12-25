export async function discord(method, path, body, token) {
  const headers = { "Content-Type": "application/json" };
  if (token) headers.Authorization = "Bot " + token;
  for (let attempt = 0; ; attempt++) {
    const response = await fetch("https://discord.com/api/v10" + path, {
      method,
      headers,
      body: JSON.stringify(body),
      redirect: "error",
      signal: AbortSignal.timeout(4000),
    });
    if (response.status !== 429 || attempt === 2) return response;

    const header = response.headers.get("Retry-After");
    let seconds = header === null ? NaN : Number(header);
    if (!Number.isFinite(seconds) || seconds < 0) {
      const data = await response.clone().json().catch(() => null);
      seconds = data?.retry_after;
    }
    // Leave longer rate limits to the next invocation.
    if (!Number.isFinite(seconds) || seconds < 0 || seconds > 4) return response;
    await response.body?.cancel();
    await new Promise(resolve => setTimeout(resolve, Math.ceil(seconds * 1000)));
  }
}
