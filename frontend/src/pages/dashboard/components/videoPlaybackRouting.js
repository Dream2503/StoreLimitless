const NATIVE_BROWSER_VIDEO_EXTENSIONS = new Set([
    ".mp4",
    ".m4v",
    ".webm",
    ".ogv",
    ".ogg",
    ".mov",
]);

export function filePrefersNativePlayback(fileName) {
    const name = String(fileName || "").trim().toLowerCase().split(/[?#]/, 1)[0];
    const extensionIndex = name.lastIndexOf(".");
    return extensionIndex >= 0 && NATIVE_BROWSER_VIDEO_EXTENSIONS.has(name.slice(extensionIndex));
}

/**
 * Prefer the browser's built-in range-capable media element for common formats.
 * Movi remains available as a one-time alternate decoder when native playback fails.
 */
export function shouldUseMoviPlayback({
    fileName,
    streamUrl,
    isNativeMedia3 = false,
    isAndroidWebView = false,
    isMatroska = false,
    moviFallbackFor = "",
    moviFailedFor = "",
}) {
    if (!streamUrl || isNativeMedia3 || isAndroidWebView || isMatroska) return false;
    if (moviFailedFor === streamUrl) return false;
    if (moviFallbackFor === streamUrl) return true;
    return !filePrefersNativePlayback(fileName);
}
