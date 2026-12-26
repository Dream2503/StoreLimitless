import test from "node:test";
import assert from "node:assert/strict";

import {shouldStartTunnelDiscovery} from "../src/tunnelDiscoveryPolicy.js";

const minimum = {minIntervalMs: 1000, refreshIntervalMs: 0};

test("the initial startup lookup is allowed", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...minimum, now: 100, lastAttemptAt: null,
    }), true);
});

test("healthy sessions never make proactive registry requests", () => {
    for (const now of [1_000, 15_000, 60_000, 3_600_000]) {
        assert.equal(shouldStartTunnelDiscovery({
            ...minimum, now, lastAttemptAt: 100,
        }), false);
    }
});

test("failure recovery is throttled to at most one lookup per second", () => {
    const attemptedAt = [0, 150, 350, 700, 999, 1000, 1450, 1999, 2000];
    let lastAttemptAt = null;
    const allowedAt = [];

    for (const now of attemptedAt) {
        if (shouldStartTunnelDiscovery({
            ...minimum, now, lastAttemptAt, force: true,
        })) {
            allowedAt.push(now);
            lastAttemptAt = now;
        }
    }

    assert.deepEqual(allowedAt, [0, 1000, 2000]);
});

test("forced recovery remains rate-limited when normal polling is disabled", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...minimum, now: 10_999, lastAttemptAt: 10_000, force: true,
    }), false);
    assert.equal(shouldStartTunnelDiscovery({
        ...minimum, now: 11_000, lastAttemptAt: 10_000, force: true,
    }), true);
});

test("a backwards clock does not bypass the minimum interval", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...minimum, now: 900, lastAttemptAt: 1000, force: true,
    }), false);
});
