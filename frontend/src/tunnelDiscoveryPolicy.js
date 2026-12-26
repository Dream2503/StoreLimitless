/**
 * Enforce the global minimum interval between Cloudflare registry requests.
 *
 * Forced refreshes bypass the normal periodic refresh interval, but never this
 * minimum. This bounds recovery traffic when many requests fail concurrently
 * or visibility/page-resume events fire together.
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
    return force === true || elapsed >= refreshIntervalMs;
}
