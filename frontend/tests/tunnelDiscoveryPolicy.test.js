import test from "node:test";
import assert from "node:assert/strict";

import {shouldStartTunnelDiscovery} from "../src/tunnelDiscoveryPolicy.js";

const intervals = {minIntervalMs: 1000, refreshIntervalMs: 15000};

test("the first tunnel discovery is allowed", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...intervals, now: 100, lastAttemptAt: null,
    }), true);
});

test("forced recovery cannot bypass the one-second minimum", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...intervals, now: 10_999, lastAttemptAt: 10_000, force: true,
    }), false);
    assert.equal(shouldStartTunnelDiscovery({
        ...intervals, now: 11_000, lastAttemptAt: 10_000, force: true,
    }), true);
});

test("ordinary refreshes still wait for the periodic interval", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...intervals, now: 24_999, lastAttemptAt: 10_000,
    }), false);
    assert.equal(shouldStartTunnelDiscovery({
        ...intervals, now: 25_000, lastAttemptAt: 10_000,
    }), true);
});

test("concurrent recovery attempts are limited to one registry request per second", () => {
    const attemptedAt = [0, 150, 350, 700, 999, 1000, 1450, 1999, 2000];
    let lastAttemptAt = null;
    const allowedAt = [];

    for (const now of attemptedAt) {
        if (shouldStartTunnelDiscovery({
            ...intervals, now, lastAttemptAt, force: true,
        })) {
            allowedAt.push(now);
            lastAttemptAt = now;
        }
    }

    assert.deepEqual(allowedAt, [0, 1000, 2000]);
});

test("a backwards clock does not bypass the minimum interval", () => {
    assert.equal(shouldStartTunnelDiscovery({
        ...intervals, now: 900, lastAttemptAt: 1000, force: true,
    }), false);
});
