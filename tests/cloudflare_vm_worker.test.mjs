import test from "node:test";
import assert from "node:assert/strict";
import worker, {tunnelOrigin} from "../backend/cloudflare/worker.mjs";

test("tunnel origin accepts named hostnames and Quick Tunnels but rejects unsafe values", () => {
  assert.equal(tunnelOrigin("https://vm-origin.example.com"), "https://vm-origin.example.com");
  assert.equal(tunnelOrigin("https://random.trycloudflare.com"), "https://random.trycloudflare.com");
  for (const value of [
    "http://vm-origin.example.com",
    "https://cdn.storelimitless.workers.dev",
    "https://user:pass@vm-origin.example.com",
    "https://vm-origin.example.com/path",
    "https://vm-origin.example.com:8443",
    "https://not a hostname",
  ]) assert.equal(tunnelOrigin(value), null, value);
});

const encoder = new TextEncoder();
const decoder = new TextDecoder();
const env = {
  ROLE: "cdn",
  BACKEND_MODE: "vm",
  VM_BACKEND_ORIGIN: "https://vm.example.test",
  TUNNEL_REGISTRATION_KEY: "x".repeat(64),
};

test("VM ranged GET forwards Range and validators and streams the partial response", async () => {
  const originalFetch = globalThis.fetch;
  let upstreamRequest;
  globalThis.fetch = async request => {
    upstreamRequest = request;
    return new Response(new ReadableStream({
      start(controller) { controller.enqueue(encoder.encode("bytes 10-14/100")); controller.close(); },
    }), {status:206, headers:{
      "Content-Range":"bytes 10-14/100", "Accept-Ranges":"bytes",
      "ETag":'"vm-file"', "Vary":"Accept-Encoding",
    }});
  };
  try {
    const request = new Request("https://cdn.storelimitless.workers.dev/auth/file/7/download", {
      headers:{Origin:"https://storelimitless.vercel.app", Range:"bytes=10-14",
        "If-Range":'"vm-file"', Authorization:"Bearer session"},
    });
    const response = await worker.fetch(request, env);
    assert.equal(response.status, 206);
    assert.equal(upstreamRequest.headers.get("Range"), "bytes=10-14");
    assert.equal(upstreamRequest.headers.get("If-Range"), '"vm-file"');
    assert.equal(upstreamRequest.headers.get("Authorization"), "Bearer session");
    assert.equal(new URL(upstreamRequest.url).href, "https://vm.example.test/auth/file/7/download");
    assert.match(response.headers.get("Vary"), /Accept-Encoding/);
    assert.match(response.headers.get("Vary"), /Origin/);
    assert.equal(response.headers.get("Access-Control-Allow-Origin"), "https://storelimitless.vercel.app");
    assert.equal(response.headers.get("Content-Range"), "bytes 10-14/100");
    assert.equal(decoder.decode(await response.arrayBuffer()), "bytes 10-14/100");
  } finally { globalThis.fetch = originalFetch; }
});

test("VM upload forwards a streaming PUT body and preserves the upstream response", async () => {
  const originalFetch = globalThis.fetch;
  let upstreamRequest;
  globalThis.fetch = async request => {
    upstreamRequest = request;
    const body = await request.arrayBuffer();
    return Response.json({received:body.byteLength},{status:201,headers:{"X-Upload-Result":"stored"}});
  };
  try {
    const body = new ReadableStream({
      start(controller) { controller.enqueue(encoder.encode("chunk-one")); controller.enqueue(encoder.encode("-chunk-two")); controller.close(); },
    });
    const request = new Request("https://cdn.storelimitless.workers.dev/auth/upload/part", {
      method:"PUT",body,duplex:"half",
      headers:{Origin:"https://storelimitless.vercel.app","Content-Type":"application/octet-stream"},
    });
    const response = await worker.fetch(request,env);
    assert.equal(upstreamRequest.method,"PUT");
    assert.equal(upstreamRequest.headers.get("Content-Type"),"application/octet-stream");
    assert.equal((await response.json()).received,20);
    assert.equal(response.status,201);
    assert.equal(response.headers.get("X-Upload-Result"),"stored");
    assert.equal(response.headers.get("Access-Control-Allow-Credentials"),"true");
  } finally { globalThis.fetch = originalFetch; }
});

test("VM health reaches FastAPI while worker-health stays local", async () => {
  const originalFetch=globalThis.fetch;
  let calls=0;
  globalThis.fetch=async request=>{
    calls++;
    assert.equal(new URL(request.url).pathname,"/health");
    return Response.json({service:"StoreLimitless",status:"ok"});
  };
  try {
    const health=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/health"),env);
    assert.deepEqual(await health.json(),{service:"StoreLimitless",status:"ok"});
    const workerHealth=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/worker-health"),env);
    assert.equal((await workerHealth.json()).backendMode,"vm");
    assert.equal(calls,1);
  } finally { globalThis.fetch=originalFetch; }
});

test("VM preflight is handled locally", async () => {
  const originalFetch=globalThis.fetch;
  globalThis.fetch=async()=>{throw new Error("preflight must not contact origin");};
  try {
    const response=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/auth/file",{
      method:"OPTIONS",headers:{Origin:"https://storelimitless.vercel.app",
        "Access-Control-Request-Headers":"authorization,range"},
    }),env);
    assert.equal(response.status,204);
    assert.equal(response.headers.get("Access-Control-Allow-Origin"),"https://storelimitless.vercel.app");
    assert.match(response.headers.get("Access-Control-Allow-Headers"),/Range/);
  } finally { globalThis.fetch=originalFetch; }
});

test("invalid VM origin fails closed", async () => {
  const response=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/health"),{
    ...env,VM_BACKEND_ORIGIN:"https://user:pass@vm.example.test/path",
  });
  assert.equal(response.status,503);
});

test("VM share pages redirect to the static frontend", async () => {
  const response=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/s/share123",{
    headers:{Accept:"text/html"},
  }),env);
  assert.equal(response.status,307);
  assert.equal(response.headers.get("Location"),"https://storelimitless.vercel.app/s/share123");
});

test("registry-backed VM requests proxy to the registered named tunnel hostname", async () => {
  const originalFetch = globalThis.fetch;
  let destination = "";
  globalThis.fetch = async request => {
    destination = request.url;
    return Response.json({service:"StoreLimitless",status:"ok"});
  };
  const namedEnv = {
    ...env,
    BACKEND_MODE:"cloud",
    REGISTRY:{get:async()=>({api_url:"https://vm-api.example.com",updated_at:"2026-12-11T00:00:00.000Z"})},
    TUNNEL_REGISTRY:{
      idFromName:()=> "current",
      get:()=>({fetch:async()=>Response.json({api_url:"https://vm-api.example.com",updated_at:"2026-12-11T00:00:00.000Z"})}),
    },
  };
  try {
    const response=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/auth/me"),namedEnv);
    assert.equal(response.status,409);
    const discovery=await worker.fetch(new Request("https://cdn.storelimitless.workers.dev/api/current-upstream"),namedEnv);
    assert.equal((await discovery.json()).api_url,"https://vm-api.example.com");
  } finally { globalThis.fetch=originalFetch; }
});
