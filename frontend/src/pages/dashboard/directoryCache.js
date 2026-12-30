import {getAccountId} from "../../services/directoryCache/database.js";
import {
    deleteCachedDirectoryTree,
    readCachedDirectoryTree,
    writeCachedDirectoryTree,
} from "../../services/directoryCache/cacheManager.js";

// Lightweight row-count snapshots must survive browser/app restarts so the
// dashboard can paint the right number of skeleton rows before PostgreSQL returns.
const PERSISTED_COUNTS_PREFIX = "storelimitless:counts:";
const LEGACY_PERSISTED_COUNTS_PREFIX = "storelimitless:directory-counts:";
const PERSISTED_FAVORITE_COUNTS_PREFIX = "storelimitless:favorite-counts:";

function accountKey(token) {
    const userId = getAccountId(token);
    return userId?.startsWith("session:") ? userId : `user:${userId}`;
}

function normalizePath(value) {
    let path = String(value ?? "").trim().replaceAll("\\", "/").replace(/\/{2,}/g, "/");
    path = path.replace(/\/$/, "");
    if (!path || path === "/" || path === "home" || path === "/home") return "/home";
    if (path.startsWith("home/")) return `/${path}`;
    return path.startsWith("/") ? path : `/home/${path}`;
}

function storage(name) {
    try {
        return typeof window !== "undefined" ? window[name] : null;
    } catch {
        return null;
    }
}

// Prefer durable localStorage. Migrate values written by older versions to
// sessionStorage so existing users keep their last known skeleton counts.
function readStoredValue(key) {
    const persistent = storage("localStorage");
    try {
        const current = persistent?.getItem(key);
        if (current !== null && current !== undefined) return current;
    } catch {
        // Fall through to the previous session-only value.
    }
    const temporary = storage("sessionStorage");
    try {
        const legacy = temporary?.getItem(key);
        if (legacy !== null && legacy !== undefined) {
            try { persistent?.setItem(key, legacy); } catch { /* Storage may be unavailable or full. */ }
            return legacy;
        }
    } catch {
        // No usable browser storage; skeletons will use the safe default.
    }
    return null;
}

function writeStoredValue(key, value) {
    const persistent = storage("localStorage");
    if (!persistent) return false;
    try {
        persistent.setItem(key, value);
        return true;
    } catch {
        return false;
    }
}

export async function readDirectoryTreeCache(token) {
    if (!token) return null;
    try {
        return await readCachedDirectoryTree(token);
    } catch (error) {
        console.warn("StoreLimitless could not read its persistent directory cache:", error);
        return null;
    }
}

export async function writeDirectoryTreeCache(token, snapshot) {
    if (!token || !snapshot || typeof snapshot !== "object") return false;
    try {
        return await writeCachedDirectoryTree(token, snapshot);
    } catch (error) {
        console.warn("StoreLimitless could not persist its directory cache:", error);
        return false;
    }
}

export async function deleteDirectoryTreeCache(token) {
    if (!token) return false;
    try {
        return await deleteCachedDirectoryTree(token);
    } catch (error) {
        console.warn("StoreLimitless could not clear its persistent directory cache:", error);
        return false;
    }
}

function directoryCountKey(token, directoryId) {
    return PERSISTED_COUNTS_PREFIX + encodeURIComponent(accountKey(token)) + ":" + encodeURIComponent(String(directoryId));
}

function directoryIndexKey(token) {
    return "storelimitless:directory-index:" + encodeURIComponent(accountKey(token));
}

function favoriteCountsKey(token) {
    return PERSISTED_FAVORITE_COUNTS_PREFIX + encodeURIComponent(accountKey(token));
}

export function readPersistedFavoriteCounts(token) {
    if (!token) return null;
    try {
        const raw = readStoredValue(favoriteCountsKey(token));
        if (!raw) return null;
        const value = JSON.parse(raw);
        const fileCount = Number(value?.file_count);
        const folderCount = Number(value?.folder_count);
        if (!Number.isSafeInteger(fileCount) || fileCount < 0
            || !Number.isSafeInteger(folderCount) || folderCount < 0) return null;
        return {file_count: fileCount, folder_count: folderCount, known: true};
    } catch {
        return null;
    }
}

export function writePersistedFavoriteCounts(token, counts) {
    if (!token || !counts) return false;
    const fileCount = Number(counts.favorite_file_count ?? counts.file_count);
    const folderCount = Number(counts.favorite_folder_count ?? counts.folder_count);
    if (!Number.isSafeInteger(fileCount) || fileCount < 0
        || !Number.isSafeInteger(folderCount) || folderCount < 0) return false;
    try {
        return writeStoredValue(favoriteCountsKey(token), JSON.stringify({
            file_count: fileCount,
            folder_count: folderCount,
        }));
    } catch {
        return false;
    }
}

