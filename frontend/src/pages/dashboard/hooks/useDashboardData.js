import {useCallback, useEffect, useMemo, useRef, useState} from "react";
import {API_URL} from "../constants.js";
import {endAuthSession, getToken} from "../utils.js";
import {
    deleteDirectoryTreeCache,
    readDirectoryTreeCache,
    readSessionDirectoryCounts,
    readSessionDirectoryId,
    writeDirectoryTreeCache,
    writeSessionDirectoryCounts,
    writeSessionDirectoryCountsFromRecords,
} from "../directoryCache.js";

const HOME_PATH = "/home";

// The durable directory snapshot lives in IndexedDB; React state remains the
// active in-memory view for fast client-side navigation.
export function clearDashboardTreeCache(token) {
    return token ? deleteDirectoryTreeCache(token) : Promise.resolve(false);
}

function normalizeDirectoryPath(value) {
    let path = String(value ?? "").trim().replace(/\\/g, "/").replace(/\/{2,}/g, "/");
    path = path.replace(/\/$/, "");
    if (!path || path === "/" || path === "home" || path === HOME_PATH) return HOME_PATH;
    if (path.startsWith("home/")) return `/${path}`;
    return path.startsWith("/") ? path : `${HOME_PATH}/${path}`;
}

function parentDirectoryPath(value) {
    const path = normalizeDirectoryPath(value);
    if (path === HOME_PATH) return HOME_PATH;
    const separator = path.lastIndexOf("/");
    return separator <= 0 ? HOME_PATH : path.slice(0, separator) || HOME_PATH;
}

function displayDirectoryPath(value) {
    const path = normalizeDirectoryPath(value);
    return path === HOME_PATH ? "" : path;
}

function directoryResponseParts(data) {
    const directoryRecords = Array.isArray(data) ? data[0] : data?.directories ?? data?.folders ?? data?.children;
    const fileRecords = Array.isArray(data) ? data[1] : data?.files ?? data?.items;
    if (!Array.isArray(directoryRecords) || !Array.isArray(fileRecords)) {
        throw new Error("The server returned an unexpected directory listing.");
    }
    return {directoryRecords, fileRecords};
}

async function getJSON(url, token) {
    const response = await fetch(url, {
        headers: {Authorization: `Bearer ${token}`}, cache: "no-store",
    });

    let data;
    try {
        data = await response.json();
    } catch {
        data = null;
    }

    if (response.status === 401) {
        const error = new Error("Your session has expired. Please sign in again.");
        error.status = 401;
        throw error;
    }
    if (!response.ok) {
        throw new Error(data?.detail || data?.message || `Request failed (${response.status}).`);
    }
    return data;
}

/**
 * Owns the account's lazily hydrated directory listings. Initial bootstrap
 * loads Home only; each uncached nested path is fetched when it is opened.
 * Explicit refresh deliberately rebuilds the complete tree from PostgreSQL.
 */
