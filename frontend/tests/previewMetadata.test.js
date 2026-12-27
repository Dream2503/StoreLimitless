import test from "node:test";
import assert from "node:assert/strict";

import {mergePreviewDescription, storedDuration, storedLineCount, storedAverageCharsPerLine} from "../src/pages/dashboard/components/previewMetadata.js";
import {getVideoAspectRatio} from "../src/pages/dashboard/components/videoLayout.js";

test("uses the stored file description when no directory preview record exists", () => {
    const description = {lines: 120, average_chars_per_line: 68};
    const merged = mergePreviewDescription(null, description);

    assert.equal(storedLineCount(merged), 120);
    assert.equal(storedAverageCharsPerLine(merged), 68);
});

test("fills missing preview skeleton hints from the stored file description", () => {
    const merged = mergePreviewDescription(
        {metadata: {lines: 120}},
        {lines: 120, average_chars_per_line: 68},
    );

    assert.equal(storedLineCount(merged), 120);
    assert.equal(storedAverageCharsPerLine(merged), 68);
});

test("uses stored video dimensions and duration until archive or stream metadata is available", () => {
    const merged = mergePreviewDescription(
        null,
        {width: 1920, height: 1080, duration_seconds: 2586.6},
    );

    assert.equal(getVideoAspectRatio(merged), 16 / 9);
    assert.equal(storedDuration(merged)?.seconds, 2586.6);
});

test("archive preview metadata takes priority over stored description values", () => {
    const merged = mergePreviewDescription(
        {metadata: {lines: 121, average_chars_per_line: 72}, video_metadata: {width: 1280, height: 720}},
        {lines: 120, average_chars_per_line: 68, width: 1920, height: 1080, duration_seconds: 2586.6},
    );

    assert.equal(storedLineCount(merged), 121);
    assert.equal(storedAverageCharsPerLine(merged), 72);
    assert.equal(getVideoAspectRatio(merged), 16 / 9);
    assert.equal(storedDuration(merged)?.seconds, 2586.6);
});
