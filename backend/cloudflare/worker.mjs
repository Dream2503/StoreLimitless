// CDN Worker: CLOUD tunnel registry and VM-mode streaming reverse proxy.
const FRONTEND = "https://storelimitless.vercel.app";
const KEY = "current-tunnel";
const noStore = {"Cache-Control":"private, no-store, max-age=0","CDN-Cache-Control":"no-store","Referrer-Policy":"no-referrer"};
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


async function getRegisteredOrigin(env) {
  const record = await env.REGISTRY.get(KEY, {type:"json"});
  return {record:record || {}, origin:tunnelOrigin(record?.api_url)};
}
async function proxyRegistered(request, origin, publicOrigin) {
  const target = new URL(origin);
  const incoming = new URL(request.url);
  target.pathname = incoming.pathname;
  target.search = incoming.search;
  const headers = new Headers(request.headers);
  for (const name of ["host","cf-connecting-ip","cf-ipcountry","cf-ray","cf-visitor",
    "x-forwarded-for","x-forwarded-host","x-forwarded-proto"]) headers.delete(name);
  headers.set("x-forwarded-host", incoming.host);
  headers.set("x-forwarded-proto", "https");
  const upstream = new Request(target.href, request);
  const response = await fetch(new Request(upstream, {
    headers, redirect:"manual", cache:"no-store"
  }));
  const responseHeaders = new Headers(response.headers);
  for (const [name,value] of Object.entries(noStore)) responseHeaders.set(name,value);
  for (const [name,value] of corsHeaders(request)) responseHeaders.set(name,value);
  const location = responseHeaders.get("Location");
  if (location) {
    try {
      const next = new URL(location, origin);
      if (next.origin === origin) {
        const publicURL = new URL(publicOrigin);
        publicURL.pathname = next.pathname;
        publicURL.search = next.search;
        publicURL.hash = next.hash;
        responseHeaders.set("Location", publicURL.href);
      }
    } catch {}
  }
  return new Response(response.body, {
    status:response.status, statusText:response.statusText, headers:responseHeaders
  });
}

export default {
  async fetch(request,env) {
    const url = new URL(request.url);
    if (env.ROLE !== "cdn") return json({error:"Worker retired or unconfigured"},410,request);
    try {
      const workerHealth = () => json({ok:true,worker:"cdn",backendMode:"cloud",
        registryConfigured:/^[a-f0-9]{64}$/.test(env.TUNNEL_REGISTRATION_KEY || "")},200,request);
      if (url.pathname === "/worker-health") return workerHealth();
      if (url.pathname === "/health") return workerHealth();
      if (request.method === "OPTIONS") return preflight(request);
      if (url.pathname === "/api/register") {
        if (request.method !== "POST") return json({error:"Method not allowed"},405,request);
        if (!(await authorized(request,env))) return json({error:"Unauthorized"},401,request);
        let payload;
        try { payload = await readSmallJSON(request); }
        catch { return json({error:"Invalid registration body"},400,request); }
        const origin = tunnelOrigin(payload?.url);
        if (!origin || !/^[a-z0-9-]+\.trycloudflare\.com$/i.test(new URL(origin).hostname))
          return json({error:"Invalid HTTPS Quick Tunnel origin"},400,request);
        const updated_at = new Date().toISOString();
        await env.REGISTRY.put(KEY, JSON.stringify({api_url:origin,updated_at}));
        return json({ok:true,registered:true,updatedAt:updated_at},200,request);
      }
      if (["GET","HEAD"].includes(request.method) && /^\/(s|f|view)\/[^/]+(?:\/.*)?$/.test(url.pathname)) {
        const target = new URL(FRONTEND);
        target.pathname = url.pathname;
        target.search = url.search;
        return redirect(target,request);
      }
      const {record,origin} = await getRegisteredOrigin(env);
      if (!origin) return json({error:"No backend tunnel is registered"},503,request);
      if (url.pathname === "/api/current-upstream" && request.method === "GET")
        return json({api_url:origin,updated_at:record.updated_at || null},200,request);
      return await proxyRegistered(request,origin,CDN);
    } catch {
      return json({error:"StoreLimitless gateway unavailable"},503,request);
    }
  }
};
