import {useCallback, useEffect, useMemo, useRef, useState} from "react";
import {API_URL} from "../constants.js";
import {endAuthSession, getToken} from "../utils.js";
import {parsePreviewAssetBatch, selectPreviewAssetBatch} from "./previewAssetBatch.js";
import {
    readPersistedDirectoryCounts,
    readPersistedDirectoryId,
    readPersistedFavoriteCounts,
    writePersistedFavoriteCounts,
    writePersistedDirectoryCounts,
    writePersistedDirectoryCountsFromRecords,
} from "../directoryCache.js";

const HOME_PATH = "/home";

// File and folder listings are never cached locally. PostgreSQL is authoritative.
export function clearDashboardTreeCache() {
    return Promise.resolve(false);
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

const DASHBOARD_TREE_REQUEST_TIMEOUT_MS = 45000;

async function getJSON(url, token) {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(
        () => controller.abort(),
        DASHBOARD_TREE_REQUEST_TIMEOUT_MS,
    );

    try {
        const response = await fetch(url, {
            headers: {Authorization: `Bearer ${token}`},
            cache: "no-store",
            signal: controller.signal,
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
    } catch (error) {
        if (error?.name === "AbortError") {
            throw new Error(
                "Loading your files and favorites timed out after 45 seconds. Check that the backend is reachable, then retry.",
                {cause: error},
            );
        }
        throw error;
    } finally {
        window.clearTimeout(timeoutId);
    }
}

/**
 * Owns the account's lazily hydrated directory listings. Initial bootstrap
 * loads Home only; each uncached nested path is fetched when it is opened.
 * Explicit refresh deliberately rebuilds the complete tree from PostgreSQL.
 */
export default function useDashboardData(currentFolder, navigate) {
    const [files, setFiles] = useState([]);
    const [folderRecords, setFolderRecords] = useState([]);
    const [favoriteFiles, setFavoriteFiles] = useState([]);
    const [favoriteFolders, setFavoriteFolders] = useState([]);
    const [favoriteSkeletonCounts, setFavoriteSkeletonCounts] = useState(() =>
        readPersistedFavoriteCounts(getToken()) ?? {file_count: 0, folder_count: 0, known: false}
    );
    const [directoryMetadata, setDirectoryMetadata] = useState([]);
    const [storageUsed, setStorageUsed] = useState(null);
    const [treeLoaded, setTreeLoaded] = useState(false);
    const [loadingFiles, setLoadingFiles] = useState(true);
    const [loadedFolder, setLoadedFolder] = useState(null);
    const [pageError, setPageError] = useState("");
    const currentFolderRef = useRef(currentFolder);
    const navigateRef = useRef(navigate);
    const fullFetchPromiseRef = useRef(null);
    const treeVersionRef = useRef(0);
    const loadedDirectoryPathsRef = useRef(new Set());
    const directoryMetadataRef = useRef(directoryMetadata);
    const folderRecordsRef = useRef(folderRecords);
    const previewObjectUrlsRef = useRef(new Set());
    // Object URLs are cached for the browser session. Metadata streams feed one
    // sequential, 16-file batch queue for both thumbnails and video montages.
    const previewAssetCacheRef = useRef(new Map());
    const previewBatchQueueRef = useRef(null);
    const previewPriorityFileIdsRef = useRef(new Set());
    const completedPreviewDirectoriesRef = useRef(new Set());
    const previewStreamControllerRef = useRef(null);
    const activeToken = getToken();
    const previewCacheTokenRef = useRef(activeToken);
    currentFolderRef.current = currentFolder;
    navigateRef.current = navigate;
    directoryMetadataRef.current = directoryMetadata;
    folderRecordsRef.current = folderRecords;

    useEffect(() => {
        if (previewCacheTokenRef.current === activeToken) return;
        previewCacheTokenRef.current = activeToken;
        for (const objectUrl of previewObjectUrlsRef.current) URL.revokeObjectURL(objectUrl);
        previewObjectUrlsRef.current.clear();
        previewAssetCacheRef.current.clear();
        previewBatchQueueRef.current = null;
        previewPriorityFileIdsRef.current.clear();
        completedPreviewDirectoriesRef.current.clear();
        previewStreamControllerRef.current?.abort();
        previewStreamControllerRef.current = null;
    }, [activeToken]);

    useEffect(() => () => {
        for (const objectUrl of previewObjectUrlsRef.current) URL.revokeObjectURL(objectUrl);
        previewObjectUrlsRef.current.clear();
        previewAssetCacheRef.current.clear();
        previewBatchQueueRef.current = null;
        previewPriorityFileIdsRef.current.clear();
        completedPreviewDirectoriesRef.current.clear();
        previewStreamControllerRef.current?.abort();
    }, []);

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
    const fetchDirectory = useCallback(async (directoryPath, token) => {
        const path = normalizeDirectoryPath(directoryPath);
        const data = await getJSON(`${API_URL}/auth/directory?directory=${encodeURIComponent(path)}`, token);
        const {directoryRecords, fileRecords} = directoryResponseParts(data);
        return {path, directoryRecords, fileRecords, metadata: data?.metadata ?? null};
    }, []);

    /** Fetch the complete tree and account storage total in one API request. */
    const fetchFiles = useCallback((refreshFromPostgres = false, {background = false} = {}) => {
        // Show the previous persistent-count skeleton immediately, even when
        // an initial cache hydration/tree request is already in flight.
        if (refreshFromPostgres) {
            setLoadingFiles(true);
            setTreeLoaded(false);
        }

        // Share an in-flight request when React StrictMode re-runs the mount effect.
        // An explicit database refresh must run after an already-started cache read.
        const pendingFetch = fullFetchPromiseRef.current;
        if (pendingFetch) {
            if (!refreshFromPostgres || pendingFetch.refreshFromPostgres) return pendingFetch;
            return pendingFetch.catch(() => {}).then(() => fetchFiles(refreshFromPostgres, {background}));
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

            if (!background) setLoadingFiles(true);
            setPageError("");

            try {
                // Always rebuild the complete listing from PostgreSQL. The response
                // replaces React state only after the fresh database read succeeds.
                const treeData = await getJSON(`${API_URL}/auth/tree?refresh=true`, token);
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

                const favoriteDirectoryData = Array.isArray(treeData?.favorite_directories)
                    ? treeData.favorite_directories
                    : allDirectories.filter(folder => Boolean(folder.favorite) && !folder.is_deleted);
                const nextFavoriteFolders = favoriteDirectoryData
                    .filter(folder => folder && typeof folder.path === "string" && folder.favorite && !folder.is_deleted)
                    .map(folder => ({...folder, path: normalizeDirectoryPath(folder.path), is_deleted: false}));

                const favoriteFileData = Array.isArray(treeData?.favorite_files)
                    ? treeData.favorite_files
                    : allFiles.filter(file => Boolean(file.favorite) && !file.is_deleted);
                const nextFavoriteFiles = favoriteFileData
                    .filter(file => file && file.favorite && !file.is_deleted
                        && ![".clipboard.json", ".__folder__"].includes(file.name))
                    .map(file => {
                        const storedPath = directoryPathById.get(String(file.directory_id));
                        return {
                            ...file,
                            directory: displayDirectoryPath(storedPath ?? file.directory ?? ""),
                            is_deleted: false,
                        };
                    });

                const rawFavoriteFileCount = Number(
                    treeData?.statistics?.favorites?.file_count ?? treeData?.favorite_file_count
                );
                const rawFavoriteFolderCount = Number(
                    treeData?.statistics?.favorites?.directory_count ?? treeData?.favorite_folder_count
                );
                const nextFavoriteCounts = {
                    file_count: Number.isSafeInteger(rawFavoriteFileCount) && rawFavoriteFileCount >= 0
                        ? rawFavoriteFileCount : nextFavoriteFiles.length,
                    folder_count: Number.isSafeInteger(rawFavoriteFolderCount) && rawFavoriteFolderCount >= 0
                        ? rawFavoriteFolderCount : nextFavoriteFolders.length,
                    known: true,
                };

                const storageTotal = Number(treeData?.storage_used_bytes);
                if (requestVersion !== treeVersionRef.current) return;

                const homeStatistics = treeData?.statistics?.home || {};
                const normalizedMetadata = directoryData
                    .filter((folder) => folder && typeof folder.path === "string")
                    .map((folder) => {
                        const normalizedPath = normalizeDirectoryPath(folder.path);
                        return normalizedPath === HOME_PATH ? {
                            ...folder,
                            path: normalizedPath,
                            directory_count: Number(homeStatistics.directory_count ?? folder.directory_count ?? 0),
                            file_count: Number(homeStatistics.file_count ?? folder.file_count ?? 0),
                        } : {...folder, path: normalizedPath};
                    });

                // Replace the complete React listing with the latest PostgreSQL result.
                const nextFiles = allFiles;
                const nextFolders = allDirectories;
                const nextMetadata = normalizedMetadata;
                const nextLoadedPaths = new Set(normalizedMetadata.map((directory) => normalizeDirectoryPath(directory.path)));

                if (getToken() !== token || requestVersion !== treeVersionRef.current) return;
                loadedDirectoryPathsRef.current = nextLoadedPaths;

                // Refresh the count snapshot before React swaps the visible
                // listing, so every discovered nested directory has counts ready
                // before its own listing is fetched.
                writePersistedDirectoryCountsFromRecords(token, nextMetadata);
                setFiles(nextFiles);
                setFolderRecords(nextFolders);
                setFavoriteFiles(nextFavoriteFiles);
                setFavoriteFolders(nextFavoriteFolders);
                setFavoriteSkeletonCounts(nextFavoriteCounts);
                writePersistedFavoriteCounts(token, nextFavoriteCounts);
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
        fullFetchPromiseRef.current = request;
        const clearRequest = () => {
            if (fullFetchPromiseRef.current === request) fullFetchPromiseRef.current = null;
        };
        request.then(clearRequest, clearRequest);
        return request;
    }, []);

    /**
     * Refresh one directory from PostgreSQL after navigation or a local write.
     */
    const refreshDirectory = useCallback(async (requestedPath, options = {}) => {
        const forcePreviewRefresh = Boolean(options?.forcePreviewRefresh);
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
        const result = await fetchDirectory(path, token);
        if (getToken() !== token || requestVersion !== treeVersionRef.current) return;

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
        setFiles((current) => {
            const existingById = new Map(current
                .filter((file) => file?.id != null)
                .map((file) => [String(file.id), file]));
            const mergedFreshFiles = freshFiles.map((file) => {
                const previous = existingById.get(String(file.id));
                if (!previous) return file;

                // Directory refreshes update the listing before the preview
                // metadata stream arrives. Keep already-loaded preview state so
                // revisiting a directory never blanks thumbnails/video previews.
                return {
                    ...previous,
                    ...file,
                    preview: file.preview ?? previous.preview,
                    preview_processing: file.preview_processing ?? previous.preview_processing,
                    preview_assets: {
                        ...(previous.preview_assets || {}),
                        ...(file.preview_assets || {}),
                    },
                };
            });
            return [
                ...current.filter((file) => file.is_deleted || (file.directory || "") !== displayPath),
                ...mergedFreshFiles,
            ];
        });
        setDirectoryMetadata((current) => {
            const byPath = new Map(current.map((directory) => [
                normalizeDirectoryPath(directory.path),
                directory,
            ]));
            const parent = byPath.get(path) || {path};
            byPath.set(path, {
                ...parent,
                ...refreshedCounts,
                metadata: result.metadata ?? parent.metadata ?? null,
            });
            for (const folder of freshFolders) {
                byPath.set(normalizeDirectoryPath(folder.path), folder);
            }
            return [...byPath.values()];
        });
        const targetDirectoryId = directoryMetadataRef.current.find((directory) => normalizeDirectoryPath(directory.path) === path)?.id
            ?? directoryMetadataRef.current.find((directory) => normalizeDirectoryPath(directory.path) === path)?.directory_id
            ?? folderRecordsRef.current.find((directory) => normalizeDirectoryPath(directory.path) === path)?.id
            ?? folderRecordsRef.current.find((directory) => normalizeDirectoryPath(directory.path) === path)?.directory_id
            ?? readPersistedDirectoryId(token, path);
        if (targetDirectoryId != null) writePersistedDirectoryCounts(token, targetDirectoryId, refreshedCounts, path);

        // Preview metadata is read once per directory per browser session.
        // It is immutable in normal use, so navigation must not keep asking the
        // backend whether thumbnails changed. An unfinished stream is retried.
        const previewDirectoryKey = String(targetDirectoryId ?? path);
        if (forcePreviewRefresh) {
            completedPreviewDirectoriesRef.current.delete(previewDirectoryKey);
        }
        const shouldLoadPreviewMetadata = forcePreviewRefresh
            || !completedPreviewDirectoriesRef.current.has(previewDirectoryKey);
        if (shouldLoadPreviewMetadata) {
            // Stop only an unfinished previous stream. Asset downloads themselves
            // are deliberately independent and survive directory navigation.
            previewStreamControllerRef.current?.abort();
        }
        const streamController = new AbortController();
        const previewAssetRequests = new Map();
        const priorityFileIds = previewPriorityFileIdsRef.current;
        let previewGeneration = Math.max(0, Number(result.metadata?.generation || 0));
        const batchQueue = {
            requests: previewAssetRequests,
            forceFlushRequested: false,
            inFlight: null,
            activeFileIds: new Set(),
            flush: null,
        };
        previewBatchQueueRef.current = batchQueue;
        if (shouldLoadPreviewMetadata) previewStreamControllerRef.current = streamController;
        if (shouldLoadPreviewMetadata
            && targetDirectoryId != null
            && Number(result.metadata?.schema_version || 0) >= 2
            && ["ready", "processing", "failed"].includes(String(result.metadata?.status || ""))
            && Array.isArray(result.metadata?.archives)) {
            void (async () => {
                let reader = null;
                try {
                    const loadPreviewAssetBatch = async (batch) => {
                        if (!batch.length || streamController.signal.aborted
                            || getToken() !== token || requestVersion !== treeVersionRef.current) return;

                        const requestsById = new Map(batch.map((item) => [item.fileId, item]));
                        const response = await fetch(
                            `${API_URL}/auth/directory/${encodeURIComponent(targetDirectoryId)}/metadata/assets/batch`,
                            {
                                method: "POST",
                                headers: {
                                    Authorization: `Bearer ${token}`,
                                    "Content-Type": "application/json",
                                },
                                body: JSON.stringify({
                                    file_ids: batch.map((item) => Number(item.fileId)),
                                    asset_names: ["thumbnail", "video_preview"],
                                    generation: previewGeneration,
                                }),
                                cache: "no-store",
                                signal: streamController.signal,
                            }
                        );
                        if (response.status === 401) {
                            const error = new Error("Your session has expired. Please sign in again.");
                            error.status = 401;
                            throw error;
                        }
                        if (response.status === 413 && batch.length > 1) {
                            // A rare large montage batch is split without failing the
                            // directory stream. Normal batches remain one request/16 files.
                            const midpoint = Math.ceil(batch.length / 2);
                            await loadPreviewAssetBatch(batch.slice(0, midpoint));
                            await loadPreviewAssetBatch(batch.slice(midpoint));
                            return;
                        }
                        if (!response.ok) {
                            throw new Error(`Preview asset batch request failed (${response.status}).`);
                        }

                        let parsedAssets = [];
                        try {
                            parsedAssets = parsePreviewAssetBatch(
                                await response.arrayBuffer(),
                                previewGeneration,
                                requestsById,
                            );
                        } catch (error) {
                            console.warn("Preview batch decoding failed; retrying individual assets:", error);
                        }
                        const receivedAssetKeys = new Set(parsedAssets.map((asset) => asset.key));
                        for (const item of batch) {
                            for (const [assetName, url] of [
                                ["thumbnail", item.thumbnailUrl],
                                ["video_preview", item.videoPreviewUrl],
                            ]) {
                                const key = `${item.fileId}:${assetName}`;
                                if (!url || receivedAssetKeys.has(key)) continue;
                                try {
                                    const fallbackResponse = await fetch(url, {
                                        headers: {Authorization: `Bearer ${token}`},
                                        cache: "no-store",
                                        signal: streamController.signal,
                                    });
                                    if (!fallbackResponse.ok) continue;
                                    const payload = new Uint8Array(await fallbackResponse.arrayBuffer());
                                    if (!payload.byteLength) continue;
                                    parsedAssets.push({
                                        key,
                                        fileId: item.fileId,
                                        assetName,
                                        url,
                                        contentType: fallbackResponse.headers.get("content-type")
                                            || (assetName === "video_preview" ? "video/mp4" : "image/webp"),
                                        bytes: payload,
                                    });
                                    receivedAssetKeys.add(key);
                                } catch (error) {
                                    if (error?.name === "AbortError") throw error;
                                    console.warn(`Could not load ${assetName} for file ${item.fileId}:`, error);
                                }
                            }
                        }
                        const loadedAssets = new Map();
                        for (const asset of parsedAssets) {
                            const objectUrl = URL.createObjectURL(new Blob(
                                [asset.bytes], {type: asset.contentType}
                            ));
                            previewAssetCacheRef.current.set(asset.url, objectUrl);
                            previewObjectUrlsRef.current.add(objectUrl);
                            loadedAssets.set(asset.key, {
                                objectUrl, url: asset.url, assetName: asset.assetName,
                            });
                        }

                        if (getToken() !== token || streamController.signal.aborted
                            || requestVersion !== treeVersionRef.current) {
                            for (const loaded of loadedAssets.values()) {
                                URL.revokeObjectURL(loaded.objectUrl);
                                previewObjectUrlsRef.current.delete(loaded.objectUrl);
                                previewAssetCacheRef.current.delete(loaded.url);
                            }
                            return;
                        }

                        const batchFileIds = new Set(batch.map((item) => String(item.fileId)));
                        setFiles((current) => current.map((item) => {
                            if (!batchFileIds.has(String(item.id))) return item;
                            let nextAssets = null;
                            for (const assetName of ["thumbnail", "video_preview"]) {
                                const loaded = loadedAssets.get(`${String(item.id)}:${assetName}`);
                                if (!loaded) continue;
                                const currentGeneration = Number(item.preview_assets?.generation || 0);
                                if (currentGeneration && currentGeneration !== previewGeneration) continue;
                                if (!nextAssets) nextAssets = {...(item.preview_assets || {})};
                                nextAssets[assetName] = loaded.objectUrl;
                                nextAssets[`${assetName}_url`] = loaded.url;
                                nextAssets.generation = previewGeneration;
                            }
                            return nextAssets ? {...item, preview_assets: nextAssets} : item;
                        }));
                    };

                    batchQueue.flush = async (force = false) => {
                        if (force) batchQueue.forceFlushRequested = true;
                        if (batchQueue.inFlight) return batchQueue.inFlight;

                        batchQueue.inFlight = (async () => {
                            while (
                                batchQueue.requests.size > 0
                                && (batchQueue.forceFlushRequested || batchQueue.requests.size >= 16)
                                && !streamController.signal.aborted
                                && getToken() === token
                                && requestVersion === treeVersionRef.current
                            ) {
                                batchQueue.forceFlushRequested = false;
                                const batch = selectPreviewAssetBatch(
                                    batchQueue.requests, priorityFileIds, 16
                                );
                                if (!batch.length) break;
                                for (const item of batch) {
                                    batchQueue.requests.delete(item.fileId);
                                    priorityFileIds.delete(item.fileId);
                                    batchQueue.activeFileIds.add(item.fileId);
                                }
                                try {
                                    await loadPreviewAssetBatch(batch);
                                } finally {
                                    for (const item of batch) batchQueue.activeFileIds.delete(item.fileId);
                                }
                            }
                        })();

                        try {
                            await batchQueue.inFlight;
                        } finally {
                            batchQueue.inFlight = null;
                        }
                    };

                    const response = await fetch(
                        `${API_URL}/auth/directory/${encodeURIComponent(targetDirectoryId)}/metadata/stream`,
                        {headers: {Authorization: `Bearer ${token}`}, cache: "no-store", signal: streamController.signal}
                    );
                    if (response.status === 401) {
                        const error = new Error("Your session has expired. Please sign in again.");
                        error.status = 401;
                        throw error;
                    }
                    if (!response.ok || !response.body) {
                        throw new Error(`Directory preview stream failed (${response.status}).`);
                    }
                    reader = response.body.getReader();
                    const decoder = new TextDecoder();
                    let buffer = "";
                    while (true) {
                        if (streamController.signal.aborted || getToken() !== token || requestVersion !== treeVersionRef.current) {
                            await reader.cancel();
                            return;
                        }
                        const {value, done} = await reader.read();
                        if (done) break;
                        buffer += decoder.decode(value, {stream: true});
                        const lines = buffer.split("\n");
                        buffer = lines.pop() || "";
                        for (const line of lines) {
                            if (!line) continue;
                            let event;
                            try { event = JSON.parse(line); } catch { continue; }
                            if (event.type === "error") {
                                throw new Error(event.message || "Directory preview metadata could not be loaded.");
                            }
                            if (event.type === "preview_job") {
                                setFiles((current) => current.map((item) =>
                                    String(item.id) === String(event.file_id)
                                        ? {...item, preview_processing: {
                                            status: String(event.status || "processing"),
                                            message: String(event.message || ""),
                                            generation: Number(event.generation) || 0,
                                        }}
                                        : item
                                ));
                            } else if (event.type === "directory_metadata") {
                                const announcedGeneration = Number(event.generation);
                                if (Number.isSafeInteger(announcedGeneration) && announcedGeneration >= 0) {
                                    previewGeneration = announcedGeneration;
                                }
                                const stats = event.statistics || {};
                                const counts = {
                                    directory_count: Math.max(0, Number(stats.total_directories) || 0),
                                    file_count: Math.max(0, Number(stats.total_files) || 0),
                                };
                                setDirectoryMetadata((current) => current.map((item) =>
                                    normalizeDirectoryPath(item.path) === path ? {...item, ...counts} : item
                                ));
                                writePersistedDirectoryCounts(token, targetDirectoryId, counts, path);
                            } else if (event.type === "file_metadata") {
                                const assets = event.assets || {};
                                const fileId = String(event.file_id);
                                const announcedGeneration = Number(event.generation);
                                if (Number.isSafeInteger(announcedGeneration) && announcedGeneration >= 0) {
                                    previewGeneration = announcedGeneration;
                                }
                                const fileGeneration = previewGeneration;
                                const record = event.metadata || {};
                                const assetBase = `${API_URL}/auth/directory/${encodeURIComponent(targetDirectoryId)}/metadata/assets/${encodeURIComponent(fileId)}`;
                                const thumbnailUrl = assets.thumbnail
                                    ? `${API_URL}${assets.thumbnail}`
                                    : record.thumbnail ? `${assetBase}/thumbnail?generation=${fileGeneration}` : null;
                                const videoPreviewUrl = assets.video_preview
                                    ? `${API_URL}${assets.video_preview}`
                                    : record.video_preview ? `${assetBase}/video_preview?generation=${fileGeneration}` : null;
                                setFiles((current) => current.map((item) =>
                                    String(item.id) === String(event.file_id)
                                        ? {
                                            ...item,
                                            preview: {
                                                ...record,
                                                text_preview_content: event.text_preview_content ?? null,
                                            },
                                            preview_processing: item.preview_processing
                                                && fileGeneration <= Number(item.preview_processing.generation || 0)
                                                ? item.preview_processing : null,
                                            preview_assets: {
                                                ...(item.preview_assets || {}),
                                                thumbnail: item.preview_assets?.thumbnail_url === thumbnailUrl
                                                    && Number(item.preview_assets?.generation || fileGeneration) === fileGeneration
                                                    ? item.preview_assets.thumbnail : null,
                                                thumbnail_url: thumbnailUrl,
                                                video_preview: item.preview_assets?.video_preview_url === videoPreviewUrl
                                                    && Number(item.preview_assets?.generation || fileGeneration) === fileGeneration
                                                    ? item.preview_assets.video_preview : null,
                                                video_preview_url: videoPreviewUrl,
                                                generation: fileGeneration,
                                            },
                                        }
                                        : item
                                ));
                                const cachedThumbnail = thumbnailUrl
                                    ? previewAssetCacheRef.current.get(thumbnailUrl) : null;
                                const cachedVideoPreview = videoPreviewUrl
                                    ? previewAssetCacheRef.current.get(videoPreviewUrl) : null;
                                if (cachedThumbnail || cachedVideoPreview) {
                                    setFiles((current) => current.map((item) => String(item.id) === fileId
                                        ? {...item, preview_assets: {
                                            ...(item.preview_assets || {}),
                                            ...(cachedThumbnail ? {thumbnail: cachedThumbnail} : {}),
                                            ...(cachedVideoPreview ? {video_preview: cachedVideoPreview} : {}),
                                        }}
                                        : item
                                    ));
                                }

                                const needsThumbnail = thumbnailUrl && !cachedThumbnail;
                                const needsVideoPreview = videoPreviewUrl && !cachedVideoPreview;
                                if (needsThumbnail || needsVideoPreview) {
                                    const isPriority = priorityFileIds.has(fileId);
                                    batchQueue.requests.set(fileId, {
                                        fileId,
                                        thumbnailUrl,
                                        videoPreviewUrl,
                                        priority: isPriority,
                                    });
                                    if (isPriority) {
                                        priorityFileIds.delete(fileId);
                                        await batchQueue.flush(true);
                                    } else if (batchQueue.requests.size >= 16) {
                                        await batchQueue.flush(false);
                                    }
                                }
                            }
                        }
                    }
                    const finalLine = buffer.trim();
                    if (finalLine && !streamController.signal.aborted) {
                        try {
                            const finalEvent = JSON.parse(finalLine);
                            if (finalEvent.type === "error") {
                                throw new Error(finalEvent.message || "Directory preview metadata could not be loaded.");
                            }
                            if (finalEvent.type === "directory_metadata") {
                                const stats = finalEvent.statistics || {};
                                const counts = {
                                    directory_count: Math.max(0, Number(stats.total_directories) || 0),
                                    file_count: Math.max(0, Number(stats.total_files) || 0),
                                };
                                setDirectoryMetadata((current) => current.map((item) =>
                                    normalizeDirectoryPath(item.path) === path ? {...item, ...counts} : item
                                ));
                                writePersistedDirectoryCounts(token, targetDirectoryId, counts, path);
                            }
                        } catch (error) {
                            if (error instanceof SyntaxError) {
                                console.warn("Ignoring malformed final directory preview event.");
                            } else {
                                throw error;
                            }
                        }
                    }

                    // Flush the last partial group (1-15 files) after the stream ends.
                    while (batchQueue.requests.size > 0
                        && !streamController.signal.aborted
                        && getToken() === token
                        && requestVersion === treeVersionRef.current) {
                        await batchQueue.flush(true);
                    }

                    if (!streamController.signal.aborted && getToken() === token
                        && requestVersion === treeVersionRef.current) {
                        completedPreviewDirectoriesRef.current.add(previewDirectoryKey);
                    }
                } catch (error) {
                    if (error?.name !== "AbortError") {
                        if (error.status === 401) {
                            clearDashboardTreeCache(token);
                            if (getToken() === token && endAuthSession(token)) navigateRef.current("/");
                        } else {
                            console.warn("Directory preview metadata stream failed:", error);
                        }
                    }
                } finally {
                    reader?.releaseLock?.();
                    if (previewStreamControllerRef.current === streamController) {
                        previewStreamControllerRef.current = null;
                    }
                    if (previewBatchQueueRef.current === batchQueue) {
                        previewPriorityFileIdsRef.current.clear();
                        previewBatchQueueRef.current = null;
                    }
                }
            })();
        }
        writePersistedDirectoryCountsFromRecords(token, freshFolders);
        const nextLoadedPaths = new Set(loadedDirectoryPathsRef.current);
        nextLoadedPaths.add(path);
        loadedDirectoryPathsRef.current = nextLoadedPaths;
        void fetchMetadata();
    }, [fetchDirectory, fetchMetadata]);

    useEffect(() => {
        if (!files.some((file) => file?.preview_processing?.status === "processing")) return undefined;
        const path = normalizeDirectoryPath(currentFolder || HOME_PATH);
        const timer = window.setInterval(() => {
            if (loadedDirectoryPathsRef.current.has(path)) {
                void refreshDirectory(path).catch((error) => {
                    if (error?.status !== 401) console.warn("Could not refresh pending directory previews:", error);
                });
            }
        }, 5000);
        return () => window.clearInterval(timer);
    }, [files, currentFolder, refreshDirectory]);

    // The complete metadata tree is already warm after login. On navigation,
    // fetch only the active directory from the process cache and stream its
    // directory-scoped preview archive; this does not rebuild the account cache.
    useEffect(() => {
        if (!treeLoaded) return;
        const path = normalizeDirectoryPath(currentFolder || HOME_PATH);
        if (!loadedDirectoryPathsRef.current.has(path)) return;
        void refreshDirectory(path).catch((error) => {
            if (error.status === 401) {
                const token = getToken();
                clearDashboardTreeCache(token);
                if (getToken() === token && endAuthSession(token)) navigateRef.current("/");
                return;
            }
            console.warn("Could not load the active directory preview metadata:", error);
        });
    }, [currentFolder, treeLoaded, refreshDirectory]);

    useEffect(() => {
        if (!treeLoaded) return;
        setLoadedFolder(currentFolder || "");
        setLoadingFiles(false);
    }, [currentFolder, treeLoaded]);

    // Every dashboard mount starts with an empty listing and fetches the complete
    // current tree from PostgreSQL. IndexedDB is deliberately not consulted.
    useEffect(() => {
        const token = activeToken;
        setFiles([]);
        setFolderRecords([]);
        setFavoriteFiles([]);
        setFavoriteFolders([]);
        setDirectoryMetadata([]);
        loadedDirectoryPathsRef.current = new Set();
        setStorageUsed(null);
        setTreeLoaded(false);
        setLoadingFiles(Boolean(token));
        setLoadedFolder(null);
        void fetchFiles(true);
    }, [fetchFiles, activeToken]);

    // Keep only lightweight skeleton counts in localStorage. File/folder
    // records themselves are never persisted as a local cache.
    useEffect(() => {
        const token = getToken();
        if (treeLoaded && token) writePersistedDirectoryCountsFromRecords(token, directoryMetadata);
    }, [directoryMetadata, treeLoaded]);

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
    // Read localStorage synchronously so explicit refreshes can render from
    // the last successful count snapshot without waiting for IndexedDB or SQL.
    const skeletonCounts = useMemo(() => {
        const record = directoryMetadata.find((directory) =>
            normalizeDirectoryPath(directory.path) === currentDirectoryPath
        );
        const token = getToken();
        const directoryId = record?.id
            ?? record?.directory_id
            ?? folderRecords.find((folder) => normalizeDirectoryPath(folder.path) === currentDirectoryPath)?.id
            ?? readPersistedDirectoryId(token, currentDirectoryPath);
        const previous = readPersistedDirectoryCounts(token, directoryId, currentDirectoryPath);
        // The persistent snapshot is the explicit-refresh skeleton source. Prefer
        // it over potentially stale React metadata, then fall back to metadata
        // when this directory has never had a persistent snapshot.
        const directoryCount = Number(previous?.directory_count ?? record?.directory_count ?? 0);
        const fileCount = Number(previous?.file_count ?? record?.file_count ?? 0);
        return {
            directory_count: Number.isSafeInteger(directoryCount) && directoryCount >= 0 ? directoryCount : 0,
            file_count: Number.isSafeInteger(fileCount) && fileCount >= 0 ? fileCount : 0,
            known: Boolean(record || previous),
        };
    }, [directoryMetadata, folderRecords, currentDirectoryPath]);

    const loadVideoPreview = useCallback((file) => {
        // Hover promotes this file into the next background batch. The montage
        // bytes are fetched before hover; the grid video element still plays only
        // while the pointer is over the card.
        const fileId = String(file?.id ?? "");
        if (!fileId || !file?.preview_assets?.video_preview_url
            || file?.preview_assets?.video_preview) return;

        const queue = previewBatchQueueRef.current;
        if (queue?.activeFileIds.has(fileId)) {
            // This file is already downloading in the current batch.
            previewPriorityFileIdsRef.current.delete(fileId);
            return;
        }
        previewPriorityFileIdsRef.current.add(fileId);
        if (queue?.requests.has(fileId)) {
            queue.requests.get(fileId).priority = true;
            void queue.flush(true).catch((error) => {
                if (error?.name !== "AbortError") {
                    console.warn("Could not prioritize the hovered video preview:", error);
                }
            });
        }
    }, []);

    return {
        files,
        setFiles,
        favoriteFiles,
        setFavoriteFiles,
        favoriteFolders,
        setFavoriteFolders,
        favoriteSkeletonCounts,
        setFavoriteSkeletonCounts,
        folders,
        setFolders: setFolderRecords,
        storageUsed,
        skeletonCounts,
        loadingFiles: loadingFiles
            || (treeLoaded && loadedFolder !== (currentFolder || "")),
        loadedFolder,
        pageError,
        setPageError,
        fetchFiles,
        refreshDirectory,
        loadVideoPreview,
    };
}
