/**
 * Decide whether the upload tray needs live status polling.
 *
 * A paused batch can be serialized as "queued" while it retains a queue rank,
 * so the explicit paused flag must take precedence over its display status.
 */
const ACTIVE_ITEM_STATUSES = new Set([
    "queued",
    "pending",
    "waiting_for_disk_capacity",
    "waiting_slot",
    "connecting",
    "downloading",
    "processing",
    "waiting_upload",
    "uploading",
]);
const TERMINAL_ITEM_STATUSES = new Set([
    "completed",
    "error",
    "failed",
    "cancelled",
    "skipped",
]);

export function isUploadBatchPollingActive(batch) {
    if (!batch || typeof batch !== "object") return false;

    const status = String(batch.status || "").toLowerCase();
    if (
        batch.paused === true
        || status === "paused"
        || batch.awaitingSelection === true
        || batch.awaiting_selection === true
    ) {
        return false;
    }

    const items = Array.isArray(batch.items) ? batch.items : [];
    if (items.length > 0) {
        const activeItems = items.filter((item) => {
            if (!item || item.dismissed === true) return false;
            return ACTIVE_ITEM_STATUSES.has(String(item.status || "queued").toLowerCase());
        });
        const allItemsTerminal = items.every((item) => (
            !item || item.dismissed === true
            || TERMINAL_ITEM_STATUSES.has(String(item.status || "").toLowerCase())
        ));
        if (allItemsTerminal) return false;
        if (status === "queued") return activeItems.length > 0;
    }

    if (status === "uploading") return true;
    if (status !== "queued") return false;

    const currentJobId = String(batch.currentJobId || batch.current_job_id || "");
    const queuePosition = Number(batch.queuePosition ?? batch.queue_position);
    return Boolean(currentJobId) || (Number.isFinite(queuePosition) && queuePosition > 0);
}

export function hasRunningLocalUploadTransfers(transfers) {
    if (!(transfers instanceof Map)) return false;
    for (const transfer of transfers.values()) {
        const control = transfer?.cancelToken;
        if (control && !control.cancelled && !control.paused) return true;
    }
    return false;
}
