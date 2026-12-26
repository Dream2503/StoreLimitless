import test from "node:test";
import assert from "node:assert/strict";

import {
    hasRunningLocalUploadTransfers,
    isUploadBatchPollingActive,
} from "../src/pages/dashboard/hooks/uploadPolling.js";

test("an empty tray and terminal history are idle", () => {
    assert.equal(isUploadBatchPollingActive(null), false);
    assert.equal(isUploadBatchPollingActive({status: "completed", items: []}), false);
    assert.equal(isUploadBatchPollingActive({status: "error", items: []}), false);
    assert.equal(isUploadBatchPollingActive({status: "cancelled", items: []}), false);
});

test("a paused batch does not poll even when its display status is queued", () => {
    assert.equal(isUploadBatchPollingActive({
        status: "queued",
        paused: true,
        queuePosition: 4,
        items: [{status: "queued"}],
    }), false);
    assert.equal(isUploadBatchPollingActive({
        status: "paused",
        queuePosition: 4,
        items: [{status: "uploading"}],
    }), false);
});

test("a torrent waiting for file selection is not a running transfer", () => {
    assert.equal(isUploadBatchPollingActive({
        status: "queued",
        awaitingSelection: true,
        torrentFiles: [{name: "file.mkv"}],
        items: [],
    }), false);
});

test("queued and uploading transfers continue polling", () => {
    assert.equal(isUploadBatchPollingActive({
        status: "queued",
        items: [{status: "waiting_slot"}],
    }), true);
    assert.equal(isUploadBatchPollingActive({
        status: "queued",
        currentJobId: "job-1",
        items: [],
    }), true);
    assert.equal(isUploadBatchPollingActive({
        status: "uploading",
        items: [{status: "uploading"}],
    }), true);
});

test("a stale queued batch containing only terminal items is idle", () => {
    assert.equal(isUploadBatchPollingActive({
        status: "queued",
        items: [
            {status: "completed"},
            {status: "failed"},
            {status: "cancelled"},
        ],
    }), false);
});

test("only active, unpaused browser transfers keep polling", () => {
    assert.equal(hasRunningLocalUploadTransfers(new Map()), false);
    assert.equal(hasRunningLocalUploadTransfers(new Map([
        ["active", {cancelToken: {cancelled: false, paused: false}}],
    ])), true);
    assert.equal(hasRunningLocalUploadTransfers(new Map([
        ["paused", {cancelToken: {cancelled: false, paused: true}}],
    ])), false);
    assert.equal(hasRunningLocalUploadTransfers(new Map([
        ["cancelled", {cancelToken: {cancelled: true, paused: false}}],
    ])), false);
});
