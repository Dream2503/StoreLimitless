// CDN Worker: tunnel registration, discovery and public share redirects.
const FRONTEND = "https://storelimitless.vercel.app";
const KEY = "current-tunnel";
const noStore = {"Cache-Control":"private, no-store, max-age=0","CDN-Cache-Control":"no-store","Referrer-Policy":"no-referrer"};
const MAX_TUNNEL_RECORD_AGE_MS = 2 * 60 * 1000;
export function tunnelOrigin(value) {
  if (typeof value !== "string") return null;
  try {
    const u = new URL(value);
    if (!/^https:\/\/[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.trycloudflare\.com\/?$/i.test(value) ||
        u.protocol !== "https:" || u.username || u.password || u.port || u.pathname !== "/" || u.search || u.hash) return null;
    return u.origin;
  } catch { return null; }
}
function json(data, status=200, request) {
  const headers = new Headers(noStore);
  headers.set("Content-Type","application/json");
  headers.set("Vary","Origin");
  if (request?.headers.get("Origin") === FRONTEND) headers.set("Access-Control-Allow-Origin", FRONTEND);
  return new Response(JSON.stringify(data), {status,headers});
}
function redirect(url, request) {
  const headers = new Headers({...noStore,Location:url.href});
  const requestOrigin = request?.headers.get("Origin");
  if (requestOrigin === FRONTEND || requestOrigin === "null") headers.set("Access-Control-Allow-Origin", requestOrigin);
  headers.set("Vary","Origin");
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
  constructor(ctx, env) { this.ctx=ctx; this.env=env; this.sessions = new Set(); }
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/events" && request.headers.get("Upgrade") === "websocket") {
      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      server.accept();
      this.sessions.add(server);
      server.addEventListener("close", () => this.sessions.delete(server));
      server.addEventListener("error", () => this.sessions.delete(server));
      const current = await this.ctx.storage.get(KEY) || await this.env.REGISTRY.get(KEY, {type:"json"}) || {};
      server.send(JSON.stringify({type:"snapshot", record:current}));
      return new Response(null, {status:101, webSocket:client});
    }
    if (request.method==="POST") {
      const incoming=await request.json();
      if (!tunnelOrigin(incoming.api_url)) return json({error:"Invalid origin"},400);
      let existing=await this.ctx.storage.get(KEY);
      if (!existing) existing=await this.env.REGISTRY.get(KEY,{type:"json"});
      const updated_at=incoming.updated_at || new Date().toISOString();
      let record;
      if (incoming.healthy === false) {
        // Publish the new candidate immediately, but keep public media on the
        // last endpoint that has already passed the public health check.
        const active_api_url=tunnelOrigin(existing?.active_api_url) ||
          (!tunnelOrigin(existing?.candidate_api_url) ? tunnelOrigin(existing?.api_url) : null);
        const active_updated_at=existing?.active_updated_at || existing?.updated_at || null;
        record={
          api_url:active_api_url,
          updated_at:active_updated_at,
          active_api_url,
          active_updated_at,
          candidate_api_url:incoming.api_url,
          candidate_updated_at:updated_at,
        };
      } else {
        // Promote only after the backend confirms its public /health endpoint.
        record={
          api_url:incoming.api_url,
          updated_at,
          active_api_url:incoming.api_url,
          active_updated_at:updated_at,
          candidate_api_url:null,
          candidate_updated_at:null,
        };
      }
      await this.ctx.storage.put(KEY,record);
      if (incoming.healthy !== false) {
        const event = JSON.stringify({type:"promoted", record});
        for (const socket of this.sessions) {
          try { socket.send(event); }
          catch { this.sessions.delete(socket); }
        }
      }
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
export default {
  async fetch(request,env) {
    const url=new URL(request.url);
    // Do not expose the CDN API from the retired Worker role.
    if (env.ROLE !== "cdn") return json({error:"Worker retired or unconfigured"},410,request);
    try {
      if (url.pathname==="/health") return json({ok:true,worker:"cdn",registryConfigured:/^[a-f0-9]{64}$/.test(env.TUNNEL_REGISTRATION_KEY || "")});
      if (url.pathname==="/api/tunnel-events" && request.method==="GET") {
        const socketRequest = new Request("https://registry.internal/events", {
          headers: {Upgrade: "websocket"},
        });
        return registry(env).fetch(socketRequest);
      }
      if (url.pathname==="/api/register") {
        if (request.method!=="POST") return json({error:"Method not allowed"},405,request);
        if (!(await authorized(request,env))) return json({error:"Unauthorized"},401,request);
        let payload;
        try { payload=await readSmallJSON(request); } catch { return json({error:"Invalid registration body"},400,request); }
        const origin=tunnelOrigin(payload?.url);
        if (!origin) return json({error:"Invalid Quick Tunnel origin"},400,request);
        const updated_at=new Date().toISOString();
        const healthy=payload?.healthy !== false;
        const stored=await registry(env).fetch("https://registry.internal/",{
          method:"POST",
          body:JSON.stringify({api_url:origin,updated_at,healthy}),
        });
        if (!stored.ok) return json({error:"Registration failed"},503,request);
        return json({ok:true,registered:true,healthy,candidate:!healthy,updatedAt:updated_at},200,request);
      }
      const sharePath = ["GET", "HEAD"].includes(request.method)
        ? /^\/s\/([A-Za-z0-9_-]{1,128})$/.exec(url.pathname)
        : null;
      const acceptsHtml = (request.headers.get("Accept") || "").toLowerCase().includes("text/html");
      const isVlc = (request.headers.get("User-Agent") || "").toLowerCase().includes("vlc");
      const isMediaRequest = Boolean(sharePath) && (
        !acceptsHtml || request.headers.has("Range") || isVlc
      );

      // Browser navigation opens the React share page. Media clients (including
      // VLC) cannot execute that page, so resolve the current tunnel and send
      // them directly to the signed-capability public stream endpoint instead.
      if (sharePath && !isMediaRequest) {
        const target=new URL(FRONTEND); target.pathname=url.pathname; target.search=url.search; return redirect(target, request);
      }
      // Folder shares and legacy /view links remain frontend routes.
      if (["GET","HEAD"].includes(request.method) && /^\/(f|view)\/[^/]+(?:\/.*)?$/.test(url.pathname)) {
        const target=new URL(FRONTEND); target.pathname=url.pathname; target.search=url.search; return redirect(target, request);
      }
      const stored=await registry(env).fetch("https://registry.internal/");
      if (!stored.ok) return json({error:"Registry unavailable"},503,request);
      const record=await stored.json();
      const activeOrigin=tunnelOrigin(record?.active_api_url) || tunnelOrigin(record?.api_url);
      if (url.pathname==="/api/current-upstream" && request.method==="GET") {
        if (!activeOrigin) return json({error:"No healthy backend tunnel is registered"},503,request);
        const updated_at=record.active_updated_at || record.updated_at;
        const updatedAt = Date.parse(updated_at || "");
        const ageMs = Number.isFinite(updatedAt) ? Math.max(0, Date.now() - updatedAt) : null;
        return json({
          api_url: activeOrigin,
          active_api_url: activeOrigin,
          candidate: false,
          updated_at: updated_at || null,
          age_ms: ageMs,
          stale: ageMs === null || ageMs > MAX_TUNNEL_RECORD_AGE_MS,
        },200,request);
      }
      if (sharePath && isMediaRequest) {
        if (!activeOrigin) return json({error:"No healthy backend tunnel is active"},503,request);
        const target=new URL(activeOrigin);
        target.pathname="/public/stream/" + sharePath[1];
        target.searchParams.set("external", "1");
        return redirect(target, request);
      }
      // Only anonymous public reads redirect. Authenticated clients must
      // discover and connect directly; redirects can discard credentials.
      if (["GET","HEAD"].includes(request.method) && url.pathname.startsWith("/public/") && !request.headers.has("Authorization")) {
        if (!activeOrigin) return json({error:"No healthy backend tunnel is active"},503,request);
        const target=new URL(activeOrigin);target.pathname=url.pathname;target.search=url.search;return redirect(target, request);
      }
      return json({error:"Discover the direct API origin at /api/current-upstream"},409,request);
    } catch {
      return json({error:"StoreLimitless gateway unavailable"},503,request);
    }
  }
};
