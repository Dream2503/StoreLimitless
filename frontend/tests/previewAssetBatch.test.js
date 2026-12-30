import test from "node:test";
import assert from "node:assert/strict";

import {consumePreviewAssetStream} from "../src/pages/dashboard/hooks/previewAssetBatch.js";

function encodeDirectoryAssets(items, payloads, generation = 4) {
    const header = Buffer.from(JSON.stringify({generation, items}), "utf8");
    const body = Buffer.concat(payloads.map(value => Buffer.from(value)));
    const prefix = Buffer.alloc(4);
    prefix.writeUInt32BE(header.length, 0);
    return new Uint8Array(Buffer.concat([prefix, header, body]));
}

function makeReadableStream(bytes, chunkSizes = [1, 2, 7, 3, 11]) {
    return new ReadableStream({
        start(controller) {
            let offset = 0;
            let index = 0;
            while (offset < bytes.byteLength) {
                const size = chunkSizes[index % chunkSizes.length];
                controller.enqueue(bytes.slice(offset, offset + size));
                offset += size;
                index += 1;
            }
            controller.close();
        },
    });
}

test("streams all directory thumbnails and montages across arbitrary network chunk boundaries", async () => {
    const items = [
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 3},
        {file_id: 17, asset_name: "video_preview", content_type: "video/mp4", size: 4},
        {file_id: 18, asset_name: "thumbnail", content_type: "image/webp", size: 2},
    ];
    const bundle = encodeDirectoryAssets(items, [
        Buffer.from([1, 2, 3]),
        Buffer.from([4, 5, 6, 7]),
        Buffer.from([8, 9]),
    ]);
    const requests = new Map([
        ["17", {fileId: "17", thumbnailUrl: "/17/thumb", videoPreviewUrl: "/17/video"}],
        ["18", {fileId: "18", thumbnailUrl: "/18/thumb", videoPreviewUrl: null}],
    ]);
    const received = [];
    await consumePreviewAssetStream(makeReadableStream(bundle), 4, requests, async (asset) => {
        received.push({
            key: asset.key,
            url: asset.url,
            contentType: asset.contentType,
            bytes: [...asset.bytes],
        });
    });

    assert.deepEqual(received, [
        {key: "17:thumbnail", url: "/17/thumb", contentType: "image/webp", bytes: [1, 2, 3]},
        {key: "17:video_preview", url: "/17/video", contentType: "video/mp4", bytes: [4, 5, 6, 7]},
        {key: "18:thumbnail", url: "/18/thumb", contentType: "image/webp", bytes: [8, 9]},
    ]);
});

test("consumes assets without a matching preview URL without creating an object", async () => {
    const bundle = encodeDirectoryAssets([
        {file_id: 18, asset_name: "video_preview", content_type: "video/mp4", size: 2},
    ], [Buffer.from([4, 5])]);
    const requests = new Map([
        ["18", {fileId: "18", thumbnailUrl: null, videoPreviewUrl: null}],
    ]);
    const received = [];
    await consumePreviewAssetStream(makeReadableStream(bundle), 4, requests, (asset) => received.push(asset));
    assert.deepEqual(received, []);
});

test("rejects duplicate descriptors and wrong generations", async () => {
    const requests = new Map([
        ["17", {fileId: "17", thumbnailUrl: "/17/thumb", videoPreviewUrl: null}],
    ]);
    const duplicate = encodeDirectoryAssets([
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 1},
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 1},
    ], [Buffer.from([1]), Buffer.from([2])]);
    await assert.rejects(
        consumePreviewAssetStream(makeReadableStream(duplicate), 4, requests, () => {}),
        /invalid asset descriptor/,
    );

    const wrongGeneration = encodeDirectoryAssets([], [], 5);
    await assert.rejects(
        consumePreviewAssetStream(makeReadableStream(wrongGeneration), 4, requests, () => {}),
        /generation or manifest is invalid/,
    );
});

test("rejects truncated and trailing directory asset payloads", async () => {
    const descriptor = [{file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 3}];
    const truncated = encodeDirectoryAssets(descriptor, [Buffer.from([1, 2])]);
    await assert.rejects(
        consumePreviewAssetStream(makeReadableStream(truncated), 4, new Map([
            ["17", {fileId: "17", thumbnailUrl: "/17/thumb", videoPreviewUrl: null}],
        ]), () => {}),
        /ended before all assets/,
    );

    const valid = encodeDirectoryAssets(descriptor, [Buffer.from([1, 2, 3])]);
    const trailing = new Uint8Array([...valid, 99]);
    await assert.rejects(
        consumePreviewAssetStream(makeReadableStream(trailing), 4, new Map([
            ["17", {fileId: "17", thumbnailUrl: "/17/thumb", videoPreviewUrl: null}],
        ]), () => {}),
        /trailing data/,
    );
});
