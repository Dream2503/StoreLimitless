// CDN Worker: CLOUD tunnel registry and VM-mode streaming reverse proxy.
const FRONTEND = "https://storelimitless.vercel.app";
const KEY = "current-tunnel";
const noStore = {"Cache-Control":"private, no-store, max-age=0","CDN-Cache-Control":"no-store","Referrer-Policy":"no-referrer"};
export function tunnelOrigin(value) {
  if (typeof value !== "string" || value.length > 512) return null;
  try {
    const u = new URL(value);
    const hostname = u.hostname.toLowerCase();
    const isQuickTunnel = /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.trycloudflare\.com$/i.test(hostname);
    const isNamedTunnel = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(hostname)
      && hostname !== "cdn.storelimitless.workers.dev";
    if ((!isQuickTunnel && !isNamedTunnel) ||
        u.protocol !== "https:" || u.username || u.password || u.port || u.pathname !== "/" || u.search || u.hash) return null;
    return u.origin;
  } catch { return null; }
}
function corsHeaders(request) {
  const headers = new Headers({
    "Access-Control-Allow-Methods": "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type, Range, If-Range, If-None-Match, If-Modified-Since, Accept, Origin, X-Requested-With, X-StoreLimitless-Player, X-StoreLimitless-Playback-Id",
    "Access-Control-Expose-Headers": "Content-Range, Accept-Ranges, Content-Length, Content-Disposition, ETag, Retry-After, X-StoreLimitless-Audio-Cache-Ready",
    "Access-Control-Max-Age": "86400",
    "Vary": "Origin",
  });
  const origin = request?.headers.get("Origin");
  if (origin === FRONTEND) {
    headers.set("Access-Control-Allow-Origin", FRONTEND);
    headers.set("Access-Control-Allow-Credentials", "true");
  } else if (origin === "null") {
    // Keep support for redirect-tainted public media requests from opaque
    // origins; protected API calls still require the signed/session token.
    headers.set("Access-Control-Allow-Origin", "null");
  }
  return headers;
}
function preflight(request) {
  const headers = corsHeaders(request);
  headers.set("Cache-Control", "private, no-store, max-age=0");
  return new Response(null, {status:204, headers});
}
function json(data, status=200, request) {
  const headers = new Headers(noStore);
  headers.set("Content-Type","application/json");
  for (const [name, value] of corsHeaders(request)) headers.set(name, value);
  return new Response(JSON.stringify(data), {status,headers});
}
function redirect(url, request) {
  const headers = new Headers({...noStore,Location:url.href});
  for (const [name, value] of corsHeaders(request)) headers.set(name, value);
  return new Response(null,{status:307,headers});
}
async function authorized(request, env) {
  if (!/^[a-f0-9]{64}$/.test(env.TUNNEL_REGISTRATION_KEY || "")) return false;
  const candidate = /^Bearer (.+)$/i.exec(request.headers.get("Authorization") || "")?.[1];
  if (!/^[a-f0-9]{64}$/.test(candidate || "")) return false;
  const encode = new TextEncoder();
  const a = await crypto.subtle.digest("SHA-256",encode.encode(candidate));
  const b = await crypto.subtle.digest("SHA-256",encode.encode(env.TUNNEL_REGISTRATION_KEY));
  return crypto.subtle.timingSafeEqual(a,b);
}
async function readSmallJSON(request) {
  if (!request.body) throw new Error("Missing body");
  const reader = request.body.getReader();
  const chunks=[]; let length=0;
  try {
    for (;;) {
      const {done,value}=await reader.read();
      if (done) break;
      length+=value.byteLength;
      if (length>2048) { await reader.cancel(); throw new Error("Too large"); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes=new Uint8Array(length); let offset=0;
  for(const chunk of chunks) { bytes.set(chunk,offset); offset+=chunk.length; }
  return JSON.parse(new TextDecoder().decode(bytes));
}
// One strongly consistent registry; KV only bootstraps older installations.
export class TunnelRegistry {
  constructor(ctx, env) { this.ctx=ctx; this.env=env; }
  async fetch(request) {
    if (request.method==="POST") {
      const record=await request.json();
      if (!tunnelOrigin(record.api_url)) return json({error:"Invalid origin"},400);
      await this.ctx.storage.put(KEY,record);
      return json(record);
    }
    let record=await this.ctx.storage.get(KEY);
    if (!record) record=await this.env.REGISTRY.get(KEY,{type:"json"});
    return json(record||{});
  }
}
function registry(env) {
  return env.TUNNEL_REGISTRY.get(env.TUNNEL_REGISTRY.idFromName("current"));
}
function vmOrigin(env, requestUrl) {
  const value = String(env.VM_BACKEND_ORIGIN || "").trim();
  if (!value) return null;
  try {
    const origin = new URL(value);
    if (origin.protocol !== "https:" || !origin.hostname || origin.username || origin.password ||
        origin.pathname !== "/" || origin.search || origin.hash ||
        origin.origin === new URL(requestUrl).origin) return null;
    return origin.origin;
  } catch { return null; }
}

async function proxyToVM(request, env, url) {
  const origin = vmOrigin(env, request.url);
  if (!origin) return json({error:"VM origin is not configured"},503,request);
  const target = new URL(origin);
  target.pathname = url.pathname;
  target.search = url.search;
  const headers = new Headers(request.headers);
  for (const name of ["host","cf-connecting-ip","cf-ipcountry","cf-ray","cf-visitor",
    "x-forwarded-for","x-forwarded-host","x-forwarded-proto"]) headers.delete(name);
  headers.set("x-forwarded-host", url.host);
  headers.set("x-forwarded-proto", "https");
  // Clone the original request with only its URL replaced. This preserves
  // browser-provided body streaming, duplex semantics, method, and request
  // metadata without buffering uploads in the Worker.
  const upstreamRequest = new Request(target.href, request);
  const upstreamHeaders = new Headers(upstreamRequest.headers);
  for (const name of ["host","cf-connecting-ip","cf-ipcountry","cf-ray","cf-visitor",
    "x-forwarded-for","x-forwarded-host","x-forwarded-proto"]) upstreamHeaders.delete(name);
  upstreamHeaders.set("x-forwarded-host", url.host);
  upstreamHeaders.set("x-forwarded-proto", "https");
  const response = await fetch(new Request(upstreamRequest, {
    headers: upstreamHeaders,
    redirect: "manual",
  }));
  const responseHeaders = new Headers(response.headers);
  for (const [name, value] of corsHeaders(request)) {
    if (name.toLowerCase() !== "vary") responseHeaders.set(name, value);
  }
  responseHeaders.append("Vary", "Origin");
  return new Response(response.body, {status: response.status, statusText: response.statusText, headers: responseHeaders});
}

export default {
  async fetch(request,env) {
    const url=new URL(request.url);
    // Do not expose the CDN API from the retired Worker role.
    if (env.ROLE !== "cdn") return json({error:"Worker retired or unconfigured"},410,request);
    try {
      const backendMode = String(env.BACKEND_MODE || "cloud").toLowerCase();
      const workerHealth = () => json({ok:true,worker:"cdn",backendMode,registryConfigured:/^[a-f0-9]{64}$/.test(env.TUNNEL_REGISTRATION_KEY || "")},200,request);
      if (url.pathname === "/worker-health") return workerHealth();
      if (backendMode !== "cloud" && backendMode !== "vm") return json({error:"Unsupported backend mode"},503,request);
      // Keep the historical CDN /health response in CLOUD mode. VM /health
      // must reach FastAPI so the VM startup probe checks the actual backend.
      if (url.pathname === "/health" && backendMode !== "vm") return workerHealth();
      if (request.method === "OPTIONS") return preflight(request);
      // VM requests bypass the tunnel registry and are streamed to the configured VM origin.
      if (backendMode === "vm") {
        if (["GET","HEAD"].includes(request.method) && /^\/(s|f|view)\/[^/]+(?:\/.*)?$/.test(url.pathname)) {
          const target = new URL(FRONTEND); target.pathname = url.pathname; target.search = url.search;
          return redirect(target, request);
        }
        return proxyToVM(request, env, url);
      }
      if (url.pathname==="/api/register") {
        if (request.method!=="POST") return json({error:"Method not allowed"},405,request);
        if (!(await authorized(request,env))) return json({error:"Unauthorized"},401,request);
        let payload;
        try { payload=await readSmallJSON(request); } catch { return json({error:"Invalid registration body"},400,request); }
        const origin=tunnelOrigin(payload?.url);
        if (!origin) return json({error:"Invalid HTTPS tunnel origin"},400,request);
        const updated_at=new Date().toISOString();
        const stored=await registry(env).fetch("https://registry.internal/",{method:"POST",body:JSON.stringify({api_url:origin,updated_at})});
        if (!stored.ok) return json({error:"Registration failed"},503,request);
        return json({ok:true,registered:true,updatedAt:updated_at},200,request);
      }
      // Share routes are React routes, not FastAPI routes. The permanent URL
      // opens the existing frontend, which discovers the tunnel for data.
      if (["GET","HEAD"].includes(request.method) && /^\/(s|f|view)\/[^/]+(?:\/.*)?$/.test(url.pathname)) {
        const target=new URL(FRONTEND); target.pathname=url.pathname; target.search=url.search; return redirect(target, request);
      }
      const stored=await registry(env).fetch("https://registry.internal/");
      if (!stored.ok) return json({error:"Registry unavailable"},503,request);
      const record=await stored.json();
      const origin=tunnelOrigin(record?.api_url);
      if (!origin) return json({error:"No backend tunnel is registered"},503,request);
      if (url.pathname==="/api/current-upstream" && request.method==="GET")
        return json({api_url:origin,updated_at:record.updated_at||null},200,request);
      // Only anonymous public reads redirect. Authenticated clients must
      // discover and connect directly; redirects can discard credentials.
      if (["GET","HEAD"].includes(request.method) && url.pathname.startsWith("/public/") && !request.headers.has("Authorization")) {
        const target=new URL(origin);target.pathname=url.pathname;target.search=url.search;return redirect(target, request);
      }
      return json({error:"Discover the direct API origin at /api/current-upstream"},409,request);
    } catch {
      return json({error:"StoreLimitless gateway unavailable"},503,request);
    }
  }
};
