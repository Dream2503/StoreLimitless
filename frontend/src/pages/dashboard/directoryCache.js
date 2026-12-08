import {getAccountId} from "../../services/directoryCache/database.js";
import {
    deleteCachedDirectoryTree,
    readCachedDirectoryTree,
    writeCachedDirectoryTree,
} from "../../services/directoryCache/cacheManager.js";

const SESSION_COUNTS_PREFIX = "storelimitless:counts:";
const LEGACY_SESSION_COUNTS_PREFIX = "storelimitless:directory-counts:";

const SESSION_FAVORITE_COUNTS_PREFIX = "storelimitless:favorite-counts:";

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

function sessionCountKey(token, directoryId) {
    return SESSION_COUNTS_PREFIX + encodeURIComponent(accountKey(token)) + ":" + encodeURIComponent(String(directoryId));
}

function sessionDirectoryIndexKey(token) {
function sessionFavoriteCountsKey(token) {
    return SESSION_FAVORITE_COUNTS_PREFIX + encodeURIComponent(accountKey(token));
}

export function readSessionFavoriteCounts(token) {
    if (!token || typeof sessionStorage === "undefined") return null;
    try {
        const raw = sessionStorage.getItem(sessionFavoriteCountsKey(token));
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

export function writeSessionFavoriteCounts(token, counts) {
    if (!token || typeof sessionStorage === "undefined" || !counts) return false;
    const fileCount = Number(counts.favorite_file_count ?? counts.file_count);
    const folderCount = Number(counts.favorite_folder_count ?? counts.folder_count);
    if (!Number.isSafeInteger(fileCount) || fileCount < 0
        || !Number.isSafeInteger(folderCount) || folderCount < 0) return false;
    try {
        sessionStorage.setItem(sessionFavoriteCountsKey(token), JSON.stringify({
            file_count: fileCount,
            folder_count: folderCount,
        }));
        return true;
    } catch {
        return false;
    }
}

    return "storelimitless:directory-index:" + encodeURIComponent(accountKey(token));
}

function readDirectoryIdIndex(token) {
    if (!token || typeof sessionStorage === "undefined") return {};
    try {
        const value = JSON.parse(sessionStorage.getItem(sessionDirectoryIndexKey(token)) || "{}");
        return value && typeof value === "object" && !Array.isArray(value) ? value : {};
    } catch {
        return {};
    }
}

export function readSessionDirectoryId(token, path) {
    if (!token || typeof path !== "string") return null;
    const directoryId = readDirectoryIdIndex(token)[normalizePath(path)];
    return directoryId == null || directoryId === "" ? null : String(directoryId);
}

function writeSessionDirectoryId(token, path, directoryId) {
    if (!token || typeof sessionStorage === "undefined" || !path || directoryId == null) return false;
    try {
        const index = readDirectoryIdIndex(token);
        index[normalizePath(path)] = String(directoryId);
        sessionStorage.setItem(sessionDirectoryIndexKey(token), JSON.stringify(index));
        return true;
    } catch {
        return false;
    }
}

export function readSessionDirectoryCounts(token, directoryId, path = null) {
    if (!token || directoryId == null || typeof sessionStorage === "undefined") return null;
    try {
        let raw = sessionStorage.getItem(sessionCountKey(token, directoryId));
        if (!raw && path) {
            // Migrate the earlier path-keyed snapshot without delaying skeleton
            // rendering or discarding the user's previous counts.
            raw = sessionStorage.getItem(LEGACY_SESSION_COUNTS_PREFIX
                + encodeURIComponent(accountKey(token)) + ":" + encodeURIComponent(normalizePath(path)));
            if (raw) {
                const legacy = JSON.parse(raw);
                writeSessionDirectoryCounts(token, directoryId, legacy, path);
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

export function writeSessionDirectoryCounts(token, directoryId, counts, path = null) {
    if (!token || directoryId == null || typeof sessionStorage === "undefined" || !counts) return false;
    const directoryCount = Number(counts.directory_count);
    const fileCount = Number(counts.file_count);
    if (!Number.isSafeInteger(directoryCount) || directoryCount < 0
        || !Number.isSafeInteger(fileCount) || fileCount < 0) return false;
    try {
        sessionStorage.setItem(sessionCountKey(token, directoryId), JSON.stringify({
            directory_count: directoryCount,
            file_count: fileCount,
        }));
        if (path) writeSessionDirectoryId(token, path, directoryId);
        return true;
    } catch {
        return false;
    }
}

export function writeSessionDirectoryCountsFromRecords(token, records) {
    if (!token || !Array.isArray(records)) return;
    for (const record of records) {
        const directoryId = record?.id ?? record?.directory_id;
        if (directoryId == null || typeof record?.path !== "string") continue;
        writeSessionDirectoryCounts(token, directoryId, record, record.path);
    }
}

export function clearSessionDirectoryCounts(token) {
    if (!token || typeof sessionStorage === "undefined") return;
    const accountPrefix = encodeURIComponent(accountKey(token));
    const prefix = SESSION_COUNTS_PREFIX + accountPrefix + ":";
    const legacyPrefix = LEGACY_SESSION_COUNTS_PREFIX + accountPrefix + ":";
    const indexKey = sessionDirectoryIndexKey(token);
    const favoriteCountsKey = sessionFavoriteCountsKey(token);
    try {
        for (let index = sessionStorage.length - 1; index >= 0; index -= 1) {
            const key = sessionStorage.key(index);
            if (key?.startsWith(prefix) || key?.startsWith(legacyPrefix) || key === indexKey || key === favoriteCountsKey) sessionStorage.removeItem(key);
        }
    } catch {
        // Session storage is optional; cache cleanup must never block logout.
    }
}

export function saveFavoriteCounts(token, profile) {
    return writeSessionFavoriteCounts(token, profile);
}

export function saveHomeDirectoryCounts(token, profile) {
    const directoryId = profile?.home_directory_id ?? profile?.home_directory?.id;
    return writeSessionDirectoryCounts(token, directoryId, {
        directory_count: profile?.home_directory_count,
        file_count: profile?.home_file_count,
    }, "/home");
}
