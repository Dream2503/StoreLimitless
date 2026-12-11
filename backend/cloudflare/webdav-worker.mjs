// StoreLimitless WebDAV Worker. Routes WebDAV requests through the latest
// Cloudflare Quick Tunnel registered by the CLOUD backend process.
const REGISTRY_KEY = "current-tunnel";
const PUBLIC_DAV_ORIGIN = "https://webdav.storelimitless.workers.dev";
const FRONTEND_ORIGIN = "https://storelimitless.vercel.app";
const NO_STORE = {
  "Cache-Control": "private, no-store, max-age=0",
  "CDN-Cache-Control": "no-store",
  "Referrer-Policy": "no-referrer",
};
const DAV_METHODS = new Set([
  "OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "MKCOL",
  "DELETE", "MOVE", "COPY", "PROPPATCH",
]);

function quickTunnelOrigin(value) {
  if (typeof value !== "string" || value.length > 512) return null;
  try {
    const url = new URL(value);
    const validHostname =
      /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.trycloudflare\.com$/i.test(url.hostname);
    if (
      !validHostname || url.protocol !== "https:" || url.username || url.password
      || url.port || url.pathname !== "/" || url.search || url.hash
    ) return null;
    return url.origin;
  } catch {
    return null;
  }
}

function corsHeaders(request) {
  const headers = new Headers({
    "Access-Control-Allow-Methods": [...DAV_METHODS].join(", "),
    "Access-Control-Allow-Headers":
      "Authorization, Content-Type, Depth, Destination, Overwrite, Range, If-Range, If-None-Match, Origin",
    "Access-Control-Expose-Headers":
      "Content-Length, Content-Range, ETag, Last-Modified, DAV",
    "Access-Control-Max-Age": "86400",
    "Vary": "Origin",
  });
  const origin = request.headers.get("Origin");
  if (origin === FRONTEND_ORIGIN) {
    headers.set("Access-Control-Allow-Origin", FRONTEND_ORIGIN);
    headers.set("Access-Control-Allow-Credentials", "true");
  } else if (origin === "null") {
    headers.set("Access-Control-Allow-Origin", "null");
  }
  return headers;
}

function response(body, status, request, extraHeaders = {}) {
  const headers = new Headers(NO_STORE);
  for (const [name, value] of corsHeaders(request)) headers.set(name, value);
  for (const [name, value] of Object.entries(extraHeaders)) headers.set(name, value);
  return new Response(body, {status, headers});
}

function rewriteDestination(value, tunnelOrigin) {
  if (!value) return null;
  const destination = new URL(value, PUBLIC_DAV_ORIGIN);
  if (
    destination.origin !== PUBLIC_DAV_ORIGIN
    || destination.username || destination.password
    || destination.search || destination.hash
  ) throw new Error("WebDAV Destination must remain on the public WebDAV origin.");
  const target = new URL(tunnelOrigin);
  target.pathname = "/webdav" + destination.pathname;
  return target.href;
}

function rewriteLocation(value, tunnelOrigin) {
  if (!value) return value;
  try {
    const location = new URL(value, tunnelOrigin);
    if (location.origin !== tunnelOrigin) return value;
    const publicUrl = new URL(PUBLIC_DAV_ORIGIN);
    const path = location.pathname.startsWith("/webdav")
      ? location.pathname.slice("/webdav".length) || "/"
      : location.pathname;
    publicUrl.pathname = path;
    publicUrl.search = location.search;
    publicUrl.hash = location.hash;
    return publicUrl.href;
  } catch {
    return value;
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "OPTIONS") return response(null, 204, request);
    if (!DAV_METHODS.has(request.method)) {
      return response(
        JSON.stringify({error: "Method not allowed"}),
        405,
        request,
        {"Content-Type": "application/json", "Allow": [...DAV_METHODS].join(", ")},
      );
    }

    try {
      const record = await env.REGISTRY.get(REGISTRY_KEY, {type: "json"});
      const tunnelOrigin = quickTunnelOrigin(record?.api_url);
      if (!tunnelOrigin) {
        return response(
          JSON.stringify({error: "No backend Quick Tunnel is registered"}),
          503,
          request,
          {"Content-Type": "application/json"},
        );
      }

      const target = new URL(tunnelOrigin);
      target.pathname = "/webdav" + url.pathname;
      target.search = url.search;
      const headers = new Headers(request.headers);
      for (const name of [
        "host", "cf-connecting-ip", "cf-ipcountry", "cf-ray", "cf-visitor",
        "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
      ]) headers.delete(name);
      headers.set("X-Forwarded-Host", url.host);
      headers.set("X-Forwarded-Proto", "https");
      headers.set("X-StoreLimitless-DAV-Root", "1");
      if (headers.has("Destination")) {
        headers.set("Destination", rewriteDestination(headers.get("Destination"), tunnelOrigin));
      }

      const upstreamRequest = new Request(target.href, request);
      const upstreamResponse = await fetch(new Request(upstreamRequest, {
        headers,
        redirect: "manual",
        cache: "no-store",
      }));
      const responseHeaders = new Headers(upstreamResponse.headers);
      for (const [name, value] of Object.entries(NO_STORE)) responseHeaders.set(name, value);
      for (const [name, value] of corsHeaders(request)) responseHeaders.set(name, value);
      const location = responseHeaders.get("Location");
      if (location) responseHeaders.set("Location", rewriteLocation(location, tunnelOrigin));
      return new Response(upstreamResponse.body, {
        status: upstreamResponse.status,
        statusText: upstreamResponse.statusText,
        headers: responseHeaders,
      });
    } catch {
      return response(
        JSON.stringify({error: "StoreLimitless WebDAV gateway unavailable"}),
        502,
        request,
        {"Content-Type": "application/json"},
      );
    }
  },
};
