import test from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.mjs";

const API_ORIGIN = "https://active-tunnel.trycloudflare.com";

function environment() {
  const registry = {
    fetch: async () => new Response(JSON.stringify({ api_url: API_ORIGIN, updated_at: "2026-12-15T00:00:00Z" }), {
      headers: { "Content-Type": "application/json" },
    }),
  };
  return {
    ROLE: "cdn",
    TUNNEL_REGISTRY: { idFromName: () => "current", get: () => registry },
    REGISTRY: { get: async () => null },
  };
}

async function request(path, headers = {}, method = "GET") {
  return worker.fetch(new Request(`https://cdn.storelimitless.workers.dev${path}`, {
    method,
    headers,
  }), environment());
}

test("browser navigation to a short share opens the frontend", async () => {
  const response = await request("/s/0123456789abcdef", {
    Accept: "text/html,application/xhtml+xml",
    "User-Agent": "Mozilla/5.0 Chrome/130.0",
  });
  assert.equal(response.status, 307);
  assert.equal(response.headers.get("Location"), "https://storelimitless.vercel.app/s/0123456789abcdef");
});

test("VLC share requests redirect to the active raw byte-range stream", async () => {
  const response = await request("/s/0123456789abcdef", {
    Accept: "*/*",
    "User-Agent": "VLC/3.0.21 LibVLC/3.0.21",
    Range: "bytes=0-1048575",
  });
  assert.equal(response.status, 307);
  assert.equal(response.headers.get("Location"), `${API_ORIGIN}/public/stream/0123456789abcdef?external=1`);
});

test("non-browser clients receive the media stream even without a VLC user agent", async () => {
  const response = await request("/s/0123456789abcdef", {
    Accept: "application/octet-stream",
    "User-Agent": "curl/8.0",
  });
  assert.equal(response.status, 307);
  assert.equal(response.headers.get("Location"), `${API_ORIGIN}/public/stream/0123456789abcdef?external=1`);
});

test("folder share links remain frontend routes", async () => {
  const response = await request("/f/0123456789abcdef", {
    Accept: "*/*",
    "User-Agent": "VLC/3.0.21",
  });
  assert.equal(response.status, 307);
  assert.equal(response.headers.get("Location"), "https://storelimitless.vercel.app/f/0123456789abcdef");
});

test("VLC HEAD probes bypass the frontend even without a Range header", async () => {
  const response = await request("/s/0123456789abcdef", {
    Accept: "*/*",
    "User-Agent": "VLC/3.0.21 LibVLC/3.0.21",
  }, "HEAD");
  assert.equal(response.status, 307);
  assert.equal(response.headers.get("Location"), `${API_ORIGIN}/public/stream/0123456789abcdef?external=1`);
});

test("a ranged browser media request bypasses the HTML share page", async () => {
  const response = await request("/s/0123456789abcdef", {
    Accept: "text/html,application/xhtml+xml",
    "User-Agent": "Mozilla/5.0 Chrome/130.0",
    Range: "bytes=0-1023",
  });
  assert.equal(response.status, 307);
  assert.equal(response.headers.get("Location"), `${API_ORIGIN}/public/stream/0123456789abcdef?external=1`);
});
test("current-upstream identifies expired registry timestamps", async () => {
  const env = environment();
  env.TUNNEL_REGISTRY.get = () => ({
    fetch: async () => new Response(JSON.stringify({
      api_url: API_ORIGIN,
      updated_at: "2000-01-01T00:00:00.000Z",
    }), {headers: {"Content-Type": "application/json"}}),
  });
  const response = await worker.fetch(new Request(
    "https://cdn.storelimitless.workers.dev/api/current-upstream"
  ), env);
  assert.equal(response.status, 200);
  const payload = await response.json();
  assert.equal(payload.stale, true);
  assert.equal(payload.api_url, API_ORIGIN);
});
