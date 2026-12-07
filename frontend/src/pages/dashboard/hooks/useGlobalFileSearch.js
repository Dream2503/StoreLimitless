import {useEffect, useState} from "react";
import {API_URL} from "../constants.js";
import {getToken} from "../utils.js";

/** Search all account directories through the API without preloading the storage tree. */
export default function useGlobalFileSearch(searchQuery, activeTab) {
    const query = searchQuery.trim();
    const [searchResults, setSearchResults] = useState([]);
    const [folderSearchResults, setFolderSearchResults] = useState([]);
    const [searchLoading, setSearchLoading] = useState(false);
    const [searchError, setSearchError] = useState("");

    useEffect(() => {
        if (!query) {
            setSearchResults([]);
            setFolderSearchResults([]);
            setSearchLoading(false);
            setSearchError("");
            return undefined;
        }

        const token = getToken();
        if (!token || !API_URL) {
            setSearchResults([]);
            setFolderSearchResults([]);
            setSearchLoading(false);
            setSearchError(token ? "The API URL is not configured." : "Your session has expired.");
            return undefined;
        }

        const controller = new AbortController();
        const params = new URLSearchParams({
            query,
            trash: activeTab === "trash" ? "true" : "false",
        });
        setSearchLoading(true);
        setSearchError("");

        fetch(`${API_URL}/auth/search?${params.toString()}`, {
            headers: {Authorization: `Bearer ${token}`},
            cache: "no-store",
            signal: controller.signal,
        }).then(async (response) => {
            let data = null;
            try {
                data = await response.json();
            } catch {
                data = null;
            }
            if (!response.ok) {
                throw new Error(data?.detail || data?.message || `Search failed (${response.status}).`);
            }
            return data;
        }).then((data) => {
            if (controller.signal.aborted) return;
            setSearchResults((Array.isArray(data?.files) ? data.files : []).map((file) => ({
                ...file,
                directory: file.directory || "",
                is_deleted: Boolean(file.is_deleted ?? file.deleted_at),
            })));
            setFolderSearchResults((Array.isArray(data?.directories) ? data.directories : []).map((folder) => ({
                ...folder,
                is_deleted: Boolean(folder.is_deleted ?? folder.deleted_at),
            })));
        }).catch((error) => {
            if (controller.signal.aborted || error?.name === "AbortError") return;
            setSearchResults([]);
            setFolderSearchResults([]);
            setSearchError(error?.message || "Could not search your files and folders.");
        }).finally(() => {
            if (!controller.signal.aborted) setSearchLoading(false);
        });

        return () => controller.abort();
    }, [query, activeTab]);

    return {searchResults, folderSearchResults, searchLoading, searchError};
}
