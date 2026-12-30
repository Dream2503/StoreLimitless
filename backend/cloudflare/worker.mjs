// Stable workers.dev gateway for the VM-hosted StoreLimitless frontend and API.
const WORKER_ORIGIN = "https://cdn.storelimitless.workers.dev";
const FRONTEND_API_PREFIXES = ["/auth", "/public", "/health", "/openapi.json", "/docs", "/redoc"];
const noStore = {
  "Cache-Control": "private, no-store, max-age=0",
  "CDN-Cache-Control": "no-store",
  "Referrer-Policy": "no-referrer",
};

function json(data, status = 200, request) {
  const headers = new Headers(noStore);
  headers.set("Content-Type", "application/json");
  headers.set("Vary", "Origin");
  const origin = request?.headers.get("Origin");
  if (origin === WORKER_ORIGIN || origin === "null") {
    headers.set("Access-Control-Allow-Origin", origin);
    headers.set("Access-Control-Allow-Credentials", "true");
  }
  return new Response(JSON.stringify(data), {status, headers});
}

function validatedOrigin(value, scheme, port) {
  if (typeof value !== "string" || !value.trim()) return null;
  try {
    const url = new URL(value);
    if (
      url.protocol !== scheme
      || !/^[0-9]+-[0-9]+-[0-9]+-[0-9]+\.sslip\.io$/i.test(url.hostname)
      || url.port !== String(port)
      || url.username
      || url.password
      || url.pathname !== "/"
      || url.search
      || url.hash
    ) return null;
    return url.origin;
  } catch {
    return null;
  }
}

function getOrigins(env) {
  const api = validatedOrigin(env.VM_API_ORIGIN, "https:", 8000);
  const frontend = validatedOrigin(env.VM_FRONTEND_ORIGIN, "https:", 5173);
  const token = String(env.ORIGIN_AUTH_TOKEN || "");
  if (!api || !frontend || !/^[a-f0-9]{64}$/.test(token)) return null;
  if (new URL(api).hostname !== new URL(frontend).hostname) return null;
  return {api, frontend, token};
}

function isApiRequest(request, url) {
  const path = url.pathname;
  if (request.method !== "GET" && request.method !== "HEAD") return true;
  return FRONTEND_API_PREFIXES.some(prefix => path === prefix || path.startsWith(prefix + "/"));
}

function isHtmlNavigation(request) {
  const accept = (request.headers.get("Accept") || "").toLowerCase();
  const userAgent = (request.headers.get("User-Agent") || "").toLowerCase();
  return accept.includes("text/html") && !request.headers.has("Range") && !userAgent.includes("vlc");
}

async function proxy(request, targetUrl, token = "", origins = null, preventCache = false) {
  const upstream = new Request(targetUrl, request);
  upstream.headers.delete("Host");
  upstream.headers.set("X-Forwarded-Host", new URL(request.url).host);
  upstream.headers.set("X-Forwarded-Proto", "https");
  const clientIp = request.headers.get("CF-Connecting-IP");
  if (clientIp) {
    upstream.headers.set("X-Forwarded-For", clientIp);
    upstream.headers.set("X-Real-IP", clientIp);
  }
  if (token) upstream.headers.set("X-StoreLimitless-Origin-Key", token);

  const response = await fetch(upstream, {redirect: "manual"});
  const headers = new Headers(response.headers);
  let changed = false;

  if (preventCache) {
    headers.set("Cache-Control", "private, no-store, max-age=0");
    headers.set("CDN-Cache-Control", "no-store");
    changed = true;
  }

  const location = response.headers.get("Location");
  if (location && origins) {
    try {
      const redirectUrl = new URL(location, targetUrl);
      if (redirectUrl.origin === origins.api || redirectUrl.origin === origins.frontend) {
        headers.set(
          "Location",
          WORKER_ORIGIN + redirectUrl.pathname + redirectUrl.search + redirectUrl.hash,
        );
        changed = true;
      }
    } catch {
      // Leave malformed or external redirect targets untouched.
    }
  }

  if (changed) {
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers,
    });
  }
  return response;
}

function appendPath(origin, path, search) {
  const target = new URL(origin);
  target.pathname = path;
  target.search = search;
  return target;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== "cdn.storelimitless.workers.dev") {
      return json({error: "Unknown StoreLimitless gateway host"}, 404, request);
    }
    if (url.pathname === "/_worker/health" && request.method === "GET") {
      return json({ok: true, worker: "cdn", originConfigured: Boolean(getOrigins(env))}, 200, request);
    }
    if (url.pathname === "/api/register") {
      return json({error: "Dynamic tunnel registration has been retired"}, 410, request);
    }
    if (url.pathname === "/api/current-upstream" && request.method === "GET") {
      if (!getOrigins(env)) return json({error: "VM origin is not configured"}, 503, request);
      return json({
        api_url: WORKER_ORIGIN,
        updated_at: null,
        age_ms: null,
        stale: false,
        proxy: true,
      }, 200, request);
    }

    const origins = getOrigins(env);
    if (!origins) return json({error: "StoreLimitless VM origin is not configured"}, 503, request);

    // Browser share navigation stays on the VM-hosted React application.
    // VLC, HEAD, Range and non-HTML share requests are routed to FastAPI.
    const sharePath = ["GET", "HEAD"].includes(request.method)
      ? /^\/s\/([A-Za-z0-9_-]{1,128})\/?$/.exec(url.pathname)
      : null;
    if (sharePath && !isHtmlNavigation(request)) {
      const target = appendPath(origins.api, `/public/stream/${sharePath[1]}`, "");
      target.searchParams.set("external", "1");
      return proxy(request, target, origins.token, origins, true);
    }

    // Keep all browser-facing SPA routes, including /view/{id}, on port 5173.
    if (sharePath || (["GET", "HEAD"].includes(request.method)
      && /^\/(f|view)\/[^/]+(?:\/.*)?$/.test(url.pathname))) {
      return proxy(
        request,
        appendPath(origins.frontend, url.pathname, url.search),
        "",
        origins,
        isHtmlNavigation(request),
      );
    }

    const apiRequest = isApiRequest(request, url);
    const origin = apiRequest ? origins.api : origins.frontend;
    const target = appendPath(origin, url.pathname, url.search);
    return proxy(request, target, apiRequest ? origins.token : "", origins, apiRequest || isHtmlNavigation(request));
  },
};
