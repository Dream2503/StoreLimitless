const DATABASE_NAME = "storelimitless-offline-cache";
export const DATABASE_VERSION = 4;
const LEGACY_DIRECTORY_STORE = "directory-trees";

let databasePromise = null;

export function getAccountId(token) {
    if (!token) return null;
    try {
        const encoded = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
        const padded = encoded.padEnd(Math.ceil(encoded.length / 4) * 4, "=");
        const payload = JSON.parse(atob(padded));
        if (typeof payload.sub === "string" && payload.sub) return payload.sub;
    } catch {
        // Custom/test tokens are scoped by their complete value.
    }
    return `session:${token}`;
}

export function openCacheDatabase() {
    if (databasePromise) return databasePromise;
    databasePromise = new Promise((resolve, reject) => {
        if (typeof indexedDB === "undefined") {
            reject(new Error("Persistent browser storage is unavailable."));
            return;
        }
        const request = indexedDB.open(DATABASE_NAME, DATABASE_VERSION);
        request.onupgradeneeded = (event) => {
            const db = request.result;
            if (!db.objectStoreNames.contains("clipboard")) {
                db.createObjectStore("clipboard", {keyPath: "account"});
            }
            if (!db.objectStoreNames.contains(LEGACY_DIRECTORY_STORE)) {
                db.createObjectStore(LEGACY_DIRECTORY_STORE, {keyPath: "account"});
            }
            if (!db.objectStoreNames.contains("directories")) {
                const store = db.createObjectStore("directories", {keyPath: ["userId", "directoryId"]});
                store.createIndex("by-user", "userId", {unique: false});
                store.createIndex("by-user-path", ["userId", "path"], {unique: true});
                store.createIndex("by-path", "path", {unique: false});
            } else if (event.oldVersion < 4) {
                const store = request.transaction.objectStore("directories");
                if (!store.indexNames.contains("by-user")) store.createIndex("by-user", "userId", {unique: false});
                if (!store.indexNames.contains("by-user-path")) store.createIndex("by-user-path", ["userId", "path"], {unique: true});
                if (!store.indexNames.contains("by-path")) store.createIndex("by-path", "path", {unique: false});
            }
            if (!db.objectStoreNames.contains("files")) {
                const store = db.createObjectStore("files", {keyPath: ["userId", "directoryId", "fileId"]});
                store.createIndex("by-user", "userId", {unique: false});
                store.createIndex("by-user-directory", ["userId", "directoryId"], {unique: false});
                store.createIndex("by-user-file", ["userId", "fileId"], {unique: false});
            } else if (event.oldVersion < 4) {
                const store = request.transaction.objectStore("files");
                if (!store.indexNames.contains("by-user")) store.createIndex("by-user", "userId", {unique: false});
                if (!store.indexNames.contains("by-user-directory")) store.createIndex("by-user-directory", ["userId", "directoryId"], {unique: false});
                if (!store.indexNames.contains("by-user-file")) store.createIndex("by-user-file", ["userId", "fileId"], {unique: false});
            }
        };
        request.onsuccess = () => {
            const db = request.result;
            db.onversionchange = () => {
                db.close();
                databasePromise = null;
            };
            resolve(db);
        };
        request.onerror = () => reject(request.error || new Error("Could not open local directory storage."));
        request.onblocked = () => reject(new Error("Local storage upgrade is blocked by another StoreLimitless window."));
    }).catch((error) => {
        databasePromise = null;
        throw error;
    });
    return databasePromise;
}

export function transactionDone(transaction) {
    return new Promise((resolve, reject) => {
        transaction.oncomplete = resolve;
        transaction.onerror = () => reject(transaction.error || new Error("IndexedDB transaction failed."));
        transaction.onabort = () => reject(transaction.error || new Error("IndexedDB transaction was aborted."));
    });
}

export function clearIndexedStoreForUser(store, userId) {
    return new Promise((resolve, reject) => {
        const request = store.index("by-user").openKeyCursor(IDBKeyRange.only(userId));
        request.onsuccess = () => {
            const cursor = request.result;
            if (!cursor) {
                resolve();
                return;
            }
            store.delete(cursor.primaryKey);
            cursor.continue();
        };
        request.onerror = () => reject(request.error || new Error("Could not clear account cache records."));
    });
}

export function requestResult(request) {
    return new Promise((resolve, reject) => {
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error("IndexedDB request failed."));
    });
}
