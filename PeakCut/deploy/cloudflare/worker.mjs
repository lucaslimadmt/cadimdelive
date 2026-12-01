function backendUnavailable() {
  return Response.json({ detail: "O servidor completo do PeakCut ainda está indisponível." }, {
    status: 503, headers: { "Cache-Control": "no-store" },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    const reading = ["GET", "HEAD"].includes(request.method);
    if (reading && path === "/") return Response.redirect(new URL("/app", url), 302);
    if (reading && (path === "/app" || path.startsWith("/app/"))) {
      return env.ASSETS.fetch(new Request(new URL("/", url), { method: request.method }));
    }

    let upstream;
    try {
      upstream = new URL(env.PEAKCUT_BACKEND_ORIGIN);
      if (upstream.protocol !== "https:" || !upstream.hostname.endsWith(".modal.run")
        || upstream.username || upstream.password || upstream.port || upstream.pathname !== "/"
        || upstream.search || upstream.hash) return backendUnavailable();
    } catch {
      return backendUnavailable();
    }

    if (!reading && request.method !== "OPTIONS" && request.headers.get("origin") !== url.origin) {
      return new Response("Forbidden", { status: 403 });
    }
    upstream.pathname = path;
    upstream.search = url.search;
    const headers = new Headers();
    for (const name of ["Authorization", "Accept", "Content-Type", "Cookie", "If-None-Match",
      "If-Modified-Since", "Origin", "Range", "Sec-Fetch-Site", "X-Requested-With"]) {
      if (request.headers.has(name)) headers.set(name, request.headers.get(name));
    }
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", url.protocol.slice(0, -1));
    try {
      const response = await fetch(upstream, {
        method: request.method, headers, body: request.body, redirect: "manual",
      });
      const outgoing = new Response(response.body, response);
      outgoing.headers.set("Cache-Control", "private, no-store");
      const location = response.headers.get("location");
      if (location) {
        const next = new URL(location, upstream);
        if (next.origin === upstream.origin) {
          outgoing.headers.set("location", next.pathname + next.search + next.hash);
        }
      }
      return outgoing;
    } catch {
      return backendUnavailable();
    }
  },
};
