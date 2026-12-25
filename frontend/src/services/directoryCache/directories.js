import {clearIndexedStoreForUser, openCacheDatabase, requestResult, transactionDone} from "./database.js";

export async function getCachedDirectories(userId) {
    const db = await openCacheDatabase();
    const transaction = db.transaction("directories", "readonly");
    const done = transactionDone(transaction);
    const result = await requestResult(transaction.objectStore("directories").index("by-user").getAll(IDBKeyRange.only(userId)));
    await done;
    return result;
}

export async function getCachedDirectory(userId, directoryId) {
    const db = await openCacheDatabase();
    const transaction = db.transaction("directories", "readonly");
    const done = transactionDone(transaction);
    const result = await requestResult(transaction.objectStore("directories").get([userId, String(directoryId)]));
    await done;
    return result || null;
}

export async function replaceCachedDirectories(userId, records, transaction = null) {
    const db = transaction ? null : await openCacheDatabase();
    const tx = transaction || db.transaction(["directories"], "readwrite");
    const done = transaction ? null : transactionDone(tx);
    const store = tx.objectStore("directories");
    await new Promise((resolve, reject) => clearIndexedStoreForUser(store, userId, () => {
        for (const record of records) store.put(record);
        resolve();
    }, reject));
    if (!transaction) await done;
}

export async function deleteCachedDirectories(userId, transaction = null) {
    const db = transaction ? null : await openCacheDatabase();
    const tx = transaction || db.transaction(["directories"], "readwrite");
    const done = transaction ? null : transactionDone(tx);
    await new Promise((resolve, reject) => clearIndexedStoreForUser(tx.objectStore("directories"), userId, resolve, reject));
    if (!transaction) await done;
}
