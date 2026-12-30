const PREVIEW_ASSET_NAMES = new Set(["thumbnail", "video_preview"]);
const MAX_PREVIEW_ASSET_HEADER_BYTES = 16 * 1024 * 1024;
const MAX_PREVIEW_ASSET_BYTES = 128 * 1024 * 1024;

/**
 * Consume one directory-wide preview response without buffering the complete
 * directory in browser memory. The response starts with a 4-byte big-endian
 * JSON header length, followed by the manifest and each asset payload in order.
 */
export async function consumePreviewAssetStream(body, expectedGeneration, requestsById, onAsset) {
    if (!body || typeof body.getReader !== "function") {
        throw new Error("Directory preview response did not contain a readable body.");
    }
    if (!(requestsById instanceof Map) || typeof onAsset !== "function") {
        throw new Error("Directory preview response handlers are invalid.");
    }

    const reader = body.getReader();
    let chunk = new Uint8Array(0);
    let chunkOffset = 0;
    let streamDone = false;
    let completed = false;

    const ensureBytes = async () => {
        while (chunkOffset >= chunk.byteLength && !streamDone) {
            const next = await reader.read();
            streamDone = Boolean(next.done);
            chunk = next.done ? new Uint8Array(0) : next.value;
            chunkOffset = 0;
        }
        return chunkOffset < chunk.byteLength;
    };

    const readExactly = async (length) => {
        if (!Number.isSafeInteger(length) || length < 0) {
            throw new Error("Directory preview response contains an invalid length.");
        }
        const output = new Uint8Array(length);
        let outputOffset = 0;
        while (outputOffset < length) {
            if (!await ensureBytes()) {
                throw new Error("Directory preview response ended before all assets were received.");
            }
            const available = chunk.byteLength - chunkOffset;
            const amount = Math.min(available, length - outputOffset);
            output.set(chunk.subarray(chunkOffset, chunkOffset + amount), outputOffset);
            chunkOffset += amount;
            outputOffset += amount;
        }
        return output;
    };

    try {
        const prefix = await readExactly(4);
        const headerLength = new DataView(prefix.buffer, prefix.byteOffset, prefix.byteLength).getUint32(0, false);
        if (headerLength <= 0 || headerLength > MAX_PREVIEW_ASSET_HEADER_BYTES) {
            throw new Error("Directory preview response header is invalid.");
        }

        let header;
        try {
            header = JSON.parse(new TextDecoder().decode(await readExactly(headerLength)));
        } catch (error) {
            if (error instanceof SyntaxError) {
                throw new Error("Directory preview response manifest is invalid.", {cause: error});
            }
            throw error;
        }
        if (Number(header?.generation) !== Number(expectedGeneration) || !Array.isArray(header?.items)) {
            throw new Error("Directory preview generation or manifest is invalid.");
        }

        const seen = new Set();
        for (const item of header.items) {
            const fileId = String(item?.file_id ?? "");
            const assetName = String(item?.asset_name ?? "");
            const request = requestsById.get(fileId);
            const url = assetName === "thumbnail"
                ? request?.thumbnailUrl
                : assetName === "video_preview" ? request?.videoPreviewUrl : null;
            const key = `${fileId}:${assetName}`;
            const size = Number(item?.size);
            if (
                !request
                || !PREVIEW_ASSET_NAMES.has(assetName)
                || seen.has(key)
                || !Number.isSafeInteger(size)
                || size <= 0
                || size > MAX_PREVIEW_ASSET_BYTES
            ) {
                throw new Error("Directory preview response contains an invalid asset descriptor.");
            }

            const bytes = await readExactly(size);
            if (url) {
                await onAsset({
                    key,
                    fileId,
                    assetName,
                    url,
                    contentType: item.content_type || (assetName === "video_preview" ? "video/mp4" : "image/webp"),
                    bytes,
                });
            }
            seen.add(key);
        }

        if (await ensureBytes()) {
            throw new Error("Directory preview response contains trailing data.");
        }
        completed = true;
    } finally {
        if (!completed) {
            try {
                await reader.cancel();
            } catch {
                // The request may already have been aborted by navigation.
            }
        }
        reader.releaseLock();
    }
}
