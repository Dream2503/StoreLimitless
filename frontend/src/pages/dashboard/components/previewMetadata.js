/** Merge directory-archive preview data with durable file descriptions for loading skeletons. */
export function mergePreviewDescription(preview, description) {
    const isRecord = value => value && typeof value === "object" && !Array.isArray(value);
    const stored = isRecord(description) ? description : null;
    const archived = isRecord(preview) ? preview : null;
    if (!archived) return stored;
    if (!stored) return archived;

    const archivedMetadata = isRecord(archived.metadata) ? archived.metadata : {};
    const archivedVideo = isRecord(archived.video_metadata)
        ? archived.video_metadata
        : isRecord(archived.preview?.video_metadata) ? archived.preview.video_metadata : {};
    const hasStoredMediaMetadata = ["width", "height", "duration_seconds"]
        .some(key => stored[key] !== undefined && stored[key] !== null);
    return {
        ...archived,
        metadata: {...stored, ...archivedMetadata},
        ...(hasStoredMediaMetadata || Object.keys(archivedVideo).length
            ? {video_metadata: {...(hasStoredMediaMetadata ? stored : {}), ...archivedVideo}}
            : {}),
    };
}

/** Display hints from directory-archive and durable file metadata; loaded media remains authoritative. */
export function storedDuration(preview) {
    if (!preview || typeof preview !== "object" || Array.isArray(preview)) return null;
    const metadata = preview.preview?.video_metadata ?? preview.video_metadata ?? preview.metadata ?? preview;
    const seconds = Number(metadata.duration_seconds);
    return Number.isFinite(seconds) && seconds > 0
        ? {seconds, estimated: Boolean(metadata.duration_estimated)}
        : null;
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

export function storedLineCount(preview) {
    if (!preview || typeof preview !== "object" || Array.isArray(preview)) return 0;
    const metadata = preview.preview?.metadata ?? preview.metadata ?? preview;
    const count = Number(metadata.lines);
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
}

export function storedAverageCharsPerLine(preview) {
    if (!preview || typeof preview !== "object" || Array.isArray(preview)) return 0;
    const metadata = preview.preview?.metadata ?? preview.metadata ?? preview;
    const count = Number(metadata.average_chars_per_line);
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
}

export function storedPageCount(preview) {
    if (!preview || typeof preview !== "object" || Array.isArray(preview)) return 0;
    const metadata = preview.preview?.metadata ?? preview.metadata ?? preview;
    const count = Number(metadata.pages);
    return Number.isSafeInteger(count) && count > 0 ? count : 0;
}

export function previewLoadingHint(kind, preview) {
    if (kind === "pdf") {
        const count = storedPageCount(preview);
        return count ? "0 / " + count + " pages" : "";
    }
    if (kind === "video" || kind === "audio") {
        const duration = storedDuration(preview);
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
    return {
        ...entry,
        preview: {
            ...(entry.preview && typeof entry.preview === "object" ? entry.preview : {}),
            video_metadata: videoMetadata,
        },
    };
}

export function previewMetadataHint({fileId, publicToken, privateFile, publicFile, navigationEntry, routeHint}) {
    if (publicToken) {
        if (publicFile) return withArchiveVideoMetadata(publicFile);
        return routeHint?.shareId === publicToken ? withArchiveVideoMetadata(routeHint) : null;
    }
    const directoryEntry = navigationEntry && String(navigationEntry.id) === String(fileId)
        ? navigationEntry
        : null;
    if (privateFile && directoryEntry) {
        return withArchiveVideoMetadata({...privateFile, ...directoryEntry});
    }
    if (directoryEntry) return withArchiveVideoMetadata(directoryEntry);
    if (privateFile) return withArchiveVideoMetadata(privateFile);
    return routeHint?.id != null && String(routeHint.id) === String(fileId)
        ? withArchiveVideoMetadata(routeHint)
        : null;
}
/** Show an unavailable state only when no usable preview asset exists. */
export function shouldShowPreviewUnavailable({kind, preview, assets, previewProcessing}) {
    const hasUsableAsset = Boolean(
        assets?.thumbnail || assets?.thumbnail_url
        || assets?.video_preview || assets?.video_preview_url
        || preview?.text_preview_content
    );
    if (hasUsableAsset || previewProcessing?.status === "processing") return false;

    return previewProcessing?.status === "failed"
        || Boolean(preview?.preview_error)
        || Boolean(preview?.preview_warnings?.thumbnail || preview?.preview_warnings?.video_preview)
        || kind === "video";
}
