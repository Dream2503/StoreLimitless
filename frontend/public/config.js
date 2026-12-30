/**
 * Resolve the backend independently of the page's hosting origin.
 *
 * The Vercel URL is only the installed web-app entry point. All application
 * features must call the VM directly. When this same frontend bundle is served
 * by the VM, FastAPI provides /config.js dynamically and this static fallback
 * is not used.
 */
(() => {
    const hostname = window.location.hostname.toLowerCase();
    const isVercelHost = hostname === "storelimitless.vercel.app" || hostname.endsWith(".vercel.app");
    const isLocalVite = window.location.port === "5173";
    const apiUrl = isVercelHost
        ? "https://129-203-43-21.sslip.io:8000"
        : isLocalVite
            ? `${window.location.protocol}//${hostname}:8000`
            : window.location.origin;

    window.STORELIMITLESS_CONFIG = {
        ...(window.STORELIMITLESS_CONFIG || {}),
        API_URL: apiUrl,
        HOST_MODE: isVercelHost ? "CLOUD" : isLocalVite ? "LOCAL" : "CLOUD",
    };
})();
