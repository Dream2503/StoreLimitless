/**
 * StoreLimitless clients connect directly to the selected backend.
 *
 * CLOUD serves the built React files and API from the same VM FastAPI origin.
 * There is no Vercel or Cloudflare Worker request proxy in the live path.
 * LOCAL source mode keeps its Vite-to-FastAPI port mapping.
 */
const runtimeApiUrl = window.STORELIMITLESS_CONFIG?.API_URL;
const localApiUrl = window.location.port === "5173"
    ? `${window.location.protocol}//${window.location.hostname}:8000`
    : "";

const configuredApiUrl = runtimeApiUrl || localApiUrl || import.meta.env.VITE_API_URL || window.location.origin;
export const API_URL = String(configuredApiUrl).replace(/\/+$/, "");

/** Browser-facing share pages use the same direct VM origin as the dashboard. */
export function publicShareUrl(path) {
    return new URL(path, window.location.origin).toString();
}

/** Media downloads and byte-range playback go directly to the selected backend. */
export function publicMediaUrl(path) {
    return new URL(path, API_URL).toString();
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
 * Direct VM requests are never retried against a third-party proxy or alternate
 * backend, which could replay a state-changing request.
 */
export function installApiFetchRecovery() {
    // Intentionally empty: requests stay on the selected backend origin.
}
