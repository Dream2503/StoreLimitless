import {useEffect, useRef, useState} from "react";
import {API_URL} from "../constants.js";
import {endAuthSession, getToken} from "../utils.js";
import {hasRunningLocalUploadTransfers, isUploadBatchPollingActive} from "./uploadPolling.js";

const ACTIVE_POLL_INTERVAL_MS = 500;
const MAX_FAILURE_POLL_INTERVAL_MS = 30000;


function applyUploadTrayDelta(previous, delta) {
    if (!delta || typeof delta !== "object") return null;
    if (delta.full === true) {
        if (!Array.isArray(delta.batches) || !delta.queue_snapshot || typeof delta.queue_snapshot !== "object") return null;
        return {revision:Number(delta.revision)||0,batches:delta.batches,queueSnapshot:delta.queue_snapshot};
    }
    if (!previous || Number(delta.base_revision) !== previous.revision) return null;
    const byId = new Map(previous.batches.map((batch) => [String(batch.batch_id), batch]));
    for (const id of delta.deleted_batch_ids || []) byId.delete(String(id));
    for (const change of delta.batches || []) {
        const id = String(change?.batch_id || "");
        const existing = byId.get(id);
        if (!existing) return null;
        const length = Number(change.items_length);
        if (!Number.isInteger(length) || length < 0) return null;
        const items = [...(existing.items || [])];
        if (length < items.length) items.length = length;
        for (const update of change.items_upsert || []) {
            const index = Number(update.index);
            if (!Number.isInteger(index) || index < 0 || index >= length) return null;
            const item = update.new ? {} : {...(items[index] || {})};
            for (const key of update.deleted_fields || []) delete item[key];
            Object.assign(item, update.fields || {});
            items[index] = item;
        }
        if (items.length !== length) return null;
        const batch = {...existing};
        for (const key of change.deleted_metadata_fields || []) delete batch[key];
        Object.assign(batch, change.metadata || {});
        batch.items = items;
        byId.set(id, batch);
    }
    const queueSnapshot = {...previous.queueSnapshot};
    for (const key of delta.deleted_queue_fields || []) delete queueSnapshot[key];
    const q = delta.queue_snapshot || {};
    for (const id of q.deleted_task_ids || []) queueSnapshot.tasks = (queueSnapshot.tasks || []).filter(x => String(x.task_id) !== String(id));
    if (Array.isArray(q.tasks_upsert) && q.tasks_upsert.length) {
        const map = new Map((queueSnapshot.tasks || []).map(x => [String(x.task_id), x]));
        for (const item of q.tasks_upsert) map.set(String(item.task_id), item);
        queueSnapshot.tasks = [...map.values()];
    }
    for (const id of q.deleted_parent_job_ids || []) queueSnapshot.parent_jobs = (queueSnapshot.parent_jobs || []).filter(x => String(x.job_id) !== String(id));
    if (Array.isArray(q.parent_jobs_upsert) && q.parent_jobs_upsert.length) {
        const map = new Map((queueSnapshot.parent_jobs || []).map(x => [String(x.job_id), x]));
        for (const item of q.parent_jobs_upsert) map.set(String(item.job_id), item);
        queueSnapshot.parent_jobs = [...map.values()];
    }
    const {
        tasks_upsert: _tasksUpsert,
        deleted_task_ids: _deletedTaskIds,
        parent_jobs_upsert: _parentJobsUpsert,
        deleted_parent_job_ids: _deletedParentJobIds,
        ...fields
    } = q;
    Object.assign(queueSnapshot, fields);
    return {revision:Number(delta.revision)||previous.revision,
        batches:[...byId.values()].sort((x,y)=>(Number(y.created_at)||0)-(Number(x.created_at)||0)), queueSnapshot};
}
function shallowRecordEqual(left, right) {
    if (left === right) return true;
    if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
    const leftKeys = Object.keys(left);
    const rightKeys = Object.keys(right);
    return leftKeys.length === rightKeys.length
        && leftKeys.every((key) => Object.prototype.hasOwnProperty.call(right, key) && left[key] === right[key]);
}

function sameUploadJob(left, right) {
    if (!left || !right) return false;
    const {
        items: leftItems = [], managerParent: leftParent, directories: leftDirectories = [],
        torrentFiles: leftTorrents = [], fileCounts: leftCounts = {}, ...leftFields
    } = left;
    const {
        items: rightItems = [], managerParent: rightParent, directories: rightDirectories = [],
        torrentFiles: rightTorrents = [], fileCounts: rightCounts = {}, ...rightFields
    } = right;
    if (!shallowRecordEqual(leftFields, rightFields) || leftItems.length !== rightItems.length
        || leftDirectories.length !== rightDirectories.length
        || !leftDirectories.every((value, index) => value === rightDirectories[index])
        || leftTorrents.length !== rightTorrents.length
        || !leftTorrents.every((value, index) => shallowRecordEqual(value, rightTorrents[index]))
        || !shallowRecordEqual(leftCounts, rightCounts)) return false;
    if (Boolean(leftParent) !== Boolean(rightParent)) return false;
    if (leftParent && rightParent) {
        const parentFields = (parent) => ({
            job_id: parent.job_id, source_type: parent.source_type, name: parent.name,
            destination_directory: parent.destination_directory, status: parent.status,
            total_tasks: parent.total_tasks, completed_tasks: parent.completed_tasks,
            failed_tasks: parent.failed_tasks, cancelled_tasks: parent.cancelled_tasks,
            skipped_tasks: parent.skipped_tasks, progress_bytes: parent.progress_bytes,
            progress_total: parent.progress_total, progress_percent: parent.progress_percent,
        });
        if (!shallowRecordEqual(parentFields(leftParent), parentFields(rightParent))) return false;
        const leftIds = leftParent.task_ids || [];
        const rightIds = rightParent.task_ids || [];
        if (leftIds.length !== rightIds.length || !leftIds.every((id, index) => id === rightIds[index])) return false;
    }
    return leftItems.every((item, index) => shallowRecordEqual(item, rightItems[index]));
}

