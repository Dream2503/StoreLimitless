/**
 * StoreLimitless uses one permanent public API and frontend gateway.
 *
 * In CLOUD mode, the Vercel frontend sends API traffic to the fixed CDN Worker.
 * The Worker proxies API paths to FastAPI on the VM and serves SPA routes/assets
 * through the existing Vercel deployment. No temporary tunnel discovery is used.
 *
 * LOCAL mode keeps a direct same-host API URL so LAN users do not traverse the
 * public Worker.
 */
const runtimeApiUrl = window.STORELIMITLESS_CONFIG?.API_URL;
const localApiUrl = window.location.port === "5173"
    ? `${window.location.protocol}//${window.location.hostname}:8000`
    : "";

const configuredApiUrl = runtimeApiUrl || localApiUrl || import.meta.env.VITE_API_URL;
export const STABLE_API_PROXY_ORIGIN = "https://cdn.storelimitless.workers.dev";
const FALLBACK_API_URL = String(
    configuredApiUrl === "https://cdn-storelimitless.vercel.app"
        ? STABLE_API_PROXY_ORIGIN
        : configuredApiUrl || STABLE_API_PROXY_ORIGIN,
).replace(/\/+$/, "");

export const API_URL = FALLBACK_API_URL;
const usesWorkerGateway = (() => {
    try {
        return new URL(API_URL).origin === STABLE_API_PROXY_ORIGIN;
    } catch {
        return false;
    }
})();

/** Browser-facing share pages stay under the permanent workers.dev hostname. */
export function publicShareUrl(path) {
    return new URL(path, usesWorkerGateway ? STABLE_API_PROXY_ORIGIN : window.location.origin).toString();
}

/** Media downloads and byte-range playback use the same gateway origin. */
export function publicMediaUrl(path) {
    return new URL(path, usesWorkerGateway ? STABLE_API_PROXY_ORIGIN : API_URL).toString();
}

/**
 * Compatibility entry point retained for existing app modules.
 * There is no registration lookup or dynamic origin to refresh anymore.
 */
export async function initializeApiUrl() {
    return API_URL;
}

/** Uploads and clipboard payloads use the same permanent API origin. */
export async function getDirectUploadApiUrl() {
    return API_URL;
}

/**
 * Compatibility hook retained for the React bootstrap.
 * The fixed VM gateway owns origin routing and recovery; the browser must not
 * try to discover a new tunnel or replay state-changing requests elsewhere.
 */
export function installApiFetchRecovery() {
    // Intentionally empty: all cloud API traffic stays on the stable Worker URL.
}
