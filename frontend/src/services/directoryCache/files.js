import {clearIndexedStoreForUser, openCacheDatabase, requestResult, transactionDone} from "./database.js";

export async function getCachedFiles(userId) {
    const db = await openCacheDatabase();
    const transaction = db.transaction("files", "readonly");
    const done = transactionDone(transaction);
    const result = await requestResult(transaction.objectStore("files").index("by-user").getAll(IDBKeyRange.only(userId)));
    await done;
    return result;
}

export async function getCachedFilesInDirectory(userId, directoryId) {
    const db = await openCacheDatabase();
    const transaction = db.transaction("files", "readonly");
    const done = transactionDone(transaction);
    const result = await requestResult(transaction.objectStore("files").index("by-user-directory").getAll([userId, String(directoryId)]));
    await done;
    return result;
}

export async function replaceCachedFiles(userId, records, transaction = null) {
    const db = transaction ? null : await openCacheDatabase();
    const tx = transaction || db.transaction(["files"], "readwrite");
    const done = transaction ? null : transactionDone(tx);
    const store = tx.objectStore("files");
    await new Promise((resolve, reject) => clearIndexedStoreForUser(store, userId, () => {
        for (const record of records) store.put(record);
        resolve();
    }, reject));
    if (!transaction) await done;
}

export async function deleteCachedFiles(userId, transaction = null) {
    const db = transaction ? null : await openCacheDatabase();
    const tx = transaction || db.transaction(["files"], "readwrite");
    const done = transaction ? null : transactionDone(tx);
    await new Promise((resolve, reject) => clearIndexedStoreForUser(tx.objectStore("files"), userId, resolve, reject));
    if (!transaction) await done;
}
