const DATABASE_NAME = "storelimitless-offline-cache";
const DATABASE_VERSION = 2;
const DIRECTORY_STORE = "directory-trees";
const CLIPBOARD_STORE = "clipboard";
const SESSION_COUNTS_PREFIX = "storelimitless:directory-counts:";

function accountKey(token) {
    try {
        const encoded = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
        const padded = encoded.padEnd(Math.ceil(encoded.length / 4) * 4, "=");
        const payload = JSON.parse(atob(padded));
        if (typeof payload.sub === "string" && payload.sub) return `user:${payload.sub}`;
    } catch {
        // Non-JWT test/custom tokens are isolated by their complete token.
    }
    return `session:${token}`;
}

function normalizePath(value) {
    let path = String(value ?? "").trim().replaceAll("\\", "/").replace(/\/{2,}/g, "/");
    path = path.replace(/\/$/, "");
    if (!path || path === "/" || path === "home" || path === "/home") return "/home";
    if (path.startsWith("home/")) return \`/\${path}\`;
    return path.startsWith("/") ? path : \`/home/\${path}\`;
}

function database() {
    return new Promise((resolve, reject) => {
        if (typeof indexedDB === "undefined") {
            reject(new Error("Persistent browser storage is unavailable."));
            return;
        }
        const request = indexedDB.open(DATABASE_NAME, DATABASE_VERSION);
        request.onupgradeneeded = () => {
            const db = request.result;
            if (!db.objectStoreNames.contains(CLIPBOARD_STORE)) {
                db.createObjectStore(CLIPBOARD_STORE, {keyPath: "account"});
            }
            if (!db.objectStoreNames.contains(DIRECTORY_STORE)) {
                db.createObjectStore(DIRECTORY_STORE, {keyPath: "account"});
            }
        };
        request.onsuccess = () => {
            const db = request.result;
            db.onversionchange = () => db.close();
            resolve(db);
        };
        request.onerror = () => reject(request.error || new Error("Could not open local directory storage."));
        request.onblocked = () => reject(new Error("Local storage upgrade is blocked by another StoreLimitless window."));
    });
}

async function runTransaction(storeName, mode, operation) {
    const db = await database();
    return new Promise((resolve, reject) => {
        const transaction = db.transaction(storeName, mode);
        const request = operation(transaction.objectStore(storeName));
        let result;
        if (request) {
            request.onsuccess = () => { result = request.result; };
            request.onerror = () => reject(request.error || new Error("Local cache request failed."));
        }
        transaction.oncomplete = () => { db.close(); resolve(result); };
        transaction.onerror = () => { db.close(); reject(transaction.error || new Error("Local cache transaction failed.")); };
        transaction.onabort = () => { db.close(); reject(transaction.error || new Error("Local cache transaction was aborted.")); };
    });
}

export async function readDirectoryTreeCache(token) {
    if (!token) return null;
    try {
        const record = await runTransaction(DIRECTORY_STORE, "readonly", store => store.get(accountKey(token)));
        return record?.snapshot && typeof record.snapshot === "object" ? record.snapshot : null;
    } catch (error) {
        console.warn("StoreLimitless could not read its persistent directory cache:", error);
        return null;
    }
}

export async function writeDirectoryTreeCache(token, snapshot) {
    if (!token || !snapshot || typeof snapshot !== "object") return false;
    try {
        await runTransaction(DIRECTORY_STORE, "readwrite", store => store.put({
            account: accountKey(token),
            snapshot,
            updatedAt: Date.now(),
        }));
        if (navigator.storage?.persist) void navigator.storage.persist().catch(() => false);
        return true;
    } catch (error) {
        console.warn("StoreLimitless could not persist its directory cache:", error);
        return false;
    }
}

export async function deleteDirectoryTreeCache(token) {
    if (!token) return false;
    try {
        await runTransaction(DIRECTORY_STORE, "readwrite", store => store.delete(accountKey(token)));
        return true;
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
