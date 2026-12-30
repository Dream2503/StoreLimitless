import test from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.mjs";

const WORKER = "https://cdn.storelimitless.workers.dev";
const VM_HOST = "129-203-43-21.sslip.io";
const API_ORIGIN = `https://${VM_HOST}:8000`;
const FRONTEND_ORIGIN = `https://${VM_HOST}:5173`;
const ORIGIN_TOKEN = "a".repeat(64);

function environment(overrides = {}) {
  return {
    ROLE: "cdn",
    VM_API_ORIGIN: API_ORIGIN,
    VM_FRONTEND_ORIGIN: FRONTEND_ORIGIN,
    ORIGIN_AUTH_TOKEN: ORIGIN_TOKEN,
    ...overrides,
  };
}

async function withFetch(handler, callback) {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = handler;
  try {
    return await callback();
  } finally {
    globalThis.fetch = originalFetch;
  }
}

function request(path, {method = "GET", headers = {}, body} = {}) {
  return new Request(`${WORKER}${path}`, {method, headers, body});
}

test("current-upstream returns the fixed workers.dev gateway, never a VM or tunnel URL", async () => {
  const response = await worker.fetch(request("/api/current-upstream"), environment());
  assert.equal(response.status, 200);
  const payload = await response.json();
  assert.equal(payload.api_url, WORKER);
  assert.equal(payload.proxy, true);
  assert.equal(payload.stale, false);
});

test("API requests are proxied to VM FastAPI with the origin key and forwarding headers", async () => {
  await withFetch(async upstream => {
    assert.equal(upstream.url, `${API_ORIGIN}/auth/login`);
    assert.equal(upstream.headers.get("X-StoreLimitless-Origin-Key"), ORIGIN_TOKEN);
    assert.equal(upstream.headers.get("X-Forwarded-Host"), "cdn.storelimitless.workers.dev");
    assert.equal(upstream.headers.get("X-Forwarded-Proto"), "https");
    assert.equal(upstream.headers.get("X-Real-IP"), "203.0.113.9");
    assert.equal(await upstream.text(), "credentials");
    return new Response(JSON.stringify({ok: true}), {
      status: 200,
      headers: {"Content-Type": "application/json"},
    });
  }, async () => {
    const response = await worker.fetch(request("/auth/login", {
      method: "POST",
      headers: {"Content-Type": "application/json", "CF-Connecting-IP": "203.0.113.9"},
      body: "credentials",
    }), environment());
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Cache-Control"), "private, no-store, max-age=0");
    assert.equal(response.headers.get("CDN-Cache-Control"), "no-store");
    assert.deepEqual(await response.json(), {ok: true});
  });
});

test("frontend document routes are proxied to VM port 5173 without the API origin key", async () => {
  await withFetch(async upstream => {
    assert.equal(upstream.url, `${FRONTEND_ORIGIN}/view/282?tab=details`);
    assert.equal(upstream.headers.get("X-StoreLimitless-Origin-Key"), null);
    return new Response("<html>VM frontend</html>", {
      headers: {"Content-Type": "text/html"},
    });
  }, async () => {
    const response = await worker.fetch(request("/view/282?tab=details", {
      headers: {Accept: "text/html"},
    }), environment());
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Cache-Control"), "private, no-store, max-age=0");
    assert.match(await response.text(), /VM frontend/);
  });
});

test("root and static frontend assets use VM port 5173", async () => {
  const calls = [];
  await withFetch(async upstream => {
    calls.push(upstream.url);
    return new Response("asset");
  }, async () => {
    await worker.fetch(request("/"), environment());
    await worker.fetch(request("/assets/index-a1b2.js"), environment());
  });
  assert.deepEqual(calls, [
    `${FRONTEND_ORIGIN}/`,
    `${FRONTEND_ORIGIN}/assets/index-a1b2.js`,
  ]);
});

test("VLC and ranged share requests are streamed through FastAPI without a redirect", async () => {
  await withFetch(async upstream => {
    assert.equal(upstream.url, `${API_ORIGIN}/public/stream/0123456789abcdef?external=1`);
    assert.equal(upstream.method, "GET");
    assert.equal(upstream.headers.get("Range"), "bytes=0-1048575");
    assert.equal(upstream.headers.get("X-StoreLimitless-Origin-Key"), ORIGIN_TOKEN);
    return new Response("partial-media", {
      status: 206,
      headers: {"Content-Range": "bytes 0-12/100", "Accept-Ranges": "bytes"},
    });
  }, async () => {
    const response = await worker.fetch(request("/s/0123456789abcdef", {
      headers: {
        Accept: "*/*",
        "User-Agent": "VLC/3.0.21",
        Range: "bytes=0-1048575",
      },
    }), environment());
    assert.equal(response.status, 206);
    assert.equal(response.headers.get("Content-Range"), "bytes 0-12/100");
    assert.equal(response.headers.get("Cache-Control"), "private, no-store, max-age=0");
    assert.equal(response.headers.get("CDN-Cache-Control"), "no-store");
    assert.equal(await response.text(), "partial-media");
  });
});

test("browser share navigation stays on the VM-hosted frontend", async () => {
  await withFetch(async upstream => {
    assert.equal(upstream.url, `${FRONTEND_ORIGIN}/s/0123456789abcdef`);
    return new Response("<html>share page</html>", {
      headers: {"Content-Type": "text/html"},
    });
  }, async () => {
    const response = await worker.fetch(request("/s/0123456789abcdef", {
      headers: {Accept: "text/html,application/xhtml+xml", "User-Agent": "Mozilla/5.0"},
    }), environment());
    assert.equal(response.status, 200);
    assert.match(await response.text(), /share page/);
  });
});

test("folder share and view routes stay on the VM-hosted frontend", async () => {
  const calls = [];
  await withFetch(async upstream => {
    calls.push(upstream.url);
    return new Response("page");
  }, async () => {
    await worker.fetch(request("/f/0123456789abcdef"), environment());
    await worker.fetch(request("/view/282"), environment());
  });
  assert.deepEqual(calls, [
    `${FRONTEND_ORIGIN}/f/0123456789abcdef`,
    `${FRONTEND_ORIGIN}/view/282`,
  ]);
});

test("health checks reach FastAPI, while worker health stays local", async () => {
  await withFetch(async upstream => {
    assert.equal(upstream.url, `${API_ORIGIN}/health`);
    assert.equal(upstream.headers.get("X-StoreLimitless-Origin-Key"), ORIGIN_TOKEN);
    return Response.json({service: "StoreLimitless", status: "ok"});
  }, async () => {
    const response = await worker.fetch(request("/health"), environment());
    assert.deepEqual(await response.json(), {service: "StoreLimitless", status: "ok"});
  });
  const response = await worker.fetch(request("/_worker/health"), environment());
  assert.deepEqual(await response.json(), {
    ok: true, worker: "cdn", originConfigured: true,
  });
});

test("legacy dynamic tunnel registration is retired", async () => {
  const response = await worker.fetch(request("/api/register", {method: "POST"}), environment());
  assert.equal(response.status, 410);
});

test("invalid or missing VM origins fail closed", async () => {
  const env = environment({VM_API_ORIGIN: "https://127.0.0.1:8000"});
  const response = await worker.fetch(request("/health"), env);
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), {error: "StoreLimitless VM origin is not configured"});
});

test("origin authentication token is required", async () => {
  const response = await worker.fetch(request("/api/current-upstream"), environment({
    ORIGIN_AUTH_TOKEN: "",
  }));
  assert.equal(response.status, 503);
});
