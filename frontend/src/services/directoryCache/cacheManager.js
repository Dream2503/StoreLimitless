import {getAccountId, openCacheDatabase, requestResult, transactionDone} from "./database.js";
import {getCachedDirectories} from "./directories.js";
import {getCachedFiles} from "./files.js";

const CACHE_SCHEMA_VERSION = 1;
const HOME_PATH = "/home";

function legacyAccountKey(userId) {
    return userId.startsWith("session:") ? userId : `user:${userId}`;
}

function normalizePath(value) {
    let path = String(value ?? "").trim().replace(/\\/g, "/").replace(/\/{2,}/g, "/").replace(/\/$/, "");
    if (!path || path === "/" || path === "home" || path === HOME_PATH) return HOME_PATH;
    if (path.startsWith("home/")) return `/${path}`;
    return path.startsWith("/") ? path : `${HOME_PATH}/${path}`;
}

function parentPath(path) {
    const normalized = normalizePath(path);
    if (normalized === HOME_PATH) return HOME_PATH;
    return normalized.slice(0, normalized.lastIndexOf("/")) || HOME_PATH;
}

function fileIdentity(file, index) {
    const id = file?.id ?? file?.fid ?? file?.file_id;
    return id == null ? `path:${normalizePath(file?.directory)}/${file?.name ?? index}` : String(id);
}

function buildRecords(snapshot, userId) {
    const folders = Array.isArray(snapshot.folders) ? snapshot.folders : [];
    const files = Array.isArray(snapshot.files) ? snapshot.files : [];
    const metadata = Array.isArray(snapshot.directoryMetadata) ? snapshot.directoryMetadata : [];
    const metadataByPath = new Map();
    for (const item of metadata) {
        if (item?.path) metadataByPath.set(normalizePath(item.path), item);
    }
    const folderByPath = new Map();
    for (const folder of folders) {
        if (folder?.path) folderByPath.set(normalizePath(folder.path), folder);
    }

    const homeMetadata = metadataByPath.get(HOME_PATH);
    const firstHomeFile = files.find((file) => normalizePath(file.directory || HOME_PATH) === HOME_PATH && file.directory_id != null);
    const directoryIdByPath = new Map([[HOME_PATH, String(homeMetadata?.id ?? homeMetadata?.directory_id ?? firstHomeFile?.directory_id ?? "home")]]);
    for (const [path, folder] of folderByPath) {
        directoryIdByPath.set(path, String(folder.id ?? folder.directory_id ?? path));
    }
    for (const [path, item] of metadataByPath) {
        if (!directoryIdByPath.has(path)) directoryIdByPath.set(path, String(item.id ?? item.directory_id ?? path));
    }

    const paths = new Set([HOME_PATH, ...metadataByPath.keys(), ...folderByPath.keys()]);
    for (const file of files) paths.add(normalizePath(file.directory || HOME_PATH));

    const directoryRecords = [];
    for (const path of paths) {
        const metadataRecord = metadataByPath.get(path) || folderByPath.get(path) || {path};
        const directoryId = directoryIdByPath.get(path) || String(metadataRecord.id ?? path);
        const childFolders = folders.filter((folder) => parentPath(folder.path) === path);
        const childFiles = files.filter((file) => normalizePath(file.directory || HOME_PATH) === path
            && file.name !== ".__folder__" && file.name !== ".clipboard.json");
        const directoryCount = Number(metadataRecord.directory_count);
        const fileCount = Number(metadataRecord.file_count);
        directoryRecords.push({
            userId,
            directoryId: String(directoryId),
            path,
            metadata: {...metadataRecord, path},
            childFolders,
            childFileIds: childFiles.map(fileIdentity),
            directory_count: Number.isSafeInteger(directoryCount) && directoryCount >= 0
                ? directoryCount : childFolders.filter((item) => !item.is_deleted).length,
            file_count: Number.isSafeInteger(fileCount) && fileCount >= 0
                ? fileCount : childFiles.filter((item) => !item.is_deleted).length,
            fetchedAt: snapshot.fetchedAt ?? Date.now(),
            schemaVersion: CACHE_SCHEMA_VERSION,
            contentsLoaded: Array.isArray(snapshot.loadedDirectoryPaths)
                ? snapshot.loadedDirectoryPaths.includes(path)
                : true,
            storageUsed: path === HOME_PATH ? (snapshot.storageUsed ?? null) : null,
        });
    }

    const fileRecords = [];
    for (const [index, file] of files.entries()) {
        if (!file || !file.name || [".__folder__", ".clipboard.json"].includes(file.name)) continue;
        const path = normalizePath(file.directory || HOME_PATH);
        const directoryId = String(file.directory_id ?? directoryIdByPath.get(path) ?? path);
        fileRecords.push({
            userId,
            directoryId,
            fileId: fileIdentity(file, index),
            file,
            path,
            fetchedAt: Date.now(),
            schemaVersion: CACHE_SCHEMA_VERSION,
        });
    }
    return {directoryRecords, fileRecords};
}