function mergeUploadJobs(previous, next) {
    const previousById = new Map(previous.map((job) => [job.jobId, job]));
    const merged = next.map((job) => {
        const existing = previousById.get(job.jobId);
        return existing && sameUploadJob(existing, job) ? existing : job;
    });
    return merged.length === previous.length && merged.every((job, index) => job === previous[index])
        ? previous
        : merged;
}

/** Polls account-scoped batch tasks and retains terminal results until the user dismisses them. */
export default function useUploadJobs(refreshDirectory, enabled = true) {
    const [uploadJobs, setUploadJobs] = useState([]);
    const [connectionUnavailable, setConnectionUnavailable] = useState(false);
    const [, refreshNetworkState] = useState(0);
    const [metricClock, setMetricClock] = useState(() => Date.now());

    useEffect(() => {
        const cancelActiveTransfersForBackendSwitch = async () => {
            // Stop browser-owned queues first. This page remains on the current API
            // origin until cancellation finishes, so requests reach their owning backend.
            window.__storeLimitlessBackendSwitching = true;
            const transfers = window.__storeLimitlessUploadTransfers;
            if (transfers instanceof Map) {
                for (const transfer of transfers.values()) {
                    const control = transfer?.cancelToken;
                    if (!control) continue;
                    control.cancelled = true;
                    control.paused = false;
                    const waiters = Array.isArray(control.pauseWaiters) ? control.pauseWaiters.splice(0) : [];
                    waiters.forEach((resolve) => resolve());
                    for (const xhr of transfer.xhrs || []) {
                        try { xhr.abort(); } catch { /* An already-finished request needs no action. */ }
                    }
                }
            }

            // Batch creation already in flight checks the switching flag after the
            // server creates its record and cancels that record before returning.
            const pendingCreations = window.__storeLimitlessPendingUploadBatchCreations;
            while (pendingCreations instanceof Set && pendingCreations.size) {
                await Promise.allSettled(Array.from(pendingCreations));
            }

            const token = getToken();
            if (!token) throw new Error("Your session expired before active transfers could be cancelled.");
            const response = await fetch(API_URL + "/auth/upload-batches/full", {
                headers: {Authorization: "Bearer " + token},
                cache: "no-store",
            });
            const payload = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw new Error(payload.detail || "Could not inspect active transfers (HTTP " + response.status + ").");
            }

            const activeBatches = (Array.isArray(payload.batches) ? payload.batches : [])
                .filter((batch) => ["queued", "uploading", "paused"].includes(String(batch.status || "").toLowerCase()));
            const results = await Promise.allSettled(activeBatches.map(async (batch) => {
                const batchId = String(batch.batch_id || "");
                if (!batchId) return;
                const result = await fetch(API_URL + "/auth/upload-batches/" + encodeURIComponent(batchId) + "/cancel", {
                    method: "POST",
                    headers: {Authorization: "Bearer " + token},
                    cache: "no-store",
                });
                const data = await result.json().catch(() => ({}));
                if (!result.ok) {
                    throw new Error(data.detail || "Could not cancel transfer " + batchId + " (HTTP " + result.status + ").");
                }
            }));
            const failed = results.find((result) => result.status === "rejected");
            if (failed) throw failed.reason instanceof Error ? failed.reason : new Error(String(failed.reason));
            return {cancelled: activeBatches.length};
        };

        window.__storeLimitlessCancelActiveTransfersForBackendSwitch = cancelActiveTransfersForBackendSwitch;
        return () => {
            if (window.__storeLimitlessCancelActiveTransfersForBackendSwitch === cancelActiveTransfersForBackendSwitch) {
                delete window.__storeLimitlessCancelActiveTransfersForBackendSwitch;
            }
        };
    }, []);
    useEffect(() => {
        if (!enabled || !connectionUnavailable) return undefined;
        const tick = () => setMetricClock(Date.now());
        tick();
        const interval = window.setInterval(tick, 1000);
        return () => window.clearInterval(interval);
    }, [enabled, connectionUnavailable]);
    const refreshedTerminalIds = useRef(new Set());
    const hasActiveUploads = useRef(false);
    const refreshDirectoryRef = useRef(refreshDirectory);
    refreshDirectoryRef.current = refreshDirectory;

    useEffect(() => {
        // Dashboard pages remain mounted in the background so their upload workers
        // survive navigation. Only the visible dashboard or standalone tray should
        // own the shared batch poller; otherwise both pages poll the same account.
        if (!enabled) return undefined;

        let cancelled = false;
        let polling = false;
        let pollAgain = false;
        let pollTimer = null;
        // Android keeps the WebView's selected File handles alive while its user-
        // initiated transfer job / foreground service is active. begin/finish are
        // idempotent native state transitions, not per-file reference counts.
        let nativeTransferActive = false;
        let nativeTransferStateKnown = false;
        const syncNativeTransferState = (active) => {
            const bridge = window.AndroidTransfers;
            if (!bridge) return;
            const next = Boolean(active);
            if (next === nativeTransferActive && nativeTransferStateKnown) return;
            try {
                if (next) bridge.beginTransfer();
                else bridge.finishTransfer();
                nativeTransferActive = next;
                nativeTransferStateKnown = true;
            } catch (error) {
                nativeTransferStateKnown = false;
                console.warn("Could not update Android transfer lifecycle:", error);
            }
        };

        // Keep active polling at no more than two requests per second, even when
        // focus/online/optimistic events request an immediate refresh.
        let nextPollAllowedAt = 0;
        let pollFailures = 0;
        let traySnapshot = null;
        let forceFullSnapshot = true;
        const deferFailedPoll = (error) => {
            pollFailures += 1;
            setConnectionUnavailable(true);
            const delay = Math.min(MAX_FAILURE_POLL_INTERVAL_MS, 1000 * 2 ** Math.min(pollFailures, 5));
            nextPollAllowedAt = Math.max(nextPollAllowedAt, Date.now() + delay);
            // Preserve the last server snapshot; a connection failure does not
            // establish that a transfer stopped or was cancelled.
            if (pollFailures === 1) console.warn("Upload status connection interrupted; retrying:", error);
        };

        const handleOptimisticBatch = (event) => {
            const batch = event.detail;
            if (!batch?.jobId) return;
            const optimistic = {
                ...batch,
                jobId: String(batch.jobId),
                status: batch.localFailure ? "error" : "queued",
                message: batch.localFailure ? String(batch.message || "Could not register file") : "Preparing upload",
                paused: false,
                progress: 0,
                transfer: 0,
                total: 0,
                downloadTransfer: 0,
                downloadTotal: 0,
                downloadActive: !batch.localFailure && batch.kind === "link",
                uploadTransfer: 0,
                uploadTotal: 0,
                downloadSpeed: 0,
                uploadSpeed: 0,
                createdAt: Date.now(),
            };
            setUploadJobs((current) => current.some((job) => job.jobId === optimistic.jobId)
                ? current
                : [optimistic, ...current]);
            hasActiveUploads.current = true;
            syncNativeTransferState(true);
            scheduleNextPoll(true);
        };

        const scheduleNextPoll = (immediate = false) => {
            if (cancelled) return;
            if (pollTimer !== null) {
                window.clearTimeout(pollTimer);
                pollTimer = null;
            }

            // An empty account snapshot is a terminal polling state: make the
            // initial request once, then wait for a local batch-created event or
            // an explicit page reload before checking again. This deliberately
            // avoids discovering uploads started on another device in real time.
            // Failed requests still retry with backoff so transient API errors do
            // not get mistaken for an empty queue.
            if (!hasActiveUploads.current && pollFailures === 0) return;
            if (document.visibilityState !== "visible" && !hasActiveUploads.current && pollFailures === 0) return;

            const requestedDelay = immediate
                ? 0
                : hasActiveUploads.current
                    ? ACTIVE_POLL_INTERVAL_MS
                    : Math.min(MAX_FAILURE_POLL_INTERVAL_MS, 1000 * 2 ** Math.min(pollFailures, 5));
            const minimumWait = Math.max(0, nextPollAllowedAt - Date.now());
            pollTimer = window.setTimeout(refreshUploadBatches, Math.max(requestedDelay, minimumWait));
        };

        const authenticatedFetch = async (url, options = {}) => {
            const token = getToken();
            if (!token) return null;

            // A stalled gateway/proxy response must not leave the single-flight
            // polling guard locked forever. This is only the status request, not
            // the underlying upload, so aborting it never cancels the transfer.
            const controller = new AbortController();
            const timeoutId = window.setTimeout(() => controller.abort(), 10000);
            try {
                return await fetch(url, {
                    ...options,
                    headers: {...(options.headers || {}), Authorization: `Bearer ${token}`},
                    signal: controller.signal,
                    cache: "no-store",
                });
            } finally {
                window.clearTimeout(timeoutId);
            }
        };

        const requestImmediateRefresh = () => {
            if (cancelled || (!hasActiveUploads.current && pollFailures === 0)) return;
            if (polling) {
                pollAgain = true;
                return;
            }
            scheduleNextPoll(true);
        };

        const handleVisibilityChange = () => {
            if (document.visibilityState === "visible") {
                requestImmediateRefresh();
            } else if (!hasActiveUploads.current && pollTimer !== null) {
                window.clearTimeout(pollTimer);
                pollTimer = null;
            }
        };

        const handleUploadBatchStateChanged = () => {
            hasActiveUploads.current = true;
            requestImmediateRefresh();
        };

        const refreshUploadBatches = async () => {
            if (cancelled) return;
            if (polling) {
                pollAgain = true;
                return;
            }
            polling = true;
            nextPollAllowedAt = Date.now() + ACTIVE_POLL_INTERVAL_MS;
            try {
                const requestedToken = getToken();
                const pollUrl = !forceFullSnapshot && traySnapshot
                    ? `${API_URL}/auth/upload-batches?since=${encodeURIComponent(traySnapshot.revision)}`
                    : `${API_URL}/auth/upload-batches/full`;
                const response = await authenticatedFetch(pollUrl);
                if (cancelled || requestedToken !== getToken()) return;
                if (!response) {
                    traySnapshot = null;
                    forceFullSnapshot = true;
                    hasActiveUploads.current = false;
                    syncNativeTransferState(false);
                    traySnapshot = null;
                    if (!cancelled) setUploadJobs([]);
                    return;
                }
                if (response.status === 401) {
                    traySnapshot = null;
                    forceFullSnapshot = true;
                    // Drop an expired/revoked token so the dashboard stops polling
                    // with credentials the API has already rejected.
                    traySnapshot = null;
                    if (requestedToken) endAuthSession(requestedToken);
                    hasActiveUploads.current = false;
                    syncNativeTransferState(false);
                    if (!cancelled) setUploadJobs([]);
                    return;
                }
                if (response.status === 403) {
                    traySnapshot = null;
                    forceFullSnapshot = true;
                    traySnapshot = null;
                    hasActiveUploads.current = false;
                    syncNativeTransferState(false);
                    if (!cancelled) setUploadJobs([]);
                    return;
                }
                if (!response.ok) {
                    if (response.status === 404 && traySnapshot) {
                        traySnapshot = null;
                        forceFullSnapshot = true;
                        scheduleNextPoll(true);
                    } else {
                        deferFailedPoll(`HTTP ${response.status}`);
                    }
                    return;
                }
                const payload = await response.json();
                const nextSnapshot = applyUploadTrayDelta(forceFullSnapshot ? null : traySnapshot, payload);
                if (!nextSnapshot) {
                    // A missed/out-of-order delta must never corrupt local queue state.
                    traySnapshot = null;
                    throw new Error("Upload tray revision mismatch; requesting a full snapshot");
                }
                const changedBatchIds = new Set((payload.batches || []).map((batch) => String(batch.batch_id)));
                const deletedBatchIds = new Set(payload.deleted_batch_ids || []);
                traySnapshot = nextSnapshot;
                forceFullSnapshot = false;
                const completeBatches = nextSnapshot.batches;
                const queueSnapshot = nextSnapshot.queueSnapshot && typeof nextSnapshot.queueSnapshot === "object"
                    ? nextSnapshot.queueSnapshot : {active_tasks: [], waiting_tasks: [], tasks: [], parent_jobs: []};
                const batchesPayload = payload.full ? completeBatches
                    : completeBatches.filter((batch) => changedBatchIds.has(String(batch.batch_id)));
                const managerTasks = Array.isArray(queueSnapshot.tasks) ? queueSnapshot.tasks : [];
                const managerParents = Array.isArray(queueSnapshot.parent_jobs) ? queueSnapshot.parent_jobs : [];
                const taskById = new Map(managerTasks.map((task) => [String(task.task_id), task]));
                const parentById = new Map(managerParents.map((parent) => [String(parent.job_id), parent]));
                pollFailures = 0;
                setConnectionUnavailable(false);

                // One authenticated request returns the entire queue. Publish the same
                // snapshot to the browser upload worker so it never polls each child job.
                window.__storeLimitlessUploadBatchesSnapshot = completeBatches;
                window.__storeLimitlessUploadQueueSnapshot = queueSnapshot;
                window.__storeLimitlessUploadSnapshotAt = Date.now();
                window.dispatchEvent(new CustomEvent("storelimitless:upload-batches-snapshot", {
                    detail: completeBatches,
                }));

                const batches = batchesPayload.map((batch) => {
                    const status = ["queued", "uploading", "paused", "completed", "error", "cancelled"].includes(batch.status) ? batch.status : "queued";
                    const totalItems = Math.max(0, Number(batch.total_items) || 0);
                    const parentId = String(batch.current_job_id || batch.batch_id);
                    const managerParent = parentById.get(parentId) || parentById.get(String(batch.batch_id)) || null;
                    const managerChildren = managerParent
                        ? managerParent.task_ids.map((id) => taskById.get(String(id))).filter(Boolean)
                        : managerTasks.filter((task) => {
                            const metadata = task.metadata && typeof task.metadata === "object" ? task.metadata : {};
                            return String(metadata.batch_id || "") === String(batch.batch_id)
                                || String(task.parent_source_job_id || "") === String(batch.batch_id);
                        });
                    const childByIndex = new Map();
                    for (const task of managerChildren) {
                        const metadata = task.metadata && typeof task.metadata === "object" ? task.metadata : {};
                        const index = metadata.batch_item_index ?? metadata.file_index;
                        if (index != null) childByIndex.set(Number(index), task);
                    }
                    const managerItems = (Array.isArray(batch.items) ? batch.items : []).map((sourceItem, index) => {
                        const sourceIndex = Number(sourceItem?.file_index ?? index);
                        const task = childByIndex.get(sourceIndex)
                            || managerChildren.find((candidate) => String(candidate.original_filename || "") === String(sourceItem?.name || ""));
                        if (!task) return sourceItem;
                        const state = String(task.status || "pending");
                        const mappedStatus = ({pending:"queued", waiting_for_disk_capacity:"queued", admitted:"connecting", downloading:"downloading", processing:"downloading", uploading:"uploading", completed:"completed", failed:"error", cancelled:"cancelled", skipped:"skipped"})[state] || sourceItem?.status || "queued";
                        const managerHasProgress = Number(task.progress_total) > 0;
                        return {...sourceItem, status:mappedStatus, queue_position:Number(task.queue_position)>0?Number(task.queue_position):null,
                            progress:state==="completed"?100:managerHasProgress?Number(task.progress_percent || 0):Number(sourceItem?.progress || 0),
                            transfer:managerHasProgress?Number(task.progress_bytes || 0):Number(sourceItem?.transfer || 0),
                            total:managerHasProgress?Number(task.progress_total || 0):Number(sourceItem?.total || sourceItem?.size || 0),
                            message:String(task.error || (managerHasProgress ? task.message : "") || sourceItem?.message || mappedStatus),
                            error:String(task.error || ""), source_type:String(task.source_type || managerParent?.source_type || batch.ingestion_type || "unknown"),
                            task_id:String(task.task_id)};
                    });
                    const normalized = {
                        jobId: String(batch.batch_id),
                        queuePosition: batch.queue_position == null ? null : Number(batch.queue_position),
                        awaitingSelection: batch.awaiting_selection === true,
                        transferStage: String(batch.transfer_stage || ""),
                        paused: Boolean(batch.paused) || status === "paused",
                        name: String(batch.name || "Upload task"),
                        kind: String(batch.kind || "file"),
                        directory: String(batch.directory || "/home"),
                        directories: Array.isArray(batch.directories) && batch.directories.length
                            ? [...new Set(batch.directories.map((value) => String(value || "").trim()).filter(Boolean))]
                            : [String(batch.directory || "/home")],
                        items: managerItems,
                        managerParent,
                        sourceType: String(managerParent?.source_type || managerChildren[0]?.source_type || batch.ingestion_type || batch.kind || "unknown"),
                        managerProgressPercent: Math.max(0, Math.min(100, Number(managerParent?.progress_percent) || 0)),
                        managerProgressBytes: Math.max(0, Number(managerParent?.progress_bytes) || 0),
                        managerProgressTotal: Math.max(0, Number(managerParent?.progress_total) || 0),
                        managerActiveTaskCount: managerChildren.filter((task) => ["admitted", "downloading", "processing", "uploading"].includes(String(task.status))).length,
                        managerWaitingTaskCount: managerChildren.filter((task) => ["pending", "waiting_for_disk_capacity"].includes(String(task.status))).length,
                        torrentFiles: Array.isArray(batch.torrent_files) ? batch.torrent_files : [],
                        totalItems,
                        completedItems: Math.max(0, Number(batch.completed_items) || 0),
                        currentIndex: Math.max(0, Number(batch.current_index) || 0),
                        currentName: String(batch.current_name || ""),
                        currentJobId: String(batch.current_job_id || ""),
                        status,
                        progress: status === "completed" ? 100 : Math.max(0, Math.min(99, Number(batch.progress) || 0)),
                        transfer: Math.max(0, Number(batch.transfer) || 0),
                        total: Math.max(0, Number(batch.total) || 0),
                        uploadTransfer: Math.max(0, Number(batch.upload_transfer ?? batch.transfer) || 0),
                        uploadTotal: Math.max(0, Number(batch.upload_total ?? batch.total) || 0),
                        downloadTransfer: Math.max(0, Number(batch.download_transfer) || 0),
                        downloadTotal: Math.max(0, Number(batch.download_total) || 0),
                        downloadActive: Boolean(batch.download_active),
                        downloadSpeed: Math.max(0, Number(batch.download_speed) || 0),
                        uploadSpeed: Math.max(0, Number(batch.upload_speed) || 0),
                        downloadEta: batch.download_eta == null ? null : Math.max(0, Number(batch.download_eta) || 0),
                        uploadEta: batch.upload_eta == null ? null : Math.max(0, Number(batch.upload_eta) || 0),
                        ingestionType: String(batch.ingestion_type || ""),
                        fileCounts: batch.file_counts && typeof batch.file_counts === "object" ? batch.file_counts : {},
                        lastUpdatedAt: Math.max(0, Number(batch.last_updated_at) || 0),
                        metricReceivedAt: Date.now(),
                        message: String(batch.message || status),
                        createdAt: Number(batch.created_at) || 0,
                    };

                    // The backend list endpoint already merges process-local state child progress
                    // and torrent item state into this batch. No per-child HTTP reads.
                    return normalized;
                });
                // Keep terminal tasks visible until the user explicitly removes
                // one with its row action or clears terminal history from the tray.
                const visibleBatches = batches;

                // Poll only while a batch exists. Once the queue becomes empty,
                // the next check happens on reload or when this browser creates a batch.
                // Work started on another device is intentionally discovered on reload,
                // not by background idle polling.
                // nextSnapshot already contains the complete server state after applying
                // this delta. React state captured by this effect can be stale and must
                // not decide whether background polling remains active.
                const allVisibleBatches = completeBatches;
                const activeBatches = allVisibleBatches.filter(isUploadBatchPollingActive);
                hasActiveUploads.current = activeBatches.length > 0
                    || hasRunningLocalUploadTransfers(window.__storeLimitlessUploadTransfers);
                const bridge = window.AndroidTransfers;
                if (bridge && hasActiveUploads.current) {
                    const activeBatch = activeBatches[0];
                    const overallProgress = Math.round(activeBatches.reduce((sum, batch) => sum + (batch.progress || 0), 0) / activeBatches.length);
                    const phase = activeBatch.downloadActive ? "Downloading" : activeBatch.kind === "link" ? "Importing" : "Uploading";
                    const taskName = activeBatch.currentName || activeBatch.name || "Your files";
                    const queueText = activeBatches.length > 1 ? `${activeBatches.length} transfers active` : `${activeBatch.completedItems || 0}/${activeBatch.totalItems || 1} files`;
                    try {
                        bridge.updateTransferProgress(`${phase}: ${taskName}`, `${queueText} • ${overallProgress}% complete`, overallProgress, activeBatches.every((batch) => !batch.total));
                    } catch (error) {
                        console.warn("Could not update Android transfer notification:", error);
                    }
                } else if (bridge && nativeTransferActive && !allVisibleBatches.some((batch) => batch.status === "paused")) {
                    const completed = allVisibleBatches.filter((batch) => batch.status === "completed").length;
                    const failed = allVisibleBatches.filter((batch) => batch.status === "error").length;
                    const cancelledCount = allVisibleBatches.filter((batch) => batch.status === "cancelled").length;
                    try {
                        bridge.notifyTransferFinished(completed, failed, cancelledCount);
                    } catch (error) {
                        console.warn("Could not show Android transfer result notification:", error);
                    }
                }
                syncNativeTransferState(hasActiveUploads.current);

                // Mirror pause/resume/cancel requests made from another signed-in device.
                const batchById = new Map(allVisibleBatches.map((batch) => [batch.jobId, batch]));
                for (const [batchId, transfer] of window.__storeLimitlessUploadTransfers?.entries?.() || []) {
                    const serverBatch = batchById.get(batchId);
                    if (serverBatch === undefined) {
                        // A poll issued before registration can return an older
                        // snapshot. Never cancel a newly accepted local job.
                        continue;
                    }
                    if (serverBatch.status === "cancelled" || serverBatch.status === "error") {
                        transfer.cancelToken.cancelled = true;
                        transfer.cancelToken.paused = false;
                        const waiters = transfer.cancelToken.pauseWaiters?.splice?.(0) || [];
                        waiters.forEach((resolve) => resolve());
                        for (const xhr of transfer.xhrs || []) xhr.abort();
                    } else if (serverBatch.status === "paused" && !transfer.cancelToken.paused) {
                        transfer.cancelToken.paused = true;
                        // Abort only in-flight chunks. Their offsets are retried after resume;
                        // completed chunks stay committed on the server.
                        for (const xhr of transfer.xhrs || []) xhr.abort();
                    } else if (serverBatch.status !== "paused" && transfer.cancelToken.paused) {
                        transfer.cancelToken.paused = false;
                        const waiters = transfer.cancelToken.pauseWaiters?.splice?.(0) || [];
                        waiters.forEach((resolve) => resolve());
                    }
                }

                if (!cancelled) setUploadJobs((previous) => {
                    const byId = payload.full
                        ? new Map(previous.filter((job) => job.localFailure).map((job) => [job.jobId, job]))
                        : new Map(previous.map((job) => [job.jobId, job]));
                    for (const id of deletedBatchIds) byId.delete(String(id));
                    for (const job of visibleBatches) byId.set(job.jobId, job);
                    const next = [...byId.values()].sort((a, b) => (Number(b.createdAt) || 0) - (Number(a.createdAt) || 0));
                    return mergeUploadJobs(previous, next);
                });

                // Refresh destination directories after terminal states. Successful browser-file
                // batches were auto-dismissed above; failed/cancelled tasks and link-import
                // history remain visible until the user dismisses them.
                for (const batch of visibleBatches) {
                    if (!["completed", "error", "cancelled"].includes(batch.status) || refreshedTerminalIds.current.has(batch.jobId)) continue;
                    refreshedTerminalIds.current.add(batch.jobId);
                    for (const directory of (batch.directories?.length ? batch.directories : [batch.directory || "/home"])) {
                        try {
                            await refreshDirectoryRef.current(directory);
                        } catch (error) {
                            console.error(`Failed to refresh ${directory} after an upload task finished:`, error);
                        }
                    }
                }
            } catch (error) {
                if (!cancelled) {
                    if (String(error?.message || "").includes("revision mismatch")) {
                        traySnapshot = null;
                        forceFullSnapshot = true;
                        scheduleNextPoll(true);
                    } else {
                        deferFailedPoll(error);
                    }
                }
            } finally {
                polling = false;
                if (pollAgain) {
                    pollAgain = false;
                    scheduleNextPoll(true);
                } else {
                    scheduleNextPoll();
                }
            }
        };

        const handleUploadFileCompleted = (event) => {
            const directory = String(event.detail?.directory || "").trim();
            if (!directory) return;
            void Promise.resolve(refreshDirectoryRef.current(directory)).catch((error) => {
                console.error(`Could not refresh ${directory} after an uploaded file completed:`, error);
            });
        };

        const warnBeforeUnload = (event) => {
            const activeTransfers = window.__storeLimitlessUploadTransfers;
            const hasRunningBrowserQueue = activeTransfers instanceof Map
                && Array.from(activeTransfers.values()).some((transfer) =>
                    transfer?.cancelToken && !transfer.cancelToken.cancelled
                );
            if (!hasRunningBrowserQueue) return;
            // The selected File objects are owned by this browser tab. Reloading
            // destroys them, so warn before the user accidentally strands queued files.
            event.preventDefault();
            event.returnValue = "";
        };

        const handleNetworkState = () => refreshNetworkState((revision) => revision + 1);
        const handleOffline = () => setConnectionUnavailable(true);
        window.addEventListener("offline", handleOffline);
        window.addEventListener("storelimitless:upload-network-state", handleNetworkState);
        window.addEventListener("storelimitless:upload-batch-created", handleOptimisticBatch);
        window.addEventListener("storelimitless:upload-batch-state-changed", handleUploadBatchStateChanged);
        window.addEventListener("storelimitless:upload-file-completed", handleUploadFileCompleted);
        window.addEventListener("focus", requestImmediateRefresh);
        window.addEventListener("online", requestImmediateRefresh);
        window.addEventListener("beforeunload", warnBeforeUnload);
        document.addEventListener("visibilitychange", handleVisibilityChange);

        void refreshUploadBatches();
        return () => {
            cancelled = true;
            if (pollTimer !== null) window.clearTimeout(pollTimer);
            window.removeEventListener("offline", handleOffline);
            window.removeEventListener("storelimitless:upload-network-state", handleNetworkState);
            window.removeEventListener("storelimitless:upload-batch-created", handleOptimisticBatch);
            window.removeEventListener("storelimitless:upload-batch-state-changed", handleUploadBatchStateChanged);
            window.removeEventListener("storelimitless:upload-file-completed", handleUploadFileCompleted);
            window.removeEventListener("focus", requestImmediateRefresh);
            window.removeEventListener("online", requestImmediateRefresh);
            window.removeEventListener("beforeunload", warnBeforeUnload);
            document.removeEventListener("visibilitychange", handleVisibilityChange);
        };
    }, [enabled]);

    /** Remove one terminal task from the shared tray. */
    const dismissUploadJob = (jobId) => {
        if (String(jobId).startsWith("local-failure:")) {
            setUploadJobs((previous) => previous.filter((job) => job.jobId !== jobId));
            return;
        }
        const token = getToken();
        if (!token) return;
        void fetch(`${API_URL}/auth/upload-batches/${encodeURIComponent(jobId)}`, {
            method: "DELETE", headers: {Authorization: `Bearer ${token}`}, cache: "no-store",
        }).then(async (response) => {
            if (!response.ok) {
                const data = await response.json().catch(() => ({}));
                throw new Error(data.detail || `Could not remove task (${response.status})`);
            }
            setUploadJobs((current) => current.filter((job) => job.jobId !== jobId));
        }).catch((error) => console.error("Could not remove upload task:", error));
    };

    /** Pause or resume a browser-driven upload without discarding completed chunks. */
    const setUploadPaused = (jobId, paused) => {
        const token = getToken();
        if (!token) return;
        const currentJob = uploadJobs.find((job) => job.jobId === jobId);
        if (currentJob?.kind !== "file") {
            console.warn("Pause/resume is currently available for file uploads only.");
            return;
        }
        if (paused && currentJob.status === "queued") {
            console.warn("Wait until the file begins uploading before pausing.");
            return;
        }
        const transfer = window.__storeLimitlessUploadTransfers?.get(jobId);
        const localTransfer = Boolean(transfer);
        const previousPaused = Boolean(transfer?.cancelToken?.paused);
        if (!localTransfer && paused) {
            console.warn("This upload was started in another tab/device. Pause it from the tab running the upload.");
        }
        if (transfer?.cancelToken) {
            transfer.cancelToken.paused = paused;
            const waiters = transfer.cancelToken.pauseWaiters?.splice?.(0) || [];
            waiters.forEach((resolve) => resolve());
            if (paused) {
                // Aborted in-flight chunks are retried by their worker after resume.
                for (const xhr of transfer.xhrs || []) xhr.abort();
            }
        }
        setUploadJobs((current) => current.map((job) => job.jobId === jobId ? {
            ...job,
            status: paused ? "paused" : "uploading",
            message: paused ? "Paused by you" : "Resuming upload",
            uploadSpeed: paused ? 0 : job.uploadSpeed,
            downloadSpeed: paused ? 0 : job.downloadSpeed,
        } : job));
        void fetch(`${API_URL}/auth/upload-batches/${encodeURIComponent(jobId)}/pause`, {
            method: "POST",
            headers: {Authorization: `Bearer ${token}`, "Content-Type": "application/json"},
            body: JSON.stringify({paused}),
            cache: "no-store",
        }).then(async (response) => {
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.detail || `Could not ${paused ? "pause" : "resume"} upload (${response.status})`);
            window.dispatchEvent(new CustomEvent("storelimitless:upload-batch-state-changed", {
                detail: {jobId: String(jobId), paused: Boolean(paused)},
            }));
            return data;
        }).catch((error) => {
            console.error("Could not change upload pause state:", error);
            if (transfer?.cancelToken) {
                // Roll back the optimistic local flag when the API rejects the
                // pause/resume request, and wake any chunk lanes that need to recover.
                transfer.cancelToken.paused = previousPaused;
                if (!previousPaused) {
                    const waiters = transfer.cancelToken.pauseWaiters?.splice?.(0) || [];
                    waiters.forEach((resolve) => resolve());
                }
            }
            setUploadJobs((current) => current.map((job) => job.jobId === jobId ? {
                ...job,
                status: previousPaused ? "paused" : "uploading",
                message: error.message || "Could not change pause state",
            } : job));
        });
    };

    /**
     * Cancel one expanded browser-file row, or the entire batch when no item index is supplied.
     * @param {string} jobId
     * @param {number | null} itemIndex
     */
    const cancelUploadJob = (jobId, itemIndex = null) => {
        const transfer = window.__storeLimitlessUploadTransfers?.get(jobId);
        const token = getToken();
        if (!token) return;

        if (Number.isInteger(itemIndex)) {
            const batch = uploadJobs.find((job) => job.jobId === jobId);
            const batchItem = batch?.items?.[itemIndex];
            const itemStatus = String(batchItem?.status || "queued");
            const terminal = ["completed", "error", "failed", "cancelled", "skipped"].includes(itemStatus);

            if (!terminal && batch && batch.kind !== "file") {
                // Torrent and remote-import rows are managed by backend workers, not browser XHRs.
                setUploadJobs((current) => current.map((job) => job.jobId !== jobId ? job : ({
                    ...job,
                    items: (job.items || []).map((item, index) => index === itemIndex
                        ? {...item, status: "cancelled", message: "Cancelling this item"}
                        : item),
                })));
                void fetch(`${API_URL}/auth/upload-batches/${encodeURIComponent(jobId)}/items/${itemIndex}/cancel`, {
                    method: "POST",
                    headers: {Authorization: `Bearer ${token}`},
                    cache: "no-store",
                }).then(async (response) => {
                    const data = await response.json().catch(() => ({}));
                    if (!response.ok) throw new Error(data.detail || `Could not cancel item (${response.status})`);
                    const finalStatus = String(data.item_status || "cancelled");
                    setUploadJobs((current) => current.map((job) => job.jobId !== jobId ? job : ({
                        ...job,
                        items: (job.items || []).map((item, index) => index === itemIndex
                            ? {...item, status: finalStatus, message: finalStatus === "completed" ? "Completed" : "Cancelled by you"}
                            : item),
                    })));
                }).catch((error) => console.error("Could not cancel queued import item:", error));
                return;
            }

            // Browser file-row cancellation aborts only this child's chunk requests.
            if (transfer) {
                if (!(transfer.cancelledItemIndexes instanceof Set)) transfer.cancelledItemIndexes = new Set();
                transfer.cancelledItemIndexes.add(itemIndex);
                const currentBatch = uploadJobs.find((job) => job.jobId === jobId);
                const isCurrentItem = Number(currentBatch?.currentIndex || 0) === itemIndex;
                if (isCurrentItem) {
                    for (const xhr of transfer.xhrs || []) xhr.abort();
                }
            }

            setUploadJobs((current) => current.map((job) => {
                if (job.jobId !== jobId || !Array.isArray(job.items) || !job.items[itemIndex]) return job;
                const items = job.items.map((item, index) => index === itemIndex
                    ? {...item, status: "cancelled", message: "Cancelling this file"}
                    : item);
                return {...job, items};
            }));

            void fetch(`${API_URL}/auth/upload-batches/${encodeURIComponent(jobId)}/items/${itemIndex}/cancel`, {
                method: "POST",
                headers: {Authorization: `Bearer ${token}`},
                cache: "no-store",
            }).then(async (response) => {
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    throw new Error(data.detail || `Could not cancel file (${response.status})`);
                }
                const finalStatus = String(data.item_status || "cancelled");
                if (finalStatus === "completed") transfer?.cancelledItemIndexes?.delete?.(itemIndex);
                setUploadJobs((current) => current.map((job) => {
                    if (job.jobId !== jobId || !Array.isArray(job.items) || !job.items[itemIndex]) return job;
                    const items = job.items.map((item, index) => index === itemIndex
                        ? {
                            ...item,
                            status: finalStatus,
                            message: finalStatus === "completed" ? "Uploaded successfully" : "Cancelled by you",
                            ...(finalStatus === "completed" && {
                                progress: 100,
                                transfer: Number(item.size || item.total) || 0,
                                total: Number(item.size || item.total) || 0,
                            }),
                        }
                        : item);
                    return {...job, items};
                }));
            }).catch(async (error) => {
                console.error("Could not cancel individual upload file:", error);
                // If the batch-item route lost a race, fall back to cancelling the
                // active child directly. File-child terminal reconciliation keeps the
                // parent browser queue alive and advances it after this child stops.
                const currentBatch = uploadJobs.find((job) => job.jobId === jobId);
                const childId = Number(currentBatch?.currentIndex || 0) === itemIndex
                    ? String(transfer?.activeJobId || "")
                    : "";
                if (childId) {
                    try {
                        const fallback = await fetch(`${API_URL}/auth/upload-jobs/${encodeURIComponent(childId)}/cancel`, {
                            method: "POST",
                            headers: {Authorization: `Bearer ${token}`},
                            cache: "no-store",
                        });
                        if (!fallback.ok) {
                            const data = await fallback.json().catch(() => ({}));
                            throw new Error(data.detail || `Could not cancel active file (${fallback.status})`);
                        }
                    } catch (fallbackError) {
                        console.error("Could not cancel active child upload:", fallbackError);
                    }
                }
            });
            return;
        }

        // Batch-level cancel retains the original behaviour: stop the current file
        // and prevent all remaining queued items from starting.
        if (transfer) {
            transfer.cancelToken.cancelled = true;
            transfer.cancelToken.paused = false;
            const waiters = transfer.cancelToken.pauseWaiters?.splice?.(0) || [];
            waiters.forEach((resolve) => resolve());
            for (const xhr of transfer.xhrs || []) xhr.abort();
        }
        setUploadJobs((current) => current.map((job) => job.jobId === jobId ? {
            ...job, status: "cancelled", message: "Cancelling upload task",
        } : job));
        void fetch(`${API_URL}/auth/upload-batches/${encodeURIComponent(jobId)}/cancel`, {
            method: "POST", headers: {Authorization: `Bearer ${token}`}, cache: "no-store",
        }).then(async (response) => {
            if (!response.ok) {
                const data = await response.json().catch(() => ({}));
                throw new Error(data.detail || `Could not cancel task (${response.status})`);
            }
        }).catch((error) => console.error("Could not cancel upload task:", error));
    };

    /** Remove terminal upload history without cancelling or mutating active transfers. */
    const clearAllUploadJobs = () => {
        const token = getToken();
        if (!token) return;

        void fetch(`${API_URL}/auth/upload-batches`, {
            method: "DELETE", headers: {Authorization: `Bearer ${token}`}, cache: "no-store",
        }).then(async (response) => {
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                throw new Error(data.detail || `Could not clear upload tray (${response.status})`);
            }

            // Entire terminal batches are removed. Within an active multi-file batch,
            // the server marks terminal rows dismissed without removing or reindexing
            // the underlying items, so queued and uploading siblings remain untouched.
            const removedIds = new Set(
                Array.isArray(data.removed_batch_ids)
                    ? data.removed_batch_ids.map((id) => String(id))
                    : uploadJobs
                        .filter((job) => ["completed", "error", "failed", "cancelled"].includes(String(job.status)))
                        .map((job) => String(job.jobId))
            );
            const dismissedItems = data.dismissed_items && typeof data.dismissed_items === "object"
                ? data.dismissed_items
                : {};

            setUploadJobs((current) => current
                .filter((job) => !job.localFailure && !removedIds.has(String(job.jobId)))
                .map((job) => {
                    const indexes = new Set(
                        Array.isArray(dismissedItems[String(job.jobId)])
                            ? dismissedItems[String(job.jobId)].map(Number)
                            : []
                    );
                    if (!indexes.size || !Array.isArray(job.items)) return job;
                    return {
                        ...job,
                        items: job.items.map((item, index) => indexes.has(index)
                            ? {...item, dismissed: true}
                            : item),
                    };
                }));

            const transfers = window.__storeLimitlessUploadTransfers;
            for (const jobId of removedIds) transfers?.delete?.(jobId);
        }).catch((error) => console.error("Could not clear upload history:", error));
    };

    const displayedJobs = uploadJobs.map((job) => {
        const control = window.__storeLimitlessUploadTransfers?.get?.(job.jobId)?.cancelToken;
        if (!control || control.cancelled || control.paused || job.kind !== "file"
            || !["queued", "uploading"].includes(job.status)
            || !(control.networkWaiting || connectionUnavailable || navigator.onLine === false)) return job;
        // No fresh server snapshot: retain the last measured ingress rate and
        // lower it as the disconnected interval grows. Storage can still be
        // uploading already-received chunks, so retain its last server estimate.
        const now = Math.max(metricClock, Date.now());
        const elapsed = Math.max(0, now - (job.metricReceivedAt || now)) / 1000;
        const downloadSpeed = job.downloadSpeed * 8 / (8 + elapsed);
        const remaining = Math.max(0, job.downloadTotal - job.downloadTransfer);
        return {...job, networkWaiting: true, message: "Waiting for internet connection",
            downloadSpeed, downloadEta: remaining && downloadSpeed > 0 ? remaining / downloadSpeed : job.downloadEta};
    });
    return {uploadJobs: displayedJobs, dismissUploadJob, cancelUploadJob, pauseUploadJob: (jobId) => setUploadPaused(jobId, true), resumeUploadJob: (jobId) => setUploadPaused(jobId, false), clearAllUploadJobs};
}
