import {useEffect, useState} from "react";
import {formatFileSize, getFileIcon} from "../utils.js";

function displayPath(path) {
    if (!path || path === "/home" || path === "home") return "Home";
    const parts = String(path).split("/").filter(Boolean);
    if (parts[0] === "home") parts.shift();
    return ["Home", ...parts].join(" / ");
}

function formatTimestamp(value) {
    if (value === undefined || value === null || value === "") return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    return date.toLocaleString();
}

function detailValue(value) {
    return value === undefined || value === null || value === "" ? null : String(value);
}

function metadataStatusLabel(metadata) {
    const status = String(metadata?.recompute?.status || metadata?.status || "").toLowerCase();
    if (status === "processing") return "Recomputing";
    if (status === "failed" || status === "stale") return "Needs attention";
    if (status === "complete" || status === "ready") return "Ready";
    if (status === "empty") return "Not generated";
    return null;
}

export default function ItemDetailsModal({item, onClose, onRecomputeMetadata}) {
    const object = item?.object || {};
    const isFolder = item?.type === "folder";
    const iconInfo = isFolder ? {icon: "folder_open", color: "text-[#3ecf8e]"} : getFileIcon(item?.name);
    const fullFolderPath = item?.path || object.path;
    const locationPath = isFolder
        ? (fullFolderPath ? fullFolderPath.split("/").slice(0, -1).join("/") : "")
        : (item?.directory || object.directory || "");
    const size = object.size ?? object.file_size;
    const extension = item?.name?.includes(".") ? item.name.split(".").pop().toUpperCase() : "";
    const type = isFolder ? "Folder" : (detailValue(object.type) || extension || "File");
    const modified = formatTimestamp(object.modified_at ?? object.updated_at ?? object.updatedAt);
    const created = formatTimestamp(object.created_at ?? object.createdAt);
    const directoryMetadata = item?.directoryMetadata ?? (isFolder ? object.metadata : null);
    const previewStatus = metadataStatusLabel(directoryMetadata);
    const generation = Number(directoryMetadata?.generation);
    const rawDirectoryId = isFolder
        ? (item?.id ?? object.id)
        : (object.directory_id ?? item?.directory_id);
    const directoryId = Number(rawDirectoryId);
    const canRecompute = Number.isSafeInteger(directoryId)
        && directoryId > 0
        && !item?.is_deleted
        && !object.is_deleted
        && !object.deleted_at
        && typeof onRecomputeMetadata === "function";

    const [recomputeBusy, setRecomputeBusy] = useState(false);
    const [recomputeResult, setRecomputeResult] = useState("");
    const [recomputeError, setRecomputeError] = useState("");
    const [recomputeProgress, setRecomputeProgress] = useState({total: 0, processed: 0, skipped: 0, stage: "starting"});

    const rows = [
        {label: "Type", value: type},
        ...(isFolder ? [{
            label: "Total size",
            value: formatFileSize(Number(object.total_size_bytes ?? 0)),
        }] : Number.isFinite(Number(size)) && size !== undefined && size !== null ? [{
            label: "Size",
            value: formatFileSize(Number(size)),
        }] : []),
        {label: "Location", value: displayPath(locationPath)},
        ...(previewStatus ? [{label: "Preview metadata", value: previewStatus}] : []),
        ...(Number.isSafeInteger(generation) && generation > 0
            ? [{label: "Metadata version", value: String(generation)}]
            : []),
        ...(created ? [{label: "Created", value: created}] : []),
        ...(modified ? [{label: "Last modified", value: modified}] : []),
        ...(detailValue(item?.id ?? object.id)
            ? [{label: "ID", value: detailValue(item?.id ?? object.id)}]
            : []),
    ];

    useEffect(() => {
        const handleKeyDown = (event) => {
            if (event.key === "Escape" && !recomputeBusy) {
                event.preventDefault();
                event.stopPropagation();
                onClose();
            }
        };
        window.addEventListener("keydown", handleKeyDown);
        return () => window.removeEventListener("keydown", handleKeyDown);
    }, [onClose, recomputeBusy]);

    useEffect(() => {
        setRecomputeBusy(false);
        setRecomputeResult("");
        setRecomputeError("");
        setRecomputeProgress({total: 0, processed: 0, skipped: 0, stage: "starting"});
    }, [item?.key, item?.id, item?.type, rawDirectoryId]);

    const handleRecompute = async () => {
        if (!canRecompute || recomputeBusy) return;
        setRecomputeBusy(true);
        setRecomputeResult("");
        setRecomputeError("");
        try {
            await onRecomputeMetadata(directoryId, setRecomputeProgress);
            setRecomputeResult("Directory metadata and previews were rebuilt. This dialog has been refreshed.");
        } catch (error) {
            setRecomputeError(error instanceof Error ? error.message : "Could not recompute directory metadata.");
        } finally {
            setRecomputeBusy(false);
        }
    };

    return (<div
        className="fixed inset-0 z-[260] flex items-center justify-center bg-black/70 px-4 py-6 backdrop-blur-sm"
        onClick={() => {
            if (!recomputeBusy) onClose();
        }}
    >
        <section
            role="dialog"
            aria-modal="true"
            aria-labelledby="item-details-title"
            className="w-full max-w-lg overflow-hidden rounded-2xl border border-[#293b30] bg-[#171717] text-[#fafafa] shadow-[0_24px_80px_rgba(0,0,0,0.55)]"
            onClick={(event) => event.stopPropagation()}
        >
            <header className="flex items-start gap-3 border-b border-[#29362e] bg-[#151d18] px-5 py-4">
                <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-[#3ecf8e]/25 bg-[#3ecf8e]/10">
                    <span className={`material-symbols-outlined text-[23px] ${iconInfo.color}`} aria-hidden="true">
                        {iconInfo.icon}
                    </span>
                </div>
                <div className="min-w-0 flex-1">
                    <h2 id="item-details-title" className="text-sm font-semibold text-[#e8f0eb]">
                        {isFolder ? "Directory details" : "File details"}
                    </h2>
                    <p className="mt-1 break-words text-sm text-[#a7b5ab]">{item?.name || "Untitled"}</p>
                    {isFolder && fullFolderPath && (
                        <p className="mt-1 truncate text-[11px] text-[#718477]" title={fullFolderPath}>{displayPath(fullFolderPath)}</p>
                    )}
                </div>
                <button
                    type="button"
                    onClick={onClose}
                    disabled={recomputeBusy}
                    className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-transparent text-[#8ca296] transition-colors hover:border-[#33483a] hover:bg-[#243329] hover:text-[#e8f0eb] disabled:cursor-not-allowed disabled:opacity-40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#3ecf8e]"
                    aria-label="Close details"
                >
                    <span className="material-symbols-outlined text-[19px]" aria-hidden="true">close</span>
                </button>
            </header>

            <div className="max-h-[min(62vh,560px)] overflow-y-auto">
                <dl className="divide-y divide-[#26352b] px-5">
                    {rows.map(({label, value}) => (<div key={label} className="grid grid-cols-[minmax(112px,0.7fr)_minmax(0,1.3fr)] gap-4 py-3 text-sm">
                        <dt className="text-[#8ca296]">{label}</dt>
                        <dd className="min-w-0 break-words text-right font-medium text-[#e8f0eb]">{value}</dd>
                    </div>))}
                </dl>

                {canRecompute && (<section className="mx-5 mb-5 mt-4 rounded-xl border border-[#293b30] bg-[#101613] p-4">
                    <div className="flex items-start gap-3">
                        <span className="material-symbols-outlined mt-0.5 text-[20px] text-[#3ecf8e]" aria-hidden="true">database_sync</span>
                        <div className="min-w-0 flex-1">
                            <h3 className="text-sm font-semibold text-[#e8f0eb]">Directory preview metadata</h3>
                            <p className="mt-1 text-xs leading-5 text-[#8ca296]">
                                {isFolder
                                    ? "Rebuilds metadata, thumbnails, and video previews for files directly inside this directory."
                                    : "Rebuilds metadata, thumbnails, and video previews for the directory containing this file."}
                                {" "}The existing archive stays available until the replacement is ready.
                            </p>
                        </div>
                    </div>

                    {recomputeBusy && (
                        <div className="mt-4 rounded-lg border border-[#2b4033] bg-[#111b15] p-3" role="status" aria-live="polite">
                            <div className="flex items-center justify-between gap-3 text-xs">
                                <span className="font-medium text-[#c8d8ce]">Processing directory files</span>
                                <span className="tabular-nums text-[#8be7b6]">
                                    {recomputeProgress.total > 0 ? `${recomputeProgress.processed} / ${recomputeProgress.total}` : "Preparing…"}
                                </span>
                            </div>
                            <div className="mt-2 h-2 overflow-hidden rounded-full bg-[#26332b]">
                                <div className="h-full rounded-full bg-[#3ecf8e] transition-[width] duration-300"
                                    style={{width: `${recomputeProgress.total > 0 ? Math.min(100, recomputeProgress.processed / recomputeProgress.total * 100) : 4}%`}} />
                            </div>
                            <div className="mt-2 flex flex-wrap justify-between gap-2 text-[11px] text-[#8ca296]">
                                <span>{recomputeProgress.stage?.replaceAll("_", " ") || "Preparing"}</span>
                                <span>{recomputeProgress.skipped || 0} skipped</span>
                            </div>
                            {recomputeProgress.current_file && <p className="mt-1 truncate text-[11px] text-[#718477]" title={recomputeProgress.current_file}>{recomputeProgress.current_file}</p>}
                        </div>
                    )}

                    {recomputeResult && (
                        <p role="status" aria-live="polite" className="mt-3 flex gap-2 text-xs leading-5 text-[#7ee2ad]">
                            <span className="material-symbols-outlined text-[16px]" aria-hidden="true">check_circle</span>
                            <span>{recomputeResult}</span>
                        </p>
                    )}
                    {recomputeError && (
                        <p role="alert" className="mt-3 flex gap-2 text-xs leading-5 text-[#ff969b]">
                            <span className="material-symbols-outlined text-[16px]" aria-hidden="true">error</span>
                            <span>{recomputeError}</span>
                        </p>
                    )}

                    <button
                        type="button"
                        onClick={handleRecompute}
                        disabled={recomputeBusy}
                        className="mt-4 inline-flex min-h-10 w-full items-center justify-center gap-2 rounded-lg border border-[#3ecf8e]/30 bg-[#3ecf8e]/10 px-4 py-2.5 text-sm font-semibold text-[#8be7b6] transition-colors hover:border-[#3ecf8e]/55 hover:bg-[#3ecf8e]/15 hover:text-[#b3f5d0] disabled:cursor-wait disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#3ecf8e]"
                    >
                        <span className={`material-symbols-outlined text-[18px] ${recomputeBusy ? "animate-spin" : ""}`} aria-hidden="true">
                            {recomputeBusy ? "progress_activity" : "refresh"}
                        </span>
                        {recomputeBusy ? "Recomputing directory metadata…" : "Recompute directory metadata"}
                    </button>
                </section>)}
            </div>

            <footer className="flex justify-end border-t border-[#29362e] bg-[#151d18] px-5 py-3">
                <button
                    type="button"
                    onClick={onClose}
                    disabled={recomputeBusy}
                    className="rounded-lg border border-[#35483a] bg-[#1b2720] px-4 py-2 text-sm font-medium text-[#cbd9cf] transition-colors hover:border-[#48634f] hover:bg-[#243329] hover:text-white disabled:cursor-not-allowed disabled:opacity-40 focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#3ecf8e]"
                >
                    Close
                </button>
            </footer>
        </section>
    </div>);
}
