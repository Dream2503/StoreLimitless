/**
 * Enforce the global minimum interval between Cloudflare registry requests.
 *
 * A zero refresh interval disables proactive lookups after initial startup.
 * Forced discovery is reserved for failure recovery and still obeys the minimum
 * interval, bounding traffic when multiple requests fail together.
 */
export function shouldStartTunnelDiscovery({
    now,
    lastAttemptAt,
    force = false,
    minIntervalMs = 1000,
    refreshIntervalMs = 15000,
}) {
    if (lastAttemptAt == null || !Number.isFinite(lastAttemptAt)) return true;

    const elapsed = now - lastAttemptAt;
    if (elapsed < minIntervalMs) return false;
    if (force === true) return true;

    // Zero disables periodic discovery entirely. Only failure recovery may
    // query the registry again after the initial application-startup lookup.
    return refreshIntervalMs > 0 && elapsed >= refreshIntervalMs;
}
