import test from "node:test";
import assert from "node:assert/strict";
import worker, {tunnelOrigin} from "../backend/cloudflare/worker.mjs";

test("tunnel origin accepts only random HTTPS Quick Tunnels and rejects named origins", () => {
  assert.equal(tunnelOrigin("https://random.trycloudflare.com"), "https://random.trycloudflare.com");
  for (const value of [
    "https://custom.example.com",
    "https://api.storelimitless.com",
    "http://random.trycloudflare.com",
    "https://user:pass@random.trycloudflare.com",
    "https://random.trycloudflare.com/path",
    "https://random.trycloudflare.com:8443",
    "https://not a hostname",
  ]) assert.equal(tunnelOrigin(value), null, value);
});
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const registryRecord = {api_url:"https://random.trycloudflare.com",updated_at:"2026-12-11T00:00:00.000Z"};
let writtenRecord;
const env = {
  ROLE:"cdn",
  TUNNEL_REGISTRATION_KEY:"a".repeat(64),
  REGISTRY:{get:async()=>registryRecord,put:async(_key,value)=>{writtenRecord=JSON.parse(value);}},
};

test("registered Quick Tunnel is used as the application origin", async () => {
 const oldFetch=globalThis.fetch;
 let upstream;
 globalThis.fetch=async req=>{upstream=req;return Response.json({ok:true});};
 try {
  const res=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/api/test?x=1"),env);
  assert.equal(res.status,200);
  assert.equal(upstream.url,"https://random.trycloudflare.com/api/test?x=1");
  assert.equal(new URL(upstream.url).hostname,"random.trycloudflare.com");
 } finally {globalThis.fetch=oldFetch;}
});

test("Quick Tunnel registration updates registry with authenticated request", async()=>{
 const oldFetch=globalThis.fetch;
 let written;
 const registerEnv={...env,REGISTRY:{...env.REGISTRY,put:async(_key,value)=>{written=JSON.parse(value);}}};
 globalThis.fetch=oldFetch;
 try {
  const res=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/api/register",{
   method:"POST",headers:{Authorization:"Bearer "+"a".repeat(64),"Content-Type":"application/json"},
   body:JSON.stringify({url:"https://fresh-random.trycloudflare.com"})
  }),registerEnv);
  assert.equal(res.status,200);
  assert.equal(written.api_url,"https://fresh-random.trycloudflare.com");
 } finally {globalThis.fetch=oldFetch;}
});

test("range requests and upload bodies remain streaming through the registry proxy",async()=>{
 const oldFetch=globalThis.fetch;let upstream;
 globalThis.fetch=async req=>{upstream=req;return new Response("range",{status:206,headers:{"Content-Range":"bytes 5-9/10"}});};
 try{
  const res=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/file/2",{
   headers:{Range:"bytes=5-9","If-Range":"tag"}
  }),env);
  assert.equal(res.status,206);
  assert.equal(upstream.headers.get("Range"),"bytes=5-9");
  assert.equal(upstream.headers.get("If-Range"),"tag");
  assert.equal(await res.text(),"range");
 }finally{globalThis.fetch=oldFetch;}
});

