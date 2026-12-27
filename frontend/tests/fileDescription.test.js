import test from "node:test";
import assert from "node:assert/strict";

import {formatFileDescription} from "../src/pages/dashboard/components/fileDescription.js";

test("formats video descriptions with dimensions and duration", () => {
    assert.equal(formatFileDescription({width: 1920, height: 1080, duration_seconds: 2586.644}), "43m");
});

test("formats document metadata and returns blank for missing descriptions", () => {
    assert.equal(
        formatFileDescription({pages: 12, slides: 4, lines: 1500, average_chars_per_line: 42, format: "pdf"}),
        "12 pages · 4 slides · 1,500 lines · PDF",
    );
    assert.equal(formatFileDescription({width: 1920, height: 1080, format: "jpeg"}), "1920 × 1080 · JPEG");
    for (const value of [null, undefined, "", [], {}, {width: 0, height: 1080}, {duration_seconds: -1}]) {
        assert.equal(formatFileDescription(value), "");
    }
});