function readDirectoryIdIndex(token) {
    if (!token) return {};
    try {
        const value = JSON.parse(readStoredValue(directoryIndexKey(token)) || "{}");
        return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    } catch {
        return {};
    }
}

export function readPersistedDirectoryId(token, path) {
    if (!token || typeof path !== "string") return null;
    const directoryId = readDirectoryIdIndex(token)[normalizePath(path)];
    return directoryId == null || directoryId === "" ? null : String(directoryId);
}

function writeDirectoryId(token, path, directoryId) {
    if (!token || !path || directoryId == null) return false;
    try {
        const index = readDirectoryIdIndex(token);
        index[normalizePath(path)] = String(directoryId);
        if (!writeStoredValue(directoryIndexKey(token), JSON.stringify(index))) return false;
        return true;
    } catch {
        return false;
    }
}

export function readPersistedDirectoryCounts(token, directoryId, path = null) {
    if (!token || directoryId == null) return null;
    try {
        let raw = readStoredValue(directoryCountKey(token, directoryId));
        if (!raw && path) {
            // Migrate the earlier path-keyed snapshot without delaying skeleton
            // rendering or discarding the user's previous counts.
            raw = readStoredValue(LEGACY_PERSISTED_COUNTS_PREFIX
                + encodeURIComponent(accountKey(token)) + ":" + encodeURIComponent(normalizePath(path)));
            if (raw) {
                const legacy = JSON.parse(raw);
                writePersistedDirectoryCounts(token, directoryId, legacy, path);
            }
        }
        if (!raw) return null;
        const value = JSON.parse(raw);
        const directoryCount = Number(value?.directory_count);
        const fileCount = Number(value?.file_count);
        if (!Number.isSafeInteger(directoryCount) || directoryCount < 0
            || !Number.isSafeInteger(fileCount) || fileCount < 0) return null;
        return {directory_count: directoryCount, file_count: fileCount};
    } catch {
        return null;
    }
}

export function writePersistedDirectoryCounts(token, directoryId, counts, path = null) {
    if (!token || directoryId == null || !counts) return false;
    const directoryCount = Number(counts.directory_count);
    const fileCount = Number(counts.file_count);
    if (!Number.isSafeInteger(directoryCount) || directoryCount < 0
        || !Number.isSafeInteger(fileCount) || fileCount < 0) return false;
    try {
        if (!writeStoredValue(directoryCountKey(token, directoryId), JSON.stringify({
            directory_count: directoryCount,
            file_count: fileCount,
        }))) return false;
        if (path) writeDirectoryId(token, path, directoryId);
        return true;
    } catch {
        return false;
    }
}

export function writePersistedDirectoryCountsFromRecords(token, records) {
    if (!token || !Array.isArray(records)) return;
    for (const record of records) {
        const directoryId = record?.id ?? record?.directory_id;
        if (directoryId == null || typeof record?.path !== "string") continue;
        writePersistedDirectoryCounts(token, directoryId, record, record.path);
    }
}

export function clearPersistedDirectoryCounts(token) {
    if (!token) return;
    const accountPrefix = encodeURIComponent(accountKey(token));
    const prefix = PERSISTED_COUNTS_PREFIX + accountPrefix + ":";
    const legacyPrefix = LEGACY_PERSISTED_COUNTS_PREFIX + accountPrefix + ":";
    const indexKey = directoryIndexKey(token);
    const favoriteCountsStorageKey = favoriteCountsKey(token);
    // Logout clears this account's small count-only snapshots from both stores.
    // Other accounts' cached counts remain isolated and untouched.
    for (const storeName of ["localStorage", "sessionStorage"]) {
        const store = storage(storeName);
        if (!store) continue;
        try {
            for (let index = store.length - 1; index >= 0; index -= 1) {
                const key = store.key(index);
                if (key?.startsWith(prefix) || key?.startsWith(legacyPrefix) || key === indexKey || key === favoriteCountsStorageKey) {
                    store.removeItem(key);
                }
            }
        } catch {
            // Storage cleanup must never block logout.
        }
    }
}

export function saveFavoriteCounts(token, profile) {
    const favorites = profile?.statistics?.favorites || {};
    return writePersistedFavoriteCounts(token, {
        file_count: favorites.file_count ?? profile?.favorite_file_count,
        folder_count: favorites.directory_count ?? profile?.favorite_folder_count,
    });
}

export function saveHomeDirectoryCounts(token, profile) {
    const directoryId = profile?.home_directory_id ?? profile?.home_directory?.id;
    const home = profile?.statistics?.home || {};
    return writePersistedDirectoryCounts(token, directoryId, {
        directory_count: home.directory_count ?? profile?.home_directory_count,
        file_count: home.file_count ?? profile?.home_file_count,
    }, "/home");
}
