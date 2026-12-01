export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const route = url.pathname;
    const login = request.method === "GET" && route === "/login";
    const allowed = login || (request.method === "POST" && route === "/jobs")
      || (["GET", "HEAD"].includes(request.method) && (route === "/status" || /^\/clips\/[\w-]+\/[\w.-]+\.mp4$/.test(route)));
    if (!allowed) return new Response("Not found", { status: 404 });
    if (request.method === "POST" && (request.headers.get("origin") !== url.origin
      || request.headers.get("x-peakcut-mobile") !== "1")) {
      return new Response("Forbidden", { status: 403 });
    }

    let upstream;
    try {
      upstream = new URL(env.MODAL_ORIGIN);
      if (upstream.protocol !== "https:" || !upstream.hostname.endsWith(".modal.run")
        || upstream.username || upstream.password || upstream.port || upstream.pathname !== "/"
        || upstream.search || upstream.hash) throw new Error();
    } catch {
      return Response.json({ detail: "O processamento no Modal ainda não foi conectado." }, { status: 503 });
    }
    upstream.pathname = login ? "/status" : route;
    const headers = new Headers();
    for (const name of ["Authorization", "Content-Type", "Range", "X-PeakCut-Mobile"]) {
      if (request.headers.has(name)) headers.set(name, request.headers.get(name));
    }
    try {
      const response = await fetch(upstream, {
        method: request.method, headers, body: request.body, redirect: "manual",
      });
      if (login && response.ok) return new Response(null, { status: 303, headers: { Location: "/" } });
      const result = new Response(response.body, response);
      result.headers.set("Cache-Control", "private, no-store");
      return result;
    } catch {
      return Response.json({ detail: "O processamento no Modal está indisponível." }, { status: 502 });
    }
  },
};
