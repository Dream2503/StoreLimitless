/** Display hints only: never use stored descriptions to authorize a seek or
 * allocate PDF pages. The loaded player/document remains authoritative. */
export function storedDuration(description) {
    if (description && typeof description === "object" && !Array.isArray(description)) {
        const metadata = description.metadata && typeof description.metadata === "object"
            && !Array.isArray(description.metadata) ? description.metadata : description;
        const seconds = Number(metadata.duration_seconds);
        return Number.isSafeInteger(seconds) && seconds > 0
            ? {seconds, estimated: Boolean(metadata.duration_estimated)}
            : null;
    }
    const match = /^(~)?(\d{1,5}):([0-5]\d):([0-5]\d)$/.exec(String(description ?? "").trim());
    if (!match) return null;
    const seconds = Number(match[2])*3600 + Number(match[3])*60 + Number(match[4]);
    return Number.isSafeInteger(seconds) && seconds > 0 ? {seconds, estimated: Boolean(match[1])} : null;
}

export function formatDurationLabel(seconds, estimated = false) {
    const total = Math.round(Number(seconds));
    if (!Number.isSafeInteger(total) || total <= 0) return "";
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const remainder = total % 60;
    const label = String(hours).padStart(2, "0") + ":" + String(minutes).padStart(2, "0") + ":" + String(remainder).padStart(2, "0");
    return (estimated ? "~" : "") + label;
}
export function storedLineCount(description) {
    if (description && typeof description === "object" && !Array.isArray(description)) {
        const count = Number(description.lines);
        return Number.isSafeInteger(count) && count > 0 ? count : 0;
    }
    const match = /^([\d,]+)\s+lines?(?:\s*[·|,]\s*~?[\d,]+\s+chars?\/line)?$/i.exec(String(description ?? "").trim());
    if (!match) return 0;
    const count = Number(match[1].replaceAll(",", ""));
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
}
export function storedAverageCharsPerLine(description) {
    if (description && typeof description === "object" && !Array.isArray(description)) {
        const count = Number(description.average_chars_per_line);
        return Number.isSafeInteger(count) && count > 0 ? count : 0;
    }
    const match = /(?:^|[·|,])\s*~?([\d,]+)\s+chars?\/line\s*$/i.exec(String(description ?? "").trim());
    if (!match) return 0;
    const count = Number(match[1].replaceAll(",", ""));
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
}
export function storedPageCount(description) {
    if (description && typeof description === "object" && !Array.isArray(description)) {
        const count = Number(description.pages);
        return Number.isSafeInteger(count) && count > 0 ? count : 0;
    }
    const match = /^(\d+|\d{1,3}(?:,\d{3})+) pages?$/i.exec(String(description ?? "").trim());
    if (!match) return 0;
    const count = Number(match[1].replaceAll(",", ""));
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
}
export function previewLoadingHint(kind, description) {
    if (kind === "pdf") {
        const count = storedPageCount(description);
        return count ? "0 / " + count + " pages" : "";
    }
    if (kind === "video" || kind === "audio") {
        const duration = storedDuration(description);
        return duration ? "0:00 / " + formatDurationLabel(duration.seconds, duration.estimated) : "";
    }
    return "";
}
function withArchiveVideoMetadata(entry) {
    if (!entry || typeof entry !== "object") return entry;
    const videoMetadata = entry.video_metadata
        ?? entry.preview?.video_metadata
        ?? entry.metadata?.video_metadata;
    if (!videoMetadata || typeof videoMetadata !== "object") return entry;
    const video = Array.isArray(videoMetadata.video) ? videoMetadata.video[0] || {} : {};
    const duration = Number(videoMetadata.duration_seconds);
    const description = {
        metadata: {
            duration_seconds: Number.isFinite(duration) && duration > 0 ? duration : 0,
            video,
            width: Number(video.width) || 0,
            height: Number(video.height) || 0,
        },
    };
    return {...entry, description};
}

export function previewMetadataHint({fileId, publicToken, privateFile, publicFile, navigationEntry, routeHint}) {
    if (publicToken) {
        if (publicFile) return withArchiveVideoMetadata(publicFile);
        return routeHint?.shareId === publicToken ? withArchiveVideoMetadata(routeHint) : null;
    }
    const directoryEntry = navigationEntry && String(navigationEntry.id) === String(fileId)
        ? navigationEntry
        : null;
    // Directory archive metadata is preferred to the file detail response.
    if (privateFile && directoryEntry) {
        return withArchiveVideoMetadata({...privateFile, ...directoryEntry});
    }
    if (directoryEntry) return withArchiveVideoMetadata(directoryEntry);
    if (privateFile) return withArchiveVideoMetadata(privateFile);
    return routeHint?.id != null && String(routeHint.id) === String(fileId)
        ? withArchiveVideoMetadata(routeHint)
        : null;
}
