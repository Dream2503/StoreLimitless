const PREVIEW_ASSET_NAMES = new Set(["thumbnail", "video_preview"]);

/** Select at most 16 files, keeping pointer-hover requests ahead of background work. */
export function selectPreviewAssetBatch(queue, priorityFileIds = new Set(), limit = 16) {
    return [...queue.values()]
        .sort((left, right) => {
            const leftPriority = left.priority || priorityFileIds.has(left.fileId) ? 1 : 0;
            const rightPriority = right.priority || priorityFileIds.has(right.fileId) ? 1 : 0;
            return rightPriority - leftPriority;
        })
        .slice(0, Math.min(16, Math.max(1, limit)));
}

/** Parse and validate the length-prefixed binary response for thumbnail/video batches. */
export function parsePreviewAssetBatch(binary, expectedGeneration, requestsById) {
    const bytes = binary instanceof Uint8Array ? binary : new Uint8Array(binary);
    if (bytes.byteLength < 4) throw new Error("Preview asset batch response is incomplete.");

    const headerLength = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(0, false);
    if (headerLength > bytes.byteLength - 4) {
        throw new Error("Preview asset batch response header is invalid.");
    }
    const header = JSON.parse(new TextDecoder().decode(bytes.subarray(4, 4 + headerLength)));
    if (Number(header.generation) !== Number(expectedGeneration) || !Array.isArray(header.items)) {
        throw new Error("Preview asset batch generation or manifest is invalid.");
    }

    let payloadOffset = 4 + headerLength;
    const seen = new Set();
    const parsed = [];
    for (const item of header.items) {
        const fileId = String(item.file_id ?? "");
        const assetName = String(item.asset_name ?? "");
        const request = requestsById.get(fileId);
        const url = assetName === "thumbnail"
            ? request?.thumbnailUrl
            : assetName === "video_preview" ? request?.videoPreviewUrl : null;
        const key = `${fileId}:${assetName}`;
        const size = Number(item.size);
        if (
            !request
            || !PREVIEW_ASSET_NAMES.has(assetName)
            || seen.has(key)
            || !Number.isSafeInteger(size)
            || size <= 0
            || payloadOffset + size > bytes.byteLength
        ) {
            throw new Error("Preview asset batch response contains an invalid entry.");
        }
        // One unavailable asset URL must not invalidate all sibling previews.
        if (url) {
            parsed.push({
                key,
                fileId,
                assetName,
                url,
                contentType: item.content_type || (assetName === "video_preview" ? "video/mp4" : "image/webp"),
                bytes: bytes.slice(payloadOffset, payloadOffset + size),
            });
        }
        seen.add(key);
        payloadOffset += size;
    }

    if (payloadOffset !== bytes.byteLength) {
        throw new Error("Preview asset batch response has trailing data.");
    }
    return parsed;
}