function clearUserRecords(store, userId, onComplete) {
    const request = store.index("by-user").openKeyCursor(IDBKeyRange.only(userId));
    request.onsuccess = () => {
        const cursor = request.result;
        if (!cursor) {
            onComplete();
            return;
        }
        store.delete(cursor.primaryKey);
        cursor.continue();
    };
}

export async function readCachedDirectoryTree(token) {
    const userId = getAccountId(token);
    if (!userId) return null;
    const [directories, files] = await Promise.all([getCachedDirectories(userId), getCachedFiles(userId)]);
    if (directories.length) {
        const foldersById = new Map();
        for (const directory of directories) {
            for (const folder of directory.childFolders || []) {
                foldersById.set(String(folder.id ?? folder.path), folder);
            }
        }
        const hasListingCompleteness = directories.some((directory) => typeof directory.contentsLoaded === "boolean");
        return {
            files: files.map((record) => record.file).filter(Boolean),
            folders: [...foldersById.values()],
            directoryMetadata: directories.map((directory) => ({
                ...directory.metadata,
                directory_count: directory.directory_count,
                file_count: directory.file_count,
                fetched_at: directory.fetchedAt,
            })),
            // Older cache records were written only from complete tree snapshots.
            // Treat those as loaded once; new records explicitly track lazy listings.
            loadedDirectoryPaths: hasListingCompleteness
                ? directories.filter((directory) => directory.contentsLoaded).map((directory) => directory.path)
                : directories.map((directory) => directory.path),
            storageUsed: directories.find((directory) => directory.path === HOME_PATH)?.storageUsed ?? null,
            fetchedAt: Math.max(0, ...directories.map((directory) => Number(directory.fetchedAt) || 0)),
            schemaVersion: CACHE_SCHEMA_VERSION,
        };
    }

    // Compatibility read for the previous account-wide snapshot. The next
    // successful cache write upgrades it to the indexed per-directory layout.
    const db = await openCacheDatabase();
    const tx = db.transaction("directory-trees", "readonly");
    const done = transactionDone(tx);
    const legacy = await requestResult(tx.objectStore("directory-trees").get(legacyAccountKey(userId))).catch(() => null);
    await done;
    if (!legacy?.snapshot || typeof legacy.snapshot !== "object") return null;
    const legacyMetadata = Array.isArray(legacy.snapshot.directoryMetadata) ? legacy.snapshot.directoryMetadata : [];
    return {
        ...legacy.snapshot,
        loadedDirectoryPaths: Array.isArray(legacy.snapshot.loadedDirectoryPaths)
            ? legacy.snapshot.loadedDirectoryPaths
            : legacyMetadata.map((directory) => normalizePath(directory.path)),
        fetchedAt: legacy.updatedAt ?? legacy.snapshot.fetchedAt ?? null,
    };
}

export async function writeCachedDirectoryTree(token, snapshot) {
    const userId = getAccountId(token);
    if (!userId || !snapshot || !Array.isArray(snapshot.files) || !Array.isArray(snapshot.folders)) return false;
    const {directoryRecords, fileRecords} = buildRecords(snapshot, userId);
    const db = await openCacheDatabase();
    const tx = db.transaction(["directories", "files", "directory-trees"], "readwrite");
    const done = transactionDone(tx);
    let remaining = 2;
    const afterClear = () => {
        remaining -= 1;
        if (remaining) return;
        for (const record of directoryRecords) tx.objectStore("directories").put(record);
        for (const record of fileRecords) tx.objectStore("files").put(record);
        tx.objectStore("directory-trees").delete(legacyAccountKey(userId));
    };
    clearUserRecords(tx.objectStore("directories"), userId, afterClear);
    clearUserRecords(tx.objectStore("files"), userId, afterClear);
    await done;
    if (navigator.storage?.persist) void navigator.storage.persist().catch(() => false);
    return true;
}

export async function deleteCachedDirectoryTree(token) {
    const userId = getAccountId(token);
    if (!userId) return false;
    const db = await openCacheDatabase();
    const tx = db.transaction(["directories", "files", "directory-trees"], "readwrite");
    const done = transactionDone(tx);
    let remaining = 2;
    const afterClear = () => {
        remaining -= 1;
        if (!remaining) tx.objectStore("directory-trees").delete(`user:${userId}`);
    };
    clearUserRecords(tx.objectStore("directories"), userId, afterClear);
    clearUserRecords(tx.objectStore("files"), userId, afterClear);
    await done;
    return true;
}

export async function getCachedDirectoryByPath(token, path) {
    const userId = getAccountId(token);
    if (!userId) return null;
    const db = await openCacheDatabase();
    const tx = db.transaction("directories", "readonly");
    const done = transactionDone(tx);
    const record = await requestResult(tx.objectStore("directories").index("by-user-path").get([userId, normalizePath(path)]));
    await done;
    return record || null;
}

export async function getCachedDirectory(token, directoryId) {
    const userId = getAccountId(token);
    if (!userId) return null;
    const db = await openCacheDatabase();
    const tx = db.transaction("directories", "readonly");
    const done = transactionDone(tx);
    const record = await requestResult(tx.objectStore("directories").get([userId, String(directoryId)]));
    await done;
    return record || null;
}
