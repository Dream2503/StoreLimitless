/* -------------------------------------------------------------------------- */
/*  Pure helpers                                                              */
/* -------------------------------------------------------------------------- */

const num = (value) => {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? Math.max(0, numeric) : 0;
};
const MAX_REASONABLE_ETA_SECONDS = 365 * 24 * 60 * 60;
const nullableMetric = (value, maximum = Number.MAX_VALUE) => {
    if (value == null || value === "") return null;
    const numeric = Number(value);
    return Number.isFinite(numeric) && numeric >= 0 && numeric <= maximum ? numeric : null;
};
const normalizePath = (value) => String(value ?? "").trim().replaceAll("\\", "/").replace(/\/+$/, "");
const leafOf = (value) => normalizePath(value).split("/").filter(Boolean).at(-1) || "";

/** Return only the leaf filename, never the torrent's enclosing directory. */
function getFileName(file) {
    const path = normalizePath(file?.path);
    const name = normalizePath(file?.name);
    return leafOf(path.includes("/") ? path : name || path) || "Unnamed file";
}

const getTorrentKey = (torrent, index) => String(torrent?.queueIndex ?? index);
const getItemSize = (item) => num(item?.total) || num(item?.size);
const isAlreadyUploadedSkip = (item) => ["skipped", "completed"].includes(String(item?.status || ""))
    && /already uploaded/i.test(String(item?.message || ""));
const isItemDownloadComplete = (item) => item?.download_complete === true
    || isAlreadyUploadedSkip(item)
    || item?.download_complete == null
        && ["downloaded", "waiting_upload", "uploading", "completed"].includes(String(item?.status || ""));
const isHttpUrl = (value) => /^https?:\/\//i.test(String(value ?? "").trim());

function isYouTubeUrl(value) {
    try {
        const host = new URL(String(value ?? "").trim()).hostname.toLowerCase().replace(/^www\./, "");
        return host === "youtu.be" || host === "youtube.com" || host.endsWith(".youtube.com");
    } catch {
        return false;
    }
}

const PLACEHOLDER_NAMES = new Set(["link", "upload", "torrent", "watch", "shorts", "embed", "live", "video", "view", "download", "file", "uc", "open", "update_name_from_backend"]);

/** True when the backend hasn't produced a real title yet (still a URL, video id or placeholder). */
function isUnresolvedName(value, sourceIsYouTube) {
    if (isHttpUrl(value)) return true;
    const name = leafOf(value);
    if (!name || PLACEHOLDER_NAMES.has(name.toLowerCase())) return true;
    return sourceIsYouTube && /^[a-z0-9_-]{11}$/i.test(name);
}

const LINK_STAGES = {
    "discovering folder contents": "Discovering folder contents",
    "creating directories": "Creating directories",
    "downloading files": "Downloading files",
    "waiting for upload": "Waiting for upload",
    "waiting for an available transfer slot": "Waiting for transfer slot",
    "waiting for transfer slots": "Waiting for transfer slots",
    "connecting to source": "Connecting to source",
    "google drive folder import complete": "Completed",
    "http directory import complete": "Completed",
    "starting download": "Preparing download",
    "downloading file": "Downloading file",
    "downloading and uploading file": "Downloading file",
    "downloading video": "Downloading video",
    "downloading audio": "Downloading audio",
    "merging audio and video": "Merging audio and video",
    "uploading file": "Uploading",
    "uploading": "Uploading",
    "finalizing upload": "Finalizing upload",
};
const STAGES_WITH_PERCENT = new Set(["Downloading video", "Downloading audio", "Uploading"]);
const TRAY_DOCK_STORAGE_KEY = "storelimitless:upload-tray-dock";
const TRAY_EDGE_GAP_PX = 16;
const TRAY_DRAG_THRESHOLD_PX = 4;
const TRAY_DOCK_ANIMATION_MS = 240;

const clampTrayCoordinate = (value, minimum, maximum) => (
    Math.max(minimum, Math.min(maximum, value))
);

