import test from "node:test";
import assert from "node:assert/strict";

import {
    parsePreviewAssetBatch,
    selectPreviewAssetBatch,
} from "../src/pages/dashboard/hooks/previewAssetBatch.js";

function encodeBatch(items, payloads, generation = 4) {
    const header = Buffer.from(JSON.stringify({generation, items}), "utf8");
    const body = Buffer.concat([Buffer.from(payloads.flatMap(value => [...value]))]);
    const prefix = Buffer.alloc(4);
    prefix.writeUInt32BE(header.length, 0);
    return Buffer.concat([prefix, header, body]);
}

test("selects at most 16 files and puts hovered files first", () => {
    const queue = new Map();
    for (let id = 1; id <= 20; id += 1) {
        queue.set(String(id), {
            fileId: String(id),
            thumbnailUrl: `https://api.test/thumbnail/${id}`,
            videoPreviewUrl: `https://api.test/video/${id}`,
        });
    }
    const batch = selectPreviewAssetBatch(queue, new Set(["19"]), 16);
    assert.equal(batch.length, 16);
    assert.equal(batch[0].fileId, "19");
    assert.deepEqual(batch.slice(1).map(item => item.fileId), [
        "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15",
    ]);
});

test("parses thumbnail and video montage assets from one file batch response", () => {
    const items = [
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 3},
        {file_id: 17, asset_name: "video_preview", content_type: "video/mp4", size: 4},
    ];
    const buffer = encodeBatch(items, [Buffer.from([1, 2, 3]), Buffer.from([4, 5, 6, 7])]);
    const requests = new Map([["17", {
        fileId: "17",
        thumbnailUrl: "https://api.test/thumbnail/17",
        videoPreviewUrl: "https://api.test/video/17",
    }]]);
    const parsed = parsePreviewAssetBatch(buffer, 4, requests);
    assert.deepEqual(parsed.map(item => item.assetName), ["thumbnail", "video_preview"]);
    assert.deepEqual([...parsed[0].bytes], [1, 2, 3]);
    assert.deepEqual([...parsed[1].bytes], [4, 5, 6, 7]);
    assert.equal(parsed[1].contentType, "video/mp4");
    assert.equal(parsed[1].url, "https://api.test/video/17");
});

test("rejects video assets that were not declared by the directory metadata stream", () => {
    const items = [
        {file_id: 17, asset_name: "video_preview", content_type: "video/mp4", size: 1},
    ];
    const buffer = encodeBatch(items, [Buffer.from([1])]);
    const requests = new Map([["17", {
        fileId: "17",
        thumbnailUrl: "https://api.test/thumbnail/17",
        videoPreviewUrl: null,
    }]]);
    assert.throws(() => parsePreviewAssetBatch(buffer, 4, requests), /invalid entry/);
});

test("rejects duplicate entries for the same file and asset type", () => {
    const items = [
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 1},
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 1},
    ];
    const buffer = encodeBatch(items, [Buffer.from([1]), Buffer.from([2])]);
    const requests = new Map([["17", {
        fileId: "17",
        thumbnailUrl: "https://api.test/thumbnail/17",
        videoPreviewUrl: null,
    }]]);
    assert.throws(() => parsePreviewAssetBatch(buffer, 4, requests), /invalid entry/);
});

test("keeps valid sibling assets when one descriptor has no matching URL", () => {
    const items = [
        {file_id: 17, asset_name: "thumbnail", content_type: "image/webp", size: 2},
        {file_id: 18, asset_name: "video_preview", content_type: "video/mp4", size: 3},
    ];
    const buffer = encodeBatch(items, [Buffer.from([1, 2]), Buffer.from([3, 4, 5])]);
    const requests = new Map([
        ["17", {fileId: "17", thumbnailUrl: "https://api.test/thumbnail/17", videoPreviewUrl: null}],
        ["18", {fileId: "18", thumbnailUrl: null, videoPreviewUrl: null}],
    ]);
    const parsed = parsePreviewAssetBatch(buffer, 4, requests);
    assert.equal(parsed.length, 1);
    assert.equal(parsed[0].key, "17:thumbnail");
    assert.deepEqual([...parsed[0].bytes], [1, 2]);
});
