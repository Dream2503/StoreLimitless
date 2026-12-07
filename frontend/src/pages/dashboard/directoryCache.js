import {getAccountId} from "../../services/directoryCache/database.js";
import {
    deleteCachedDirectoryTree,
    readCachedDirectoryTree,
    writeCachedDirectoryTree,
} from "../../services/directoryCache/cacheManager.js";

const SESSION_COUNTS_PREFIX = "storelimitless:directory-counts:";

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

function sessionCountKey(token, path) {
    return SESSION_COUNTS_PREFIX + encodeURIComponent(accountKey(token)) + ":" + encodeURIComponent(normalizePath(path));
}

export function readSessionDirectoryCounts(token, path) {
    if (!token || typeof sessionStorage === "undefined") return null;
    try {
        const raw = sessionStorage.getItem(sessionCountKey(token, path));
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

export function writeSessionDirectoryCounts(token, path, counts) {
    if (!token || typeof sessionStorage === "undefined" || !counts) return false;
    const directoryCount = Number(counts.directory_count);
    const fileCount = Number(counts.file_count);
    if (!Number.isSafeInteger(directoryCount) || directoryCount < 0
        || !Number.isSafeInteger(fileCount) || fileCount < 0) return false;
    try {
        sessionStorage.setItem(sessionCountKey(token, path), JSON.stringify({
            directory_count: directoryCount,
            file_count: fileCount,
            updated_at: Date.now(),
        }));
        return true;
    } catch {
        return false;
    }
}

export function writeSessionDirectoryCountsFromRecords(token, records) {
    if (!token || !Array.isArray(records)) return;
    for (const record of records) {
        if (typeof record?.path !== "string") continue;
        writeSessionDirectoryCounts(token, record.path, record);
    }
}

export function clearSessionDirectoryCounts(token) {
    if (!token || typeof sessionStorage === "undefined") return;
    const prefix = SESSION_COUNTS_PREFIX + encodeURIComponent(accountKey(token)) + ":";
    try {
        for (let index = sessionStorage.length - 1; index >= 0; index -= 1) {
            const key = sessionStorage.key(index);
            if (key?.startsWith(prefix)) sessionStorage.removeItem(key);
        }
    } catch {
        // Session storage is optional; cache cleanup must never block logout.
    }
}

export function saveHomeDirectoryCounts(token, profile) {
    return writeSessionDirectoryCounts(token, "/home", {
        directory_count: profile?.home_directory_count,
        file_count: profile?.home_file_count,
    });
}