function readSavedTrayDock() {
    try {
        const saved = JSON.parse(window.localStorage.getItem(TRAY_DOCK_STORAGE_KEY) || "null");
        if (
            saved
            && ["top", "right", "bottom", "left"].includes(saved.edge)
            && Number.isFinite(Number(saved.offset))
        ) {
            return {edge: saved.edge, offset: Math.max(TRAY_EDGE_GAP_PX, Number(saved.offset))};
        }
    } catch {
        // A blocked/invalid localStorage value should not prevent the tray opening.
    }

    return null;
}

function formatLinkStage(message) {
    const stage = String(message ?? "").trim().toLowerCase();
    if (stage.startsWith("upload complete of id=")) return "Finalizing upload";
    return LINK_STAGES[stage] || "";
}

/** Does this batch item belong to the given torrent? Prefers the queue index, falls back to the link. */
function belongsToTorrent(item, torrent, index) {
    const queueIndex = Number(torrent.queueIndex ?? index);
    return item.torrent_index != null ? Number(item.torrent_index) === queueIndex : item.torrent_link === torrent.link;
}

function getItemProgress(item, status) {
    const stageOnly = status === "downloading" && !num(item.download_total) && num(item.download_stage_total) > 0;
    const size = status === "downloading" ? num(item.download_total) || num(item.download_stage_total) || getItemSize(item) : getItemSize(item);
    const done = status === "completed";
    const currentTransfer = status === "downloading"
        ? num(stageOnly ? item.download_stage_transfer : item.download_transfer ?? item.transfer)
        : status === "uploading"
            ? num(item.upload_transfer ?? item.transfer)
            : num(item.transfer);
    const hasPublishedProgress = item.progress !== undefined && item.progress !== null;
    const percent = done ? 100 : hasPublishedProgress && status !== "downloading"
        ? Math.max(0, Math.min(100, num(item.progress)))
        : size ? Math.min(100, currentTransfer * 100 / size) : 0;
    return {size, percent, transfer: done || status === "downloaded" || status === "waiting_upload" ? size : currentTransfer};
}

/* -------------------------------------------------------------------------- */
/*  Visual tokens                                                             */
/* -------------------------------------------------------------------------- */

const DOWNLOAD_FILL = "bg-gradient-to-r from-[#279b68] to-[#3ecf8e]";
const UPLOAD_FILL = "bg-gradient-to-r from-[#3387c7] to-[#56c7db]";
const TEXT = {
    success: "text-[#3ecf8e]", danger: "text-[#ff7278]", active: "text-[#e8f0eb]", muted: "text-[#8ca296]",
};

/** One source of truth for how each item status looks. */
const ITEM_STATUS = {
    completed: {icon: "check_circle", label: "Done", tone: "success"},
    error: {icon: "error", label: "Failed", tone: "danger"},
    cancelled: {icon: "cancel", label: "Cancelled", tone: "danger"},
    skipped: {icon: "cancel", label: "Skipped", tone: "danger"},
    downloading: {icon: "cloud_download", label: "Downloading", tone: "active", transferring: true},
    waiting_slot: {icon: "schedule", label: "Waiting for transfer slot", tone: "muted"},
    connecting: {icon: "sync", label: "Connecting to source", tone: "muted"},
    waiting_upload: {icon: "cloud_done", label: "Waiting to upload", tone: "success"},
    uploading: {icon: "cloud_upload", label: "Uploading", tone: "active", transferring: true},
    downloaded: {icon: "cloud_done", label: "Downloaded", tone: "success"},
    queued: {icon: "schedule", label: "Queued", tone: "muted"},
    available: {icon: "schedule", label: "Available", tone: "muted"},
};


