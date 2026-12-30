/**
 * StoreLimitless clients connect directly to the selected backend.
 *
 * CLOUD can serve the React files and API from the VM's same HTTPS origin.
 * The installed Vercel website remains a frontend shell, but all feature
 * requests (including API, uploads, shares, downloads and media) go directly
 * to the VM instead of hitting Vercel rewrites or a Cloudflare Worker.
 */
const VM_API_URL = "https://129-203-43-21.sslip.io:8000";
const runtimeApiUrl = window.STORELIMITLESS_CONFIG?.API_URL;
const buildApiUrl = String(import.meta.env.VITE_API_URL || "").trim().replace(/^["']|["']$/g, "");
const localApiUrl = window.location.port === "5173"
    ? `${window.location.protocol}//${window.location.hostname}:8000`
    : "";
const isVercelHost = window.location.hostname === "storelimitless.vercel.app"
    || window.location.hostname.endsWith(".vercel.app");
const vercelApiUrl = isVercelHost ? VM_API_URL : "";

const configuredApiUrl = runtimeApiUrl || buildApiUrl || localApiUrl || vercelApiUrl || window.location.origin;
export const API_URL = String(configuredApiUrl).replace(/\/+$/, "");

/** Public links always use the stable, human-facing website hostname. */
const PUBLIC_APP_ORIGIN = "https://storelimitless.vercel.app";

export function publicShareUrl(path) {
    return new URL(path, PUBLIC_APP_ORIGIN).toString();
}

/** Media downloads and byte-range playback go directly to the selected backend. */
export function publicMediaUrl(path) {
    return new URL(path, API_URL).toString();
}

/**
 * Compatibility entry point retained for existing app modules.
 * API origin selection is deterministic and never uses a proxy registry.
 */
export async function initializeApiUrl() {
    return API_URL;
}

/** Uploads and clipboard payloads use the same direct API origin. */
export async function getDirectUploadApiUrl() {
    return API_URL;
}

/**
 * Compatibility hook retained for the React bootstrap.
 * Requests are never replayed against a proxy or alternate backend.
 */
export function installApiFetchRecovery() {
    // Intentionally empty: requests stay on the selected backend origin.
}
