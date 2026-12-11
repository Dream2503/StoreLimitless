// StoreLimitless direct-IP gateway. The VM origin is Nginx over HTTPS.
const ORIGIN = "https://129.203.8.72";
const FRONTEND = "https://storelimitless.vercel.app";
const CDN = "https://cdn.storelimitless.workers.dev";
const DAV = "https://webdav.storelimitless.workers.dev";
const noStore = {"Cache-Control":"private, no-store, max-age=0","CDN-Cache-Control":"no-store","Referrer-Policy":"no-referrer"};
const davMethods = new Set(["OPTIONS","PROPFIND","GET","HEAD","PUT","MKCOL","DELETE","MOVE","COPY","PROPPATCH"]);
function corsHeaders(request) {
  const headers = new Headers({"Access-Control-Allow-Methods":"GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS","Access-Control-Allow-Headers":"Authorization, Content-Type, Range, If-Range, If-None-Match, If-Modified-Since, Accept, Origin, X-Requested-With, X-StoreLimitless-Player, X-StoreLimitless-Playback-Id","Access-Control-Expose-Headers":"Content-Range, Accept-Ranges, Content-Length, Content-Disposition, ETag, Retry-After, X-StoreLimitless-Audio-Cache-Ready","Access-Control-Max-Age":"86400","Vary":"Origin"});
  const origin=request?.headers.get("Origin");
  if (origin===FRONTEND || origin==="null") { headers.set("Access-Control-Allow-Origin",origin); if (origin===FRONTEND) headers.set("Access-Control-Allow-Credentials","true"); }
  return headers;
}
function preflight(request) { const headers=corsHeaders(request); for(const [key,value] of Object.entries(noStore)) headers.set(key,value); return new Response(null,{status:204,headers}); }
function json(data,status=200,request) { const headers=new Headers(noStore); headers.set("Content-Type","application/json"); for(const [key,value] of corsHeaders(request)) headers.set(key,value); return new Response(JSON.stringify(data),{status,headers}); }
function redirect(url,request) { const headers=new Headers({...noStore,Location:url.href}); for(const [key,value] of corsHeaders(request)) headers.set(key,value); return new Response(null,{status:307,headers}); }
function upstreamHeaders(request,publicHost,env) {
  const headers=new Headers(request.headers);
  for(const name of ["host","forwarded","x-forwarded-for","x-forwarded-host","x-forwarded-proto","x-real-ip","x-storelimitless-origin-secret"]) headers.delete(name);
  headers.set("X-Forwarded-Host",publicHost); headers.set("X-Forwarded-Proto","https");
  if (typeof env.ORIGIN_SECRET==="string" && env.ORIGIN_SECRET) headers.set("X-StoreLimitless-Origin-Secret",env.ORIGIN_SECRET);
  return headers;
}
function rewriteLocation(value,publicOrigin) { if(!value)return value; try { const location=new URL(value,ORIGIN); if(location.origin===ORIGIN){ const publicURL=new URL(publicOrigin); publicURL.pathname=location.pathname; publicURL.search=location.search; publicURL.hash=location.hash; return publicURL.href; } } catch {} return value; }
function upstreamURL(pathname,search="") { const target=new URL(ORIGIN); target.pathname=pathname; target.search=search; return target; }
async function proxy(request,target,publicOrigin,env) {
  const headers=upstreamHeaders(request,new URL(request.url).host,env);
  const upstreamRequest=new Request(target.href,request);
  const response=await fetch(new Request(upstreamRequest,{redirect:"manual",cache:"no-store",headers}));
  const output=new Headers(response.headers); for(const [key,value] of Object.entries(noStore)) output.set(key,value);
  for(const [key,value] of corsHeaders(request)) output.set(key,value);
  const location=output.get("Location"); if(location) output.set("Location",rewriteLocation(location,publicOrigin));
  return new Response(response.body,{status:response.status,statusText:response.statusText,headers:output});
}
function davDestination(value) { if(!value)return null; if(!value.startsWith("/")&&!value.startsWith("https://"))throw new Error("Invalid destination"); const url=new URL(value,DAV); if(url.origin!==DAV||url.username||url.password||url.search||url.hash)throw new Error("Invalid destination"); return upstreamURL("/webdav"+url.pathname).href; }
async function handleDAV(request,url,env) {
  if(!davMethods.has(request.method)) return new Response(null,{status:405,headers:{...noStore,Allow:[...davMethods].join(", ")}});
  const headers=upstreamHeaders(request,url.host,env); headers.delete("x-storelimitless-dav-root"); headers.set("X-StoreLimitless-DAV-Root","1");
  if(headers.has("Destination")) { try { headers.set("Destination",davDestination(headers.get("Destination"))); } catch { return json({error:"Destination must be on this WebDAV server"},502,request); } }
  const upstreamRequest=new Request(upstreamURL("/webdav"+url.pathname,url.search).href,request);
  const response=await fetch(new Request(upstreamRequest,{redirect:"manual",cache:"no-store",headers}));
  const output=new Headers(response.headers); for(const [key,value] of Object.entries(noStore)) output.set(key,value); for(const [key,value] of corsHeaders(request)) output.set(key,value);
  const location=output.get("Location"); if(location) output.set("Location",rewriteLocation(location,DAV));
  return new Response(response.body,{status:response.status,statusText:response.statusText,headers:output});
}
export default { async fetch(request,env) {
  const url=new URL(request.url); const isDAV=env.ROLE==="webdav";
  try {
    if(request.method==="OPTIONS") return preflight(request);
    if(!isDAV && url.pathname==="/health") return json({ok:true,worker:"cdn",origin:ORIGIN,mode:"direct-ip"},200,request);
    if(!isDAV && url.pathname==="/api/current-upstream" && request.method==="GET") return json({api_url:CDN,updated_at:"direct-ip-origin",webdav_url:DAV,gnome_dav_url:"davs://webdav.storelimitless.workers.dev"},200,request);
    if(!isDAV && url.pathname==="/api/register") return json({error:"Tunnel registration is disabled; this gateway uses the configured VM origin."},410,request);
    if(!isDAV && ["GET","HEAD"].includes(request.method) && /^\/(s|f|view)\/[^/]+(?:\/.*)?$/.test(url.pathname)) { const target=new URL(FRONTEND); target.pathname=url.pathname; target.search=url.search; return redirect(target,request); }
    if(isDAV) return await handleDAV(request,url,env);
    return await proxy(request,upstreamURL(url.pathname,url.search),CDN,env);
  } catch { return json({error:"StoreLimitless gateway unavailable"},502,request); }
} };