const STRUCTURED_DIRECTORY_SOURCES = new Set(["torrent", "http_directory"]);
function getStructuredRelativePath(item) {
    for (const candidate of [item?.relative_path,item?.path,item?.name]) {
        let path=normalizePath(candidate);
        if (!path) continue;
        path=path.replace(/^\.\//,"").replace(/^\/+/, "");
        const parts=path.split("/").filter(part=>part&&part!=="."&&part!=="..");
        if(parts.length)return parts.join("/");
    }
    return getFileName(item);
}
function itemDownloadBytes(item) {
    const total=getItemSize(item)||num(item.download_total);
    if(isItemDownloadComplete(item))return total;
    return Math.min(total||Number.MAX_SAFE_INTEGER,num(item.download_transfer??(item.status==="downloading"?item.transfer:0)));
}
function itemUploadBytes(item) {
    const total=getItemSize(item)||num(item.upload_total);
    if(item.status==="completed"||isAlreadyUploadedSkip(item))return total;
    return Math.min(total||Number.MAX_SAFE_INTEGER,num(item.upload_transfer??(item.status==="uploading"?item.transfer:0)));
}
function emptyDirectoryStats(){return {files:0,completed:0,skipped:0,failed:0,queued:0,downloading:0,waiting:0,uploading:0,downloadBytes:0,downloadTotal:0,uploadBytes:0,uploadTotal:0};}
function addDirectoryItemStats(stats,item){
    const total=getItemSize(item)||num(item?.download_total)||num(item?.upload_total);
    const status=String(item?.status||"queued").toLowerCase();
    stats.files++;stats.downloadBytes+=Math.min(itemDownloadBytes(item),total||Number.MAX_SAFE_INTEGER);stats.downloadTotal+=total;
    stats.uploadBytes+=Math.min(itemUploadBytes(item),total||Number.MAX_SAFE_INTEGER);stats.uploadTotal+=total;
    if(status==="completed"||isAlreadyUploadedSkip(item)){stats.completed++;if(isAlreadyUploadedSkip(item))stats.skipped++;}
    else if(["error","failed"].includes(status))stats.failed++;
    else if(status==="uploading")stats.uploading++;
    else if(status==="downloading")stats.downloading++;
    else if(["waiting_upload","downloaded"].includes(status))stats.waiting++;
    else stats.queued++;
}
function buildTransferDirectoryTree(items){
    const root={name:"Files",path:"",folders:[],files:[],stats:emptyDirectoryStats()};
    const nodes=new Map([["",root]]);
    (Array.isArray(items)?items:[]).forEach((item,index)=>{
        const parts=getStructuredRelativePath(item).split("/").filter(Boolean);
        let node=root,path="";const ancestors=[root];
        for(const part of parts.slice(0,-1)){
            path=path?`${path}/${part}`:part;
            let next=nodes.get(path);
            if(!next){next={name:part,path,folders:[],files:[],stats:emptyDirectoryStats()};nodes.set(path,next);node.folders.push(next);}
            node=next;ancestors.push(node);
        }
        node.files.push({item,index});addDirectoryItemStats(node.stats,item);
        for(const parent of ancestors.slice(0,-1))addDirectoryItemStats(parent.stats,item);
    });
    const sort=node=>{node.folders.sort((a,b)=>a.name.localeCompare(b.name,undefined,{sensitivity:"base"}));node.files.sort((a,b)=>getFileName(a.item).localeCompare(getFileName(b.item),undefined,{sensitivity:"base"}));node.folders.forEach(sort);};
    sort(root);return root;
}

const ROW_SELECTOR = '[data-torrent-file-row="true"]';

export {num, MAX_REASONABLE_ETA_SECONDS, nullableMetric, normalizePath, leafOf, getFileName, getTorrentKey, getItemSize, isAlreadyUploadedSkip, isItemDownloadComplete, isHttpUrl, isYouTubeUrl, PLACEHOLDER_NAMES, isUnresolvedName, LINK_STAGES, STAGES_WITH_PERCENT, TRAY_DOCK_STORAGE_KEY, TRAY_EDGE_GAP_PX, TRAY_DRAG_THRESHOLD_PX, TRAY_DOCK_ANIMATION_MS, clampTrayCoordinate, readSavedTrayDock, formatLinkStage, belongsToTorrent, getItemProgress, DOWNLOAD_FILL, UPLOAD_FILL, TEXT, ITEM_STATUS, ROW_SELECTOR, STRUCTURED_DIRECTORY_SOURCES, getStructuredRelativePath, itemDownloadBytes, itemUploadBytes, buildTransferDirectoryTree};