export default function useDashboardData(currentFolder, navigate) {
    const [files, setFiles] = useState([]);
    const [folderRecords, setFolderRecords] = useState([]);
    const [directoryMetadata, setDirectoryMetadata] = useState([]);
    const [loadedDirectoryPaths, setLoadedDirectoryPaths] = useState(() => new Set());
    const [storageUsed, setStorageUsed] = useState(null);
    const [lastSuccessfulFetchAt, setLastSuccessfulFetchAt] = useState(null);
    const [treeLoaded, setTreeLoaded] = useState(false);
    const [loadingFiles, setLoadingFiles] = useState(true);
    const [loadedFolder, setLoadedFolder] = useState(null);
    const [pageError, setPageError] = useState("");
    const currentFolderRef = useRef(currentFolder);
    const navigateRef = useRef(navigate);
    const fullFetchPromiseRef = useRef(null);
    const treeVersionRef = useRef(0);
    const cacheAccountRef = useRef(null);
    const loadedDirectoryPathsRef = useRef(new Set());
    const activeToken = getToken();
    currentFolderRef.current = currentFolder;
    navigateRef.current = navigate;

    const fetchMetadata = useCallback(async () => {
        const token = getToken();
        if (!token || !API_URL) return;

        try {
            const metadata = await getJSON(`${API_URL}/auth/metadata`, token);
            if (getToken() !== token) return;
            const total = Number(metadata?.storage_used_bytes);
            if (Number.isFinite(total) && total >= 0) setStorageUsed(total);
        } catch (error) {
            if (error.status === 401) {
                clearDashboardTreeCache(token);
                if (getToken() === token && endAuthSession(token)) navigateRef.current("/");
                return;
            }
            // Metadata must not prevent the cached file tree from being browsed.
            console.error("Failed to fetch account metadata:", error);
        }
    }, []);

    /** Load exactly one directory's direct children for lazy navigation. */
    const fetchDirectory = useCallback(async (directoryPath, token, {refreshFromPostgres = false} = {}) => {
        const path = normalizeDirectoryPath(directoryPath);
        const refreshQuery = refreshFromPostgres ? "&refresh=true" : "";
        const data = await getJSON(`${API_URL}/auth/directory?directory=${encodeURIComponent(path)}${refreshQuery}`, token,);
        const {directoryRecords, fileRecords} = directoryResponseParts(data);
        return {path, directoryRecords, fileRecords};
    }, []);

    /** Fetch the complete tree and account storage total in one API request. */
    const fetchFiles = useCallback((refreshFromPostgres = false, {hard = false, background = false} = {}) => {
        // Show the previous sessionStorage-count skeleton immediately, even when
        // an initial cache hydration/tree request is already in flight.
        if (refreshFromPostgres) setLoadingFiles(true);

        // Share an in-flight request when React StrictMode re-runs the mount effect.
        // An explicit database refresh must run after an already-started cache read.
        const pendingFetch = fullFetchPromiseRef.current;
        if (pendingFetch) {
            if ((!refreshFromPostgres && !hard) || (pendingFetch.refreshFromPostgres && (!hard || pendingFetch.hard))) return pendingFetch;
            return pendingFetch.catch(() => {}).then(() => fetchFiles(refreshFromPostgres, {hard, background}));
        }

        const requestVersion = ++treeVersionRef.current;
        const request = (async () => {
            const token = getToken();
            if (!token) {
                navigateRef.current("/");
                setLoadingFiles(false);
                return;
            }
            if (!API_URL) {
                setPageError("The API URL is not configured.");
                setLoadingFiles(false);
                return;
            }

            if (!background || hard) setLoadingFiles(true);
            setPageError("");

            try {
                // Both explicit refresh controls bypass IndexedDB and request a fresh
                // PostgreSQL-backed metadata rebuild. Keep the last React listing and
                // IndexedDB snapshot intact until the replacement succeeds, so a
                // failed refresh cannot destroy the last usable copy. Hard refresh
                // therefore bypasses, rather than prematurely deleting, the cache.
                const treeUrl = refreshFromPostgres
                    ? `${API_URL}/auth/tree?refresh=true`
                    : `${API_URL}/auth/tree`;
                const treeData = await getJSON(treeUrl, token);
                if (getToken() !== token) return;
                const directoryData = treeData?.directories ?? treeData?.folders;
                const fileData = treeData?.files;

                if (!Array.isArray(directoryData) || !Array.isArray(fileData)) {
                    throw new Error("The server returned an unexpected directory tree response.");
                }

                const allDirectories = directoryData
                    .filter((folder) => folder && typeof folder.path === "string")
                    .map((folder) => ({
                        ...folder, path: normalizeDirectoryPath(folder.path), is_deleted: Boolean(folder.is_deleted ?? folder.deleted_at),
                    }))
                    .filter((folder) => folder.path !== HOME_PATH && folder.path.startsWith(`${HOME_PATH}/`));

                const directoryPathById = new Map();
                for (const folder of directoryData) {
                    if (folder?.id !== undefined && folder?.id !== null && typeof folder.path === "string") {
                        directoryPathById.set(String(folder.id), normalizeDirectoryPath(folder.path));
                    }
                }

                const allFiles = fileData
                    .filter((file) => file && file.name !== ".__folder__")
                    .map((file) => {
                        const storedPath = directoryPathById.get(String(file.directory_id));
                        const path = storedPath ?? file.directory ?? "";
                        const totalPartsValue = file.total_parts
                            ?? file.totalParts
                            ?? file.part_count
                            ?? file.parts_count
                            ?? (Array.isArray(file.links) ? file.links.length : undefined)
                            ?? (Array.isArray(file.flinks) ? file.flinks.length : undefined);
                        const totalParts = totalPartsValue == null ? undefined : Number(totalPartsValue);
                        return {
                            ...file,
                            total_parts: totalParts == null ? undefined : Number(totalParts),
                            directory: displayDirectoryPath(path),
                            is_deleted: Boolean(file.is_deleted ?? file.deleted_at),
                        };
                    });

                const storageTotal = Number(treeData?.storage_used_bytes);
                const fetchedAt = Date.now();
                if (requestVersion !== treeVersionRef.current) return;

                const normalizedMetadata = directoryData
                    .filter((folder) => folder && typeof folder.path === "string")
                    .map((folder) => ({...folder, path: normalizeDirectoryPath(folder.path)}));

                // Ordinary bootstrap returns Home and its immediate children only.
                // Preserve previously cached nested listings, but replace Home and
                // all trash records with the latest server response. Explicit
                // refresh returns the complete PostgreSQL tree and replaces it all.
                let nextFiles = allFiles;
                let nextFolders = allDirectories;
                let nextMetadata = normalizedMetadata;
                let nextLoadedPaths;
                if (refreshFromPostgres) {
                    nextLoadedPaths = new Set(normalizedMetadata.map((directory) => normalizeDirectoryPath(directory.path)));
                } else {
                    const cachedSnapshot = await readDirectoryTreeCache(token);
                    if (getToken() !== token || requestVersion !== treeVersionRef.current) return;
                    const cachedFiles = Array.isArray(cachedSnapshot?.files) ? cachedSnapshot.files : [];
                    const cachedFolders = Array.isArray(cachedSnapshot?.folders) ? cachedSnapshot.folders : [];
                    const cachedMetadata = Array.isArray(cachedSnapshot?.directoryMetadata) ? cachedSnapshot.directoryMetadata : [];
                    const refreshedFileIds = new Set(allFiles
                        .map((file) => file.id ?? file.fid ?? file.file_id)
                        .filter((id) => id != null)
                        .map(String));
                    const refreshedDirectoryIds = new Set(allDirectories
                        .map((directory) => directory.id ?? directory.directory_id)
                        .filter((id) => id != null)
                        .map(String));
                    const refreshedDirectoryPaths = new Set(allDirectories.map((directory) => normalizeDirectoryPath(directory.path)));
                    nextFiles = [
                        ...cachedFiles.filter((file) => !file.is_deleted
                            && normalizeDirectoryPath(file.directory || HOME_PATH) !== HOME_PATH
                            && !refreshedFileIds.has(String(file.id ?? file.fid ?? file.file_id))),
                        ...allFiles,
                    ];
                    nextFolders = [
                        ...cachedFolders.filter((folder) => !folder.is_deleted
                            && parentDirectoryPath(folder.path) !== HOME_PATH
                            && !refreshedDirectoryIds.has(String(folder.id ?? folder.directory_id))
                            && !refreshedDirectoryPaths.has(normalizeDirectoryPath(folder.path))),
                        ...allDirectories,
                    ];
                    nextMetadata = [
                        ...cachedMetadata.filter((directory) => !directory.is_deleted
                            && normalizeDirectoryPath(directory.path) !== HOME_PATH
                            && parentDirectoryPath(directory.path) !== HOME_PATH
                            && !refreshedDirectoryIds.has(String(directory.id ?? directory.directory_id))
                            && !refreshedDirectoryPaths.has(normalizeDirectoryPath(directory.path))),
                        ...normalizedMetadata,
                    ];
                    nextLoadedPaths = new Set(cachedSnapshot?.loadedDirectoryPaths || []);
                    nextLoadedPaths.add(HOME_PATH);
                }

                await writeDirectoryTreeCache(token, {
                    files: nextFiles,
                    folders: nextFolders,
                    directoryMetadata: nextMetadata,
                    loadedDirectoryPaths: [...nextLoadedPaths],
                    storageUsed: Number.isFinite(storageTotal) && storageTotal >= 0 ? storageTotal : null,
                    fetchedAt,
                });
                if (getToken() !== token || requestVersion !== treeVersionRef.current) return;
                cacheAccountRef.current = token;
                loadedDirectoryPathsRef.current = nextLoadedPaths;
                setLoadedDirectoryPaths(nextLoadedPaths);
                setLastSuccessfulFetchAt(fetchedAt);

                // Refresh the count snapshot before React swaps the visible
                // listing, so every discovered nested directory has counts ready
                // before its own listing is fetched.
                writeSessionDirectoryCountsFromRecords(token, nextMetadata);
                setFiles(nextFiles);
                setFolderRecords(nextFolders);
                setDirectoryMetadata(nextMetadata);
                if (Number.isFinite(storageTotal) && storageTotal >= 0) {
                    setStorageUsed(storageTotal);
                }
                setTreeLoaded(true);
                const activePath = normalizeDirectoryPath(currentFolderRef.current || HOME_PATH);
                if (nextLoadedPaths.has(activePath)) setLoadedFolder(currentFolderRef.current || "");
            } catch (error) {
                if (requestVersion === treeVersionRef.current) {
                    if (error.status === 401) {
                        clearDashboardTreeCache(token);
                        if (getToken() === token && endAuthSession(token)) navigateRef.current("/");
                        return;
                    }
                    console.error("Failed to fetch the complete file tree:", error);
                    setPageError(error.message || "Failed to load your files and folders.");
                }
            } finally {
                if (requestVersion === treeVersionRef.current) setLoadingFiles(false);
            }
        })();

        request.refreshFromPostgres = refreshFromPostgres;
        request.hard = hard;
        fullFetchPromiseRef.current = request;
        const clearRequest = () => {
            if (fullFetchPromiseRef.current === request) fullFetchPromiseRef.current = null;
        };
        request.then(clearRequest, clearRequest);
        return request;
    }, []);

    /**
     * Refresh only one directory after a local write (for example, creating a
     * folder or completing an upload). This never walks the rest of the tree.
     */
    const refreshDirectory = useCallback(async (requestedPath, {refreshFromPostgres = false} = {}) => {
        const path = normalizeDirectoryPath(requestedPath);
        const pendingFullFetch = fullFetchPromiseRef.current;
        if (pendingFullFetch) {
            try {
                await pendingFullFetch;
            } catch {
                // Keep the original error visible; the targeted request below may still work.
            }
        }

        const token = getToken();
        if (!token) {
            navigateRef.current("/");
            return;
        }
        if (!API_URL) throw new Error("The API URL is not configured.");

        const requestVersion = treeVersionRef.current;
        const result = await fetchDirectory(path, token, {refreshFromPostgres});
        if (getToken() !== token || requestVersion !== treeVersionRef.current) return;
        setLastSuccessfulFetchAt(Date.now());

        const displayPath = displayDirectoryPath(path);
        const freshFolders = result.directoryRecords
            .filter((folder) => folder && typeof folder.path === "string" && !folder.is_deleted)
            .map((folder) => ({...folder, path: normalizeDirectoryPath(folder.path), is_deleted: false}))
            .filter((folder) => folder.path !== HOME_PATH && parentDirectoryPath(folder.path) === path);
        const freshFiles = result.fileRecords
            .filter((file) => file && ![".__folder__", ".clipboard.json"].includes(file.name))
            .map((file) => ({
                ...file,
                total_parts: file.total_parts
                    ?? file.totalParts
                    ?? file.part_count
                    ?? file.parts_count
                    ?? (Array.isArray(file.links) ? file.links.length : undefined)
                    ?? (Array.isArray(file.flinks) ? file.flinks.length : undefined),
                directory: displayPath,
                is_deleted: false,
            }));

        const refreshedCounts = {
            directory_count: freshFolders.length,
            file_count: freshFiles.length,
        };
        setFolderRecords((current) => [...current.filter((folder) => folder.is_deleted || parentDirectoryPath(folder.path) !== path), ...freshFolders,]);
        setFiles((current) => [...current.filter((file) => file.is_deleted || (file.directory || "") !== displayPath), ...freshFiles,]);
        setDirectoryMetadata((current) => {
            const byPath = new Map(current.map((directory) => [
                normalizeDirectoryPath(directory.path),
                directory,
            ]));
            const parent = byPath.get(path) || {path};
            byPath.set(path, {...parent, ...refreshedCounts});
            for (const folder of freshFolders) {
                byPath.set(normalizeDirectoryPath(folder.path), folder);
            }
            return [...byPath.values()];
        });
        const targetDirectoryId = directoryMetadata.find((directory) => normalizeDirectoryPath(directory.path) === path)?.id
            ?? directoryMetadata.find((directory) => normalizeDirectoryPath(directory.path) === path)?.directory_id
            ?? folderRecords.find((directory) => normalizeDirectoryPath(directory.path) === path)?.id
            ?? folderRecords.find((directory) => normalizeDirectoryPath(directory.path) === path)?.directory_id
            ?? readSessionDirectoryId(token, path);
        if (targetDirectoryId != null) writeSessionDirectoryCounts(token, targetDirectoryId, refreshedCounts, path);
        writeSessionDirectoryCountsFromRecords(token, freshFolders);
        const nextLoadedPaths = new Set(loadedDirectoryPathsRef.current);
        nextLoadedPaths.add(path);
        loadedDirectoryPathsRef.current = nextLoadedPaths;
        setLoadedDirectoryPaths(nextLoadedPaths);
        void fetchMetadata();
    }, [fetchDirectory, fetchMetadata, directoryMetadata, folderRecords]);

    // Each directory is fetched lazily. Its parent listing carries the child's
    // PostgreSQL-maintained counts, so skeletons can render before the child's
    // own contents arrive. Deep links hydrate only the ancestor chain required
    // to reach the requested path, never the rest of the storage hierarchy.
    useEffect(() => {
        let cancelled = false;
        const path = normalizeDirectoryPath(currentFolder || HOME_PATH);
        if (!treeLoaded) return () => { cancelled = true; };
        if (path === HOME_PATH) {
            setLoadedFolder("");
            setLoadingFiles(false);
            return () => { cancelled = true; };
        }

        const token = getToken();
        if (!token) return () => { cancelled = true; };

        (async () => {
            try {
                if (loadedDirectoryPathsRef.current.has(path)) {
                    setLoadedFolder(currentFolder || "");
                    setLoadingFiles(false);
                    return;
                }

                setLoadingFiles(true);
                const ancestors = [];
                let ancestor = parentDirectoryPath(path);
                while (ancestor !== HOME_PATH) {
                    ancestors.unshift(ancestor);
                    ancestor = parentDirectoryPath(ancestor);
                }
                ancestors.unshift(HOME_PATH);

                let refreshedFromPostgres = false;
                for (const ancestorPath of ancestors) {
                    if (loadedDirectoryPathsRef.current.has(ancestorPath)) continue;
                    await refreshDirectory(ancestorPath, {refreshFromPostgres: !refreshedFromPostgres});
                    refreshedFromPostgres = true;
                    if (cancelled || getToken() !== token) return;
                }

                if (!loadedDirectoryPathsRef.current.has(path)) {
                    await refreshDirectory(path, {refreshFromPostgres: !refreshedFromPostgres});
                }
                if (!cancelled && getToken() === token) setLoadedFolder(currentFolder || "");
            } catch (error) {
                if (!cancelled && getToken() === token) {
                    console.warn("Could not load this directory:", error);
                    setPageError(error?.message || "Could not load this directory.");
                    setLoadedFolder(currentFolder || "");
                }
            } finally {
                if (!cancelled && getToken() === token) setLoadingFiles(false);
            }
        })();

        return () => { cancelled = true; };
    }, [currentFolder, treeLoaded, refreshDirectory]);

    // Hydrate the account-scoped IndexedDB snapshot before making a network
    // request. Cached navigation is immediate; the ordinary tree endpoint then
    // reconciles it with the backend's current process-local metadata.
    useEffect(() => {
        let cancelled = false;
        const token = activeToken;
        cacheAccountRef.current = null;
        setFiles([]);
        setFolderRecords([]);
        setDirectoryMetadata([]);
        loadedDirectoryPathsRef.current = new Set();
        setLoadedDirectoryPaths(new Set());
        setStorageUsed(null);
        setLastSuccessfulFetchAt(null);
        setTreeLoaded(false);
        setLoadingFiles(Boolean(token));
        setLoadedFolder(null);

        if (!token) {
            void fetchFiles();
            return () => { cancelled = true; };
        }

        readDirectoryTreeCache(token).then((snapshot) => {
            if (cancelled || getToken() !== token) return;
            if (snapshot && Array.isArray(snapshot.files) && Array.isArray(snapshot.folders)) {
                cacheAccountRef.current = token;
                setFiles(snapshot.files);
                setFolderRecords(snapshot.folders);
                setDirectoryMetadata(Array.isArray(snapshot.directoryMetadata) ? snapshot.directoryMetadata : []);
                const cachedLoadedPaths = new Set(snapshot.loadedDirectoryPaths || []);
                loadedDirectoryPathsRef.current = cachedLoadedPaths;
                setLoadedDirectoryPaths(cachedLoadedPaths);
                setStorageUsed(snapshot.storageUsed ?? null);
                setLastSuccessfulFetchAt(snapshot.fetchedAt ?? null);
                setTreeLoaded(true);
                if (cachedLoadedPaths.has(normalizeDirectoryPath(currentFolderRef.current || HOME_PATH))) {
                    setLoadedFolder(currentFolderRef.current || "");
                }
                setLoadingFiles(false);
            }
            void fetchFiles(false, {background: Boolean(snapshot)});
        }).catch((error) => {
            if (cancelled || getToken() !== token) return;
            console.warn("Could not hydrate the local directory cache:", error);
            void fetchFiles();
        });

        return () => { cancelled = true; };
    }, [fetchFiles, activeToken]);

    // Persist the latest successful tree and all known immediate-child counts.
    // This effect also captures optimistic React updates after local mutations.
    useEffect(() => {
        const token = getToken();
        if (!treeLoaded || !token || cacheAccountRef.current !== token) return;
        writeSessionDirectoryCountsFromRecords(token, directoryMetadata);
        void writeDirectoryTreeCache(token, {
            files,
            folders: folderRecords,
            directoryMetadata,
            loadedDirectoryPaths: [...loadedDirectoryPaths],
            storageUsed,
            fetchedAt: lastSuccessfulFetchAt,
        });
    }, [files, folderRecords, directoryMetadata, loadedDirectoryPaths, storageUsed, lastSuccessfulFetchAt, treeLoaded]);

    // Derive each folder's apparent size from unique file records in that
    // subtree. The same file can be present in overlapping cached directory
    // responses, so de-duplicate by its stable database ID before summing.
    // Size fields are byte counts; never add a converted/display-formatted size.
    const folders = useMemo(() => folderRecords.map((folder) => {
        const path = normalizeDirectoryPath(folder.path);
        const prefix = `${path}/`;
        const seenFiles = new Set();
        const totalSize = files.reduce((total, file, index) => {
            if (!file || file.name === ".__folder__") return total;

            const directory = normalizeDirectoryPath(file.directory || HOME_PATH);
            if (!(directory === path || directory.startsWith(prefix))) return total;
            if (!folder.is_deleted && file.is_deleted) return total;

            const identity = file.id ?? file.fid ?? file.file_id;
            const key = identity !== undefined && identity !== null ? `id:${identity}` : `path:${directory}/${file.name ?? ""}:${file.modified_at ?? ""}:${index}`;
            if (seenFiles.has(key)) return total;
            seenFiles.add(key);

            const rawSize = file.size_bytes ?? file.file_size_bytes ?? file.size ?? file.file_size ?? 0;
            const size = Number(rawSize);
            return Number.isFinite(size) && size > 0 ? total + size : total;
        }, 0);

        return {...folder, total_size_bytes: totalSize};
    }), [folderRecords, files]);

    const currentDirectoryPath = normalizeDirectoryPath(currentFolder || HOME_PATH);
    // Read sessionStorage synchronously so explicit refreshes can render from
    // the last successful count snapshot without waiting for IndexedDB or SQL.
    const skeletonCounts = useMemo(() => {
        const record = directoryMetadata.find((directory) =>
            normalizeDirectoryPath(directory.path) === currentDirectoryPath
        );
        const token = getToken();
        const directoryId = record?.id
            ?? record?.directory_id
            ?? folderRecords.find((folder) => normalizeDirectoryPath(folder.path) === currentDirectoryPath)?.id
            ?? readSessionDirectoryId(token, currentDirectoryPath);
        const previous = readSessionDirectoryCounts(token, directoryId, currentDirectoryPath);
        // The session snapshot is the explicit-refresh skeleton source. Prefer
        // it over potentially stale React metadata, then fall back to metadata
        // when this directory has never had a session snapshot.
        const directoryCount = Number(previous?.directory_count ?? record?.directory_count ?? 0);
        const fileCount = Number(previous?.file_count ?? record?.file_count ?? 0);
        return {
            directory_count: Number.isSafeInteger(directoryCount) && directoryCount >= 0 ? directoryCount : 0,
            file_count: Number.isSafeInteger(fileCount) && fileCount >= 0 ? fileCount : 0,
            known: Boolean(record || previous),
        };
    }, [directoryMetadata, folderRecords, currentDirectoryPath]);

    return {
        files,
        setFiles,
        folders,
        setFolders: setFolderRecords,
        storageUsed,
        skeletonCounts,
        loadingFiles: loadingFiles
            || (treeLoaded && !loadedDirectoryPaths.has(normalizeDirectoryPath(currentFolder || HOME_PATH)))
            || (treeLoaded && loadedFolder !== (currentFolder || "")),
        loadedFolder,
        pageError,
        setPageError,
        fetchFiles,
        refreshDirectory,
    };
}
