import {useCallback, useEffect, useLayoutEffect, useRef, useState} from "react";
import {iconBtn} from "../constants.js";
import {formatDate, formatFileSize, getFileIcon} from "../utils.js";
import DashboardHeaderActions from "./DashboardHeaderActions.jsx";

/**
 * Main dashboard workspace: search, breadcrumbs, folder cards, and file rows.
 * State and interaction handlers remain owned by DashboardPage.
 */
const FILE_SORT_OPTIONS = [
    ["id:asc", "ID · Lowest first"], ["id:desc", "ID · Highest first"],
    ["name:asc", "Name · A–Z"], ["name:desc", "Name · Z–A"],
    ["size:asc", "Size · Smallest first"], ["size:desc", "Size · Largest first"],
    ["modified:asc", "Modified · Oldest first"], ["modified:desc", "Modified · Newest first"],
];

function formatFileDescription(description) {
    if (!description || typeof description !== "object" || Array.isArray(description)) return "";
    const parts = [];
    const width = Number(description.width);
    const height = Number(description.height);
    if (Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0) {
        parts.push(`${width} × ${height}`);
    }
    const duration = Number(description.duration_seconds);
    if (Number.isFinite(duration) && duration > 0) {
        const totalSeconds = Math.floor(duration);
        const hours = Math.floor(totalSeconds / 3600);
        const minutes = Math.floor((totalSeconds % 3600) / 60);
        const seconds = totalSeconds % 60;
        parts.push(hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m` : `${seconds}s`);
    }
    const pages = Number(description.pages);
    if (Number.isFinite(pages) && pages >= 0) parts.push(`${pages} pages`);
    const slides = Number(description.slides);
    if (Number.isFinite(slides) && slides > 0) parts.push(`${slides} slides`);
    const lines = Number(description.lines);
    if (Number.isFinite(lines) && lines >= 0) parts.push(`${lines.toLocaleString()} lines`);
    const averageChars = Number(description.average_chars_per_line);
    if (Number.isFinite(averageChars) && averageChars > 0) parts.push(`${Math.round(averageChars)} chars/line`);
    const format = String(description.format || "").trim();
    if (format) parts.push(format.toUpperCase());
    return parts.join(" · ");
}

function fileProgressLabel(file) {
    const state = file?.resume_state && typeof file.resume_state === "object" ? file.resume_state : null;
    if (!state) return "";
    if (state.kind === "image") return "Viewed";
    if (state.kind === "video" || state.kind === "audio") {
        const seconds = Math.max(0, Math.floor(Number(state.position_seconds) || 0));
        const hours = Math.floor(seconds / 3600);
        const minutes = Math.floor((seconds % 3600) / 60);
        if (seconds <= 0) return "";
        if (seconds < 60) return "<1m";
        return hours ? `${hours}h ${minutes}m` : `${minutes}m`;
    }
    if (state.kind === "pdf") return `${Number(state.page) || 1}p`;
    if (state.kind === "office" && state.unit === "slide") return `${Number(state.slide) || 1}s`;
    if (state.kind === "office" && state.unit === "document") {
        const percent = Math.round(100 * (Number(state.scroll_ratio) || 0));
        return percent > 0 ? `${percent}%` : "<1%";
    }
    if (state.kind === "text") return `L${Number(state.line) || 1}`;
    if (state.kind === "markdown") {
        const percent = Math.round(100 * (Number(state.scroll_ratio) || 0));
        return percent > 0 ? `${percent}%` : "<1%";
    }
    return "";
}

function fileProgressPercent(file) {
    const state = file?.resume_state && typeof file.resume_state === "object" ? file.resume_state : null;
    if (!state || !state.kind) return null;
    if (state.kind === "image") return 100;
    const bounded = value => Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : null;
    const visibleProgress = value => {
        const percent = bounded(value);
        return percent !== null && percent > 0 ? percent : null;
    };
    if (state.kind === "video" || state.kind === "audio") {
        const duration = Number(state.duration_seconds), position = Number(state.position_seconds);
        return duration > 0 ? bounded(100 * position / duration) : null;
    }
    if (state.kind === "pdf" && Number(state.page_count) > 0) return visibleProgress(100 * Number(state.page || 1) / Number(state.page_count));
    if (state.kind === "office" && state.unit === "slide" && Number(state.slide_count) > 0) {
        if (Number(state.slide_count) === 1) return 100;
        return visibleProgress(100 * (Number(state.slide || 1) - 1 + (Number(state.offset) || 0)) / Math.max(1, Number(state.slide_count) - 1));
    }
    if (state.kind === "office" && state.unit === "document") return visibleProgress(100 * Number(state.scroll_ratio || 0));
    if (state.kind === "text" && Number(state.line_count) === 1 && Number(file.size) > 0) return 100;
    if (state.kind === "text" && Number(state.line_count) > 1) return visibleProgress(100 * (Number(state.line || 1) - 1) / (Number(state.line_count) - 1));
    if (state.kind === "markdown") return visibleProgress(100 * Number(state.scroll_ratio || 0));
    return null;
}

export default function DashboardWorkspace(props) {
    const [sortMenuOpen, setSortMenuOpen] = useState(false);
    const [fileViewMode, setFileViewMode] = useState(() => {
        try {
            return window.localStorage.getItem("storelimitless:file-view-mode") === "grid" ? "grid" : "list";
        } catch {
            return "list";
        }
    });
    const [hoveredPreviewId, setHoveredPreviewId] = useState(null);
    const [touchPreviewId, setTouchPreviewId] = useState(null);
    const hoveredVideoRef = useRef(null);
    const touchPreviewIdRef = useRef(null);
    const activeTouchPreviewCardRef = useRef(null);
    useEffect(() => () => {
        const video = hoveredVideoRef.current;
        if (video) {
            video.pause();
            video.removeAttribute("src");
            video.load();
        }
        touchPreviewIdRef.current = null;
    }, []);
    const fileListScrollRef = useRef(null);
    const resetFavoriteFileListScroll = useCallback(node => {
        // Favorites content is rendered after its data arrives. Reset the
        // scroll position when that conditional table is attached.
        if (node) node.scrollLeft = 0;
    }, []);
    useLayoutEffect(() => {
        if (fileListScrollRef.current) fileListScrollRef.current.scrollLeft = 0;
    }, []);
    useEffect(() => {
        try {
            window.localStorage.setItem("storelimitless:file-view-mode", fileViewMode);
        } catch {
            // Keep the toggle usable when browser storage is unavailable.
        }
    }, [fileViewMode]);
    const {
        active,
        setSidebarOpen,
        searchQuery,
        setSearchQuery,
        isTrash,
        isHomeFolder,
        favoriteFolders = [],
        favoriteFiles = [],
        favoriteSkeletonCounts = {file_count: 0, folder_count: 0, known: false},
        selectionSurfaceRef,
        handleSelectionMouseDown,
        handleTouchBackgroundStart,
        handleTouchItemStart,
        handleBackgroundContextMenu,
        suppressClickRef,
        clearSelection,
        breadcrumbSegments,
        openFolder,
        dropTargetKey,
        pageError,
        fetchFiles,
        onLoadVideoPreview,
        searchError,
        isSearching,
        loadingFiles,
        skeletonCounts = {directory_count: 0, file_count: 0, known: false},
        isSearchBusy,
        filteredFolders,
        filteredFiles,
        fileSort,
        onSortFiles,
        isEmpty,
        marquee,
        selectedItems,
        handleSelectItem,
        beginMoveDrag,
        handleItemContextMenu,
        openSelectedItem,
        handleItemMenuButton,
        draggingKeys,
        onResetFileProgress,
        onToggleFileFavorite,
        onToggleFolderFavorite,
    } = props;

    const folderSkeletons = Array.from(
        {length: Math.min(24, Math.max(0, Number(skeletonCounts.directory_count) || 0))},
        (_, index) => index,
    );
    const fileSkeletons = Array.from(
        {length: Math.min(30, Math.max(0, Number(skeletonCounts.file_count) || 0))},
        (_, index) => index,
    );
    const favoriteFolderSkeletons = Array.from(
        {length: Math.min(24, Math.max(0,
            (loadingFiles || !favoriteSkeletonCounts.known)
                ? Number(favoriteSkeletonCounts.folder_count) || 0
                : Math.max(0, Number(favoriteSkeletonCounts.folder_count) - favoriteFolders.length)
        ))},
        (_, index) => index,
    );
    const favoriteFileSkeletons = Array.from(
        {length: Math.min(30, Math.max(0,
            (loadingFiles || !favoriteSkeletonCounts.known)
                ? Number(favoriteSkeletonCounts.file_count) || 0
                : Math.max(0, Number(favoriteSkeletonCounts.file_count) - favoriteFiles.length)
        ))},
        (_, index) => index,
    );
    const hasFavoriteSkeletonItems = favoriteFolderSkeletons.length > 0 || favoriteFileSkeletons.length > 0;
    const hasSkeletonItems = folderSkeletons.length > 0 || fileSkeletons.length > 0
        || (isHomeFolder && !isTrash && !isSearching && hasFavoriteSkeletonItems);

    return (<div className="flex h-screen w-full min-w-0 flex-1 flex-col md:ml-60">
        {/* Header */}
        <header
            className="fixed top-0 right-0 z-40 flex h-14 w-full items-center justify-between border-b border-[#2e2e2e] bg-[#171717] px-6 md:w-[calc(100%-240px)]">
            <div className="flex min-w-0 flex-1 items-center gap-4">
                <button
                    type="button"
                    className="text-[#898989] transition-colors hover:text-[#fafafa] md:hidden"
                    onClick={() => setSidebarOpen(true)}
                    aria-label="Open menu"
                >
                    <span className="material-symbols-outlined" aria-hidden="true">
                        menu
                    </span>
                </button>

                <div className="relative hidden w-full max-w-[360px] shrink-0 sm:block">
                    <span
                        className="material-symbols-outlined absolute left-3 top-1/2 -translate-y-1/2 text-[#707070]"
                        style={{fontSize: 18}}
                        aria-hidden="true"
                    >
                        search
                    </span>
                    <input
                        type="text"
                        value={searchQuery}
                        onChange={(event) => setSearchQuery(event.target.value)}
                        placeholder={isTrash ? "Search trash…" : "Search files and folders…"}
                        aria-label={isTrash ? "Search trash" : "Search files and folders"}
                        data-file-search-input="true"
                        className="h-8 w-full rounded-md border border-[#363636] bg-white/[0.026] pl-9 pr-3 text-sm text-[#fafafa] outline-none transition-colors placeholder:text-[#707070] focus:border-[#707070] focus:ring-2 focus:ring-[#4d4d4d]/50"
                    />
                </div>
            </div>
            <DashboardHeaderActions active={active}/>
        </header>

        {/* Main View Area */}
        <main className="dashboard-main-scroll min-h-0 min-w-0 w-full flex-1 overflow-y-auto bg-[#1c1c1c] px-4 pb-8 pt-20 md:px-8">
            <div
                ref={selectionSurfaceRef}
                onMouseDown={handleSelectionMouseDown}
                onTouchStart={handleTouchBackgroundStart}
                onContextMenu={handleBackgroundContextMenu}
                onClick={(event) => {
                    // A click outside the active preview card closes its montage.
                    const activeCard = activeTouchPreviewCardRef.current;
                    if (activeCard && !activeCard.contains(event.target)) {
                        activeCard.dispatchEvent(new CustomEvent("sl:touch-preview-end", {bubbles: true}));
                        activeTouchPreviewCardRef.current = null;
                    }
                    // Do not clear selection after a marquee drag or when interacting with an item/control.
                    if (suppressClickRef.current) return;
                    if (event.target.closest("[data-selection-id], [data-selection-ignore], button, input, textarea, select, a")) return;
                    clearSelection();
                }}
                className="dashboard-selection-surface relative min-h-full w-full min-w-0 select-none"
            >
                {!isTrash ? (<div
                    className="dashboard-location-banner mb-6 w-full rounded-xl border border-[#343434] bg-gradient-to-r from-[#202020] via-[#1d1d1d] to-[#191919] px-4 py-3.5 shadow-[0_8px_28px_rgba(0,0,0,0.12)] sm:px-5">
                    <div className="flex min-w-0 items-center gap-3">
                        <div
                            className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-[#3ecf8e]/20 bg-[#3ecf8e]/10 text-[#3ecf8e]">
                            <span className="material-symbols-outlined text-[21px]" aria-hidden="true">folder_open</span>
                        </div>
                        <div className="min-w-0 flex-1">
                            <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-[#707070]">Current location</p>
                            <nav aria-label="Folder path" className="mt-1 flex w-full min-w-0 max-w-full flex-wrap items-center gap-x-1.5 gap-y-1 text-sm">
                                {breadcrumbSegments.map(({label, path, isHome}, i) => (
                                    <span key={`${path}-${i}`} className="inline-flex min-w-0 max-w-full items-center gap-1.5">
                                    {i > 0 && <span className="material-symbols-outlined text-[16px] text-[#555555]"
                                                    aria-hidden="true">chevron_right</span>}
                                        <button
                                            type="button"
                                            onClick={(event) => {
                                                if (suppressClickRef.current) {
                                                    event.preventDefault();
                                                    return;
                                                }
                                                openFolder(isHome ? "" : path);
                                            }}
                                            data-drop-path={isHome ? "/home" : path}
                                            data-drop-key={`breadcrumb-drop:${isHome ? "/home" : path}`}
                                            aria-current={i === breadcrumbSegments.length - 1 ? "location" : undefined}
                                            className={`max-w-full truncate rounded px-1 py-0.5 transition-colors hover:bg-white/[0.06] hover:text-[#fafafa] ${dropTargetKey === `breadcrumb-drop:${isHome ? "/home" : path}` ? "bg-[#3ecf8e]/15 text-[#3ecf8e] ring-1 ring-[#3ecf8e]/40" : i === breadcrumbSegments.length - 1 ? "font-medium text-[#fafafa]" : "text-[#929292]"}`}
                                            title={label}
                                        >
                                        {label}
                                    </button>
                                </span>))}
                            </nav>
                        </div>
                    </div>
                </div>) : (<div className="mb-6 flex w-full items-center gap-3 rounded-xl border border-[#343434] bg-[#202020] px-4 py-3.5 sm:px-5">
                    <div
                        className="flex h-10 w-10 items-center justify-center rounded-lg border border-[#f5a524]/20 bg-[#f5a524]/10 text-[#f5a524]">
                        <span className="material-symbols-outlined text-[21px]" aria-hidden="true">delete</span>
                    </div>
                    <div>
                        <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-[#707070]">File management</p>
                        <h2 className="mt-1 text-sm font-medium text-[#fafafa]">Trash</h2>
                    </div>
                </div>)}

                {pageError && (<div
                    className="mb-6 flex items-center justify-between rounded-md border border-[#e5484d]/30 bg-[#e5484d]/10 px-4 py-3 text-sm text-[#ff6369]">
                    <span>{pageError}</span>
                    <button type="button" onClick={fetchFiles} className="text-xs underline underline-offset-4">
                        Retry
                    </button>
                </div>)}

                {searchError && isSearching && (
                    <div className="mb-6 rounded-md border border-[#e5484d]/30 bg-[#e5484d]/10 px-4 py-3 text-sm text-[#ff6369]">
                        {searchError}
                    </div>)}

                {(loadingFiles && hasSkeletonItems) || isSearchBusy ? (isSearchBusy ? (
                    <div className="flex flex-col items-center justify-center py-24 text-sm text-[#898989]">
                        <span className="material-symbols-outlined mb-3 animate-spin text-[32px]" aria-hidden="true">progress_activity</span>
                        Searching cached files…
                    </div>
                ) : (
                    <div
                        aria-label={`Loading directory contents: ${skeletonCounts.directory_count} folders and ${skeletonCounts.file_count} files`}
                        aria-busy="true"
                        data-folder-count={skeletonCounts.directory_count}
                        data-file-count={skeletonCounts.file_count}
                    >
                        {folderSkeletons.length > 0 && <section className="mb-8">
                            <h3 className="mb-3 flex items-center gap-2 text-sm font-medium text-[#b4b4b4]">
                                <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">folder</span>
                                Folders
                            </h3>
                            <div className="grid min-w-0 grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
                                {folderSkeletons.map(index => <div
                                    key={`folder-skeleton-${index}`}
                                    className="sl-skeleton-shimmer relative min-w-0 rounded-lg border border-[#2e2e2e] bg-[#1f1f1f] p-4"
                                >
                                    <span className="material-symbols-outlined text-[36px] text-[#898989]" style={{fontVariationSettings: "'FILL' 1"}} aria-hidden="true">folder</span>
                                    <div className="mt-3 h-5 w-3/4 rounded sl-skeleton-block"/>
                                </div>)}
                            </div>
                        </section>}
                        {fileSkeletons.length > 0 && <section>
                            <div className="mb-3 flex min-w-0 flex-wrap items-center justify-between gap-2">
                                <h3 className="flex items-center gap-2 text-sm font-medium text-[#b4b5b4]">
                                    <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">description</span>
                                    Files
                                </h3>
                                <div className="flex items-center gap-2" data-selection-ignore>
                                    <div className="inline-flex items-center rounded-lg border border-[#343434] bg-[#202020] p-1">
                                        <button type="button" onClick={() => setFileViewMode("list")}
                                            aria-label="List view" aria-pressed={fileViewMode === "list"} title="List view"
                                            className={fileViewMode === "list" ? "flex h-8 w-8 items-center justify-center rounded-md bg-[#303a33] text-[#78e0ae]" : "flex h-8 w-8 items-center justify-center rounded-md text-[#8c9990] hover:text-white"}>
                                            <span className="material-symbols-outlined text-[18px]" aria-hidden="true">view_list</span>
                                        </button>
                                        <button type="button" onClick={() => setFileViewMode("grid")}
                                            aria-label="Grid view" aria-pressed={fileViewMode === "grid"} title="Grid view"
                                            className={fileViewMode === "grid" ? "flex h-8 w-8 items-center justify-center rounded-md bg-[#303a33] text-[#78e0ae]" : "flex h-8 w-8 items-center justify-center rounded-md text-[#8c9990] hover:text-white"}>
                                            <span className="material-symbols-outlined text-[18px]" aria-hidden="true">grid_view</span>
                                        </button>
                                    </div>
                                    <div className="relative flex min-w-0 max-w-full sm:hidden" data-selection-ignore>
                                        <div className="inline-flex min-h-10 items-center gap-2 rounded-lg border border-[#343434] bg-[#202020] px-3 text-xs font-medium text-[#c9d5cd]">
                                            <span className="material-symbols-outlined text-[17px] text-[#3ecf8e]" aria-hidden="true">sort</span>
                                            Sort
                                            <span className="material-symbols-outlined text-[16px]" aria-hidden="true">expand_more</span>
                                        </div>
                                    </div>
                                </div>
                            </div>
                            {fileViewMode === "grid" ? (
                                <div className="grid min-w-0 grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5" aria-hidden="true">
                                    {fileSkeletons.map(index => <div key={`file-grid-skeleton-${index}`}
                                        className="relative min-w-0 overflow-hidden rounded-xl border border-[#303030] bg-[#1c1c1c]">
                                        <div className="sl-skeleton-shimmer relative aspect-[4/3] w-full overflow-hidden bg-[#111511]"/>
                                        <div className="flex min-w-0 items-center gap-2 p-3">
                                            <div className="h-[18px] w-[18px] shrink-0 rounded sl-skeleton-block"/>
                                            <div className="min-w-0 flex-1">
                                                <div className="h-3 w-4/5 rounded sl-skeleton-block"/>
                                                <div className="mt-2 h-2 w-12 rounded sl-skeleton-block"/>
                                            </div>
                                            <div className="h-7 w-7 shrink-0 rounded-md sl-skeleton-block"/>
                                            <div className="h-7 w-7 shrink-0 rounded-md sl-skeleton-block"/>
                                        </div>
                                    </div>)}
                                </div>
                            ) : (
                                <div className="min-w-0 overflow-x-auto rounded-lg border border-[#2e2e2e] bg-[#1c1c1c]">
                                    <div className="min-w-0 sm:min-w-[1100px]">
                                        <div className="hidden sm:grid sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] items-center gap-3 border-b border-[#2e2e2e] bg-[#1f1f1f] px-4 py-2.5">
                                            {["ID", "Name", "", "Size", "Date Modified", "Total Parts", ""].map((label, index) => (
                                                <div key={`file-skeleton-heading-${index}`} aria-hidden="true">
                                                    {label ? <span className="inline-flex items-center gap-1 text-xs font-medium text-[#a8b5ad]">
                                                        {label}
                                                        <span className={`material-symbols-outlined text-[14px] ${index === 1 ? "text-[#3ecf8e]" : "opacity-0"}`}>
                                                            {index === 1 ? "arrow_upward" : "unfold_more"}
                                                        </span>
                                                    </span> : null}
                                                </div>
                                            ))}
                                        </div>
                                        <div className="divide-y divide-[#2e2e2e]">
                                            {fileSkeletons.map(index => <div key={`file-list-skeleton-${index}`}
                                                className="sl-skeleton-shimmer relative grid min-h-[58px] min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-3 py-3 sm:min-h-[52px] sm:min-w-[1100px] sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] sm:px-4 sm:py-2.5">
                                                <div className="hidden h-3 w-8 rounded sl-skeleton-block sm:block"/>
                                                <div className="flex min-w-0 items-center gap-3">
                                                    <div className="h-[18px] w-[18px] shrink-0 rounded sl-skeleton-block"/>
                                                    <div className="min-w-0 flex-1">
                                                        <div className="h-3 w-2/5 max-w-64 rounded sl-skeleton-block"/>
                                                        <div className="mt-2 flex gap-2 sm:hidden">
                                                            <div className="h-2 w-10 rounded sl-skeleton-block"/>
                                                            <div className="h-2 w-12 rounded sl-skeleton-block"/>
                                                            <div className="h-2 w-16 rounded sl-skeleton-block"/>
                                                        </div>
                                                    </div>
                                                </div>
                                                <div className="hidden h-3 w-16 rounded sl-skeleton-block sm:block"/>
                                                <div className="hidden h-3 w-14 rounded sl-skeleton-block sm:block"/>
                                                <div className="hidden h-3 w-20 rounded sl-skeleton-block sm:block"/>
                                                <div className="hidden h-3 w-8 rounded sl-skeleton-block sm:block"/>
                                                <div className="hidden h-8 w-8 rounded-md sl-skeleton-block sm:block"/>
                                            </div>)}
                                        </div>
                                    </div>
                                </div>
                            )}
                        </section>}
                        {isHomeFolder && !isTrash && !isSearching && hasFavoriteSkeletonItems && <section className="mt-10 border-t border-[#343434] pt-6">
                            <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold text-[#d2ded6]">
                                <span className="material-symbols-outlined text-[18px] text-[#eec666]" style={{fontVariationSettings: "'FILL' 1"}} aria-hidden="true">star</span>
                                Favorites
                            </h3>
                            {favoriteFolderSkeletons.length > 0 && <div className="mb-6">
                                <h4 className="mb-3 text-sm font-medium text-[#b4b4b4]">Folders</h4>
                                <div className="grid min-w-0 grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
                                    {favoriteFolderSkeletons.map(index => <div key={`favorite-folder-skeleton-${index}`}
                                        className="sl-skeleton-shimmer relative min-w-0 rounded-lg border border-[#2e2e2e] bg-[#1f1f1f] p-4">
                                        <span className="material-symbols-outlined text-[36px] text-[#898989]" style={{fontVariationSettings: "'FILL' 1"}} aria-hidden="true">folder</span>
                                        <div className="mt-3 h-5 w-3/4 rounded sl-skeleton-block"/>
                                    </div>)}
                                </div>
                            </div>}
                            {favoriteFileSkeletons.length > 0 && <div>
                                <h4 className="mb-3 flex items-center gap-2 text-sm font-medium text-[#b4b4b4]">
                                    <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">description</span>
                                    Files
                                </h4>
                                <div className="min-w-0 overflow-x-auto rounded-lg border border-[#2e2e2e] bg-[#1c1c1c]">
                                    <div className="min-w-0 sm:min-w-[1100px]">
                                        <div className="hidden sm:grid sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] items-center gap-3 border-b border-[#2e2e2e] bg-[#1f1f1f] px-4 py-2.5">
                                            {["ID", "Name", "", "Size", "Date Modified", "Total Parts", ""].map((label, index) => (
                                                <div key={`favorite-skeleton-heading-${index}`} aria-hidden="true">
                                                    {label ? (
                                                        <span className="group inline-flex items-center gap-1 rounded-sm text-left text-xs font-medium text-[#a8b5ad]">
                                                            {label}
                                                            <span className={`material-symbols-outlined text-[14px] ${index === 1 ? "opacity-100 text-[#3ecf8e]" : "opacity-0"}`}>
                                                                {index === 1 ? "arrow_upward" : "unfold_more"}
                                                            </span>
                                                        </span>
                                                    ) : null}
                                                </div>
                                            ))}
                                        </div>
                                        <div className="divide-y divide-[#2e2e2e]">
                                        {favoriteFileSkeletons.map(index => <div
                                            key={`favorite-file-skeleton-${index}`}
                                            className="sl-skeleton-shimmer relative grid min-h-[58px] min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-3 py-3 sm:min-h-[52px] sm:min-w-[1100px] sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] sm:px-4 sm:py-2.5"
                                        >
                                            <div className="hidden h-3 w-8 rounded sl-skeleton-block sm:block"/>
                                            <div className="flex min-w-0 items-center gap-3">
                                                <div className="h-[18px] w-[18px] shrink-0 rounded sl-skeleton-block"/>
                                                <div className="min-w-0 flex-1">
                                                    <div className="h-3 w-2/5 max-w-64 rounded sl-skeleton-block"/>
                                                    <div className="mt-2 flex gap-2 sm:hidden">
                                                        <div className="h-2 w-10 rounded sl-skeleton-block"/>
                                                        <div className="h-2 w-12 rounded sl-skeleton-block"/>
                                                        <div className="h-2 w-16 rounded sl-skeleton-block"/>
                                                    </div>
                                                </div>
                                            </div>
                                            <div className="hidden h-3 w-16 rounded sl-skeleton-block sm:block"/>
                                            <div className="hidden h-3 w-4/5 rounded sl-skeleton-block sm:block"/>
                                            <div className="hidden h-3 w-14 rounded sl-skeleton-block sm:block"/>
                                            <div className="hidden h-3 w-20 rounded sl-skeleton-block sm:block"/>
                                            <div className="hidden h-3 w-8 rounded sl-skeleton-block sm:block"/>
                                            <div className="hidden h-8 w-8 rounded-md sl-skeleton-block sm:block"/>
                                        </div>)}
                                        </div>
                                    </div>
                                </div>
                            </div>}
                        </section>}
                        {(skeletonCounts.directory_count > folderSkeletons.length || skeletonCounts.file_count > fileSkeletons.length) && (
                            <p className="text-xs text-[#707070]" role="status">
                                Showing a lightweight loading preview for {folderSkeletons.length} of {skeletonCounts.directory_count} folders and {fileSkeletons.length} of {skeletonCounts.file_count} files.
                            </p>
                        )}
                    </div>
                )) : (<>{isSearching && !searchError && (<p className="mb-4 text-xs text-[#707070]">
                        Search results across all folders
                    </p>)}
                    {filteredFolders.length > 0 && (<div className="mb-8">
                        <h3 className="mb-3 flex items-center gap-2 text-sm font-medium text-[#b4b4b4]">
                                <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">
                                    folder
                                </span>
                            Folders
                        </h3>

                        <div className="grid min-w-0 grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
                            {filteredFolders.map(({path, id, is_deleted: folderIsDeleted, total_size_bytes: totalSizeBytes, favorite: folderFavorite = false}) => {
                                const displayName = path.split("/").pop();
                                const itemKey = `folder:${id}`;
                                const isSelected = selectedItems.has(itemKey);
                                const selectionItem = {
                                    key: itemKey,
                                    type: "folder",
                                    id,
                                    name: displayName,
                                    path,
                                    is_deleted: Boolean(folderIsDeleted),
                                    favorite: Boolean(folderFavorite),
                                    object: {path, id, is_deleted: Boolean(folderIsDeleted), total_size_bytes: totalSizeBytes ?? 0, favorite: Boolean(folderFavorite)}
                                };
                                const folderDropKey = `folder-drop:${id}`;
                                const isFolderDropTarget = dropTargetKey === folderDropKey;
                                return (<div
                                    key={path}
                                    data-selection-id={itemKey}
                                    onMouseDown={(event) => beginMoveDrag(event, selectionItem)}
                                    onTouchStart={(event) => handleTouchItemStart(event, selectionItem)}
                                    onDragStart={(event) => event.preventDefault()}
                                    data-drop-path={path}
                                    data-drop-key={folderDropKey}
                                    onClick={(event) => handleSelectItem(selectionItem, event)}
                                    onContextMenu={(event) => handleItemContextMenu(event, selectionItem)}
                                    onDoubleClick={(event) => {
                                        if (isTrash || suppressClickRef.current) return;
                                        event.preventDefault();
                                        openFolder(path);
                                    }}
                                    className={`group relative min-w-0 select-none cursor-default rounded-lg border p-4 text-left transition-all duration-200 ease-out motion-reduce:transition-none ${isFolderDropTarget ? "border-[#3ecf8e] bg-[#3ecf8e]/[0.14] ring-2 ring-[#3ecf8e]/30" : isSelected ? "border-[#3ecf8e]/60 bg-[#3ecf8e]/[0.08] ring-1 ring-[#3ecf8e]/30" : "border-[#2e2e2e] bg-[#1f1f1f] hover:border-[#4d4d4d] hover:bg-[#232323]"}`}
                                    style={draggingKeys.has(itemKey) ? {
                                        opacity: 0, transform: "scale(0.985)", pointerEvents: "none",
                                    } : undefined}
                                >
                                    <button
                                        type="button"
                                        draggable={false}
                                        className={`block w-full min-w-0 select-none text-left ${isTrash ? "cursor-default" : "cursor-pointer"}`}
                                    >
                                                <span
                                                    className="material-symbols-outlined text-[36px] text-[#898989] transition-colors group-hover:text-[#3ecf8e]"
                                                    style={{fontVariationSettings: "'FILL' 1"}}
                                                    aria-hidden="true"
                                                >
                                                    folder
                                                </span>
                                        <p className="mt-3 truncate text-sm text-[#fafafa]">
                                            {displayName}
                                        </p>
                                    </button>
                                    <div
                                        data-selection-ignore
                                        onClick={(event) => event.stopPropagation()}
                                        onDoubleClick={(event) => event.stopPropagation()}
                                        className="absolute right-2 top-2 flex items-center gap-0.5 opacity-100 transition-opacity md:opacity-0 md:group-hover:opacity-100 md:has-[:focus-visible]:opacity-100">
                                        {!isTrash && <button
                                            type="button"
                                            data-selection-ignore
                                            onClick={(event) => { event.stopPropagation(); void onToggleFolderFavorite?.({id, path, favorite: Boolean(folderFavorite)}); }}
                                            aria-label={folderFavorite ? `Remove ${displayName} from favorites` : `Add ${displayName} to favorites`}
                                            aria-pressed={Boolean(folderFavorite)}
                                            title={folderFavorite ? "Remove from favorites" : "Add to favorites"}
                                            className={`flex h-8 w-8 items-center justify-center rounded-md transition-colors hover:bg-white/10 ${folderFavorite ? "text-[#eec666]" : "text-[#777] hover:text-[#eec666]"}`}>
                                            <span className="material-symbols-outlined text-[18px]" style={{fontVariationSettings: "'FILL' " + (folderFavorite ? 1 : 0)}}>star</span>
                                        </button>}
                                        <button
                                            type="button"
                                            onClick={(event) => handleItemMenuButton(event, selectionItem)}
                                            onContextMenu={(event) => {
                                                event.preventDefault();
                                                event.stopPropagation();
                                            }}
                                            title={isTrash ? "Folder options" : "Folder options"}
                                            aria-label={`Options for folder ${displayName}`}
                                            className={iconBtn}
                                        >
                                            <span className="material-symbols-outlined text-[18px]">more_vert</span>
                                        </button>
                                    </div>
                                </div>);
                            })}
                        </div>
                    </div>)}

                    {isEmpty ? (<div className="flex flex-col items-center justify-center py-24 text-[#898989]">
                            <span className="material-symbols-outlined mb-4 text-[48px] text-[#4d4d4d]" aria-hidden="true">
                                {isTrash ? "auto_delete" : "cloud_off"}
                            </span>
                        <p className="text-sm font-medium text-[#fafafa]">
                            {isTrash ? "Trash is empty" : searchQuery ? "No matching files or folders" : "No files yet"}
                        </p>
                    </div>) : (filteredFiles.length > 0 && (<div>
                        <div className="mb-3 flex min-w-0 flex-wrap items-center justify-between gap-2">
                            <h3 className="flex items-center gap-2 text-sm font-medium text-[#b4b4b4]">
                                <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">description</span>
                                Files
                            </h3>
                            <div className="flex items-center gap-2" data-selection-ignore>
                                <div className="inline-flex items-center rounded-lg border border-[#343434] bg-[#202020] p-1">
                                    <button type="button" onClick={() => setFileViewMode("list")}
                                        aria-label="List view" aria-pressed={fileViewMode === "list"} title="List view"
                                        className={fileViewMode === "list" ? "flex h-8 w-8 items-center justify-center rounded-md bg-[#303a33] text-[#78e0ae]" : "flex h-8 w-8 items-center justify-center rounded-md text-[#8c9990] hover:text-white"}>
                                        <span className="material-symbols-outlined text-[18px]" aria-hidden="true">view_list</span>
                                    </button>
                                    <button type="button" onClick={() => setFileViewMode("grid")}
                                        aria-label="Grid view" aria-pressed={fileViewMode === "grid"} title="Grid view"
                                        className={fileViewMode === "grid" ? "flex h-8 w-8 items-center justify-center rounded-md bg-[#303a33] text-[#78e0ae]" : "flex h-8 w-8 items-center justify-center rounded-md text-[#8c9990] hover:text-white"}>
                                        <span className="material-symbols-outlined text-[18px]" aria-hidden="true">grid_view</span>
                                    </button>
                                </div>
                            <div className="relative flex min-w-0 max-w-full sm:hidden" data-selection-ignore>
                                <button type="button" aria-haspopup="menu" aria-expanded={sortMenuOpen}
                                    onClick={() => setSortMenuOpen(open => !open)}
                                    className="inline-flex min-h-10 items-center gap-2 rounded-lg border border-[#343434] bg-[#202020] px-3 text-xs font-medium text-[#c9d5cd] transition-colors hover:border-[#3ecf8e]/50 hover:bg-[#252d27]">
                                    <span className="material-symbols-outlined text-[17px] text-[#3ecf8e]" aria-hidden="true">sort</span>
                                    Sort
                                    <span className="material-symbols-outlined text-[16px]" aria-hidden="true">{sortMenuOpen ? "expand_less" : "expand_more"}</span>
                                </button>
                                {sortMenuOpen && <div role="menu" aria-label="Sort files"
                                    onKeyDown={(event) => { if (event.key === "Escape") setSortMenuOpen(false); }}
                                    className="absolute right-0 top-full z-40 mt-2 max-h-[min(65vh,420px)] w-64 overflow-y-auto rounded-xl border border-[#344239] bg-[#151d18] p-1.5 shadow-2xl shadow-black/50">
                                    {FILE_SORT_OPTIONS.map(([value, label]) => {
                                        const [key, direction] = value.split(":");
                                        const selected = (fileSort?.key || "name") === key && (fileSort?.direction || "asc") === direction;
                                        return <button key={value} type="button" role="menuitemradio" aria-checked={selected}
                                            onClick={() => { onSortFiles?.(key, direction); setSortMenuOpen(false); }}
                                            className={`flex w-full items-center justify-between rounded-lg px-3 py-2.5 text-left text-xs transition-colors ${selected ? "bg-[#3ecf8e]/12 text-[#78e0ae]" : "text-[#c7d2cb] hover:bg-white/5 hover:text-white"}`}>
                                            <span>{label}</span>
                                            {selected && <span className="material-symbols-outlined text-[16px]" aria-hidden="true">check</span>}
                                        </button>;
                                    })}
                                </div>}
                            </div>
                            </div>
                        </div>

                        {fileViewMode === "grid" && <div className="grid min-w-0 grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
                            {filteredFiles.map((file) => {
                                const fileIcon = getFileIcon(file.name);
                                const icon = fileIcon.icon;
                                const color = fileIcon.color;
                                const itemKey = "file:" + file.id;
                                const isSelected = selectedItems.has(itemKey);
                                const selectionItem = {
                                    key: itemKey, type: "file", id: file.id, name: file.name,
                                    directory: file.directory || "", is_deleted: Boolean(file.is_deleted), object: file,
                                };
                                const preview = file.preview || {};
                                const assets = file.preview_assets || {};
                                const isHovered = String(hoveredPreviewId) === String(file.id);
                                const isTouchPreview = String(touchPreviewId) === String(file.id);
                                const isPreviewActive = isHovered || isTouchPreview;
                                const thumbnail = assets.thumbnail;
                                const videoPreview = assets.video_preview;
                                const textPreview = preview.text_preview_content;
                                const descriptionLabel = formatFileDescription(file.description);
                                return <div key={file.id}
                                    data-selection-id={itemKey}
                                    onMouseDown={(event) => beginMoveDrag(event, selectionItem)}
                                    onTouchStart={(event) => handleTouchItemStart(event, selectionItem)}
                                    onClick={(event) => handleSelectItem(selectionItem, event)}

                                    onContextMenu={(event) => handleItemContextMenu(event, selectionItem)}
                                    onDoubleClick={(event) => {
                                        if (isTrash || suppressClickRef.current) return;
                                        event.preventDefault();
                                        openSelectedItem(selectionItem);
                                    }}
                                    onMouseEnter={() => {
                                        setHoveredPreviewId(file.id);
                                        if (assets.video_preview_url && !videoPreview) {
                                            void onLoadVideoPreview?.(file);
                                        }
                                    }}
                                    onMouseLeave={() => {
                                        setHoveredPreviewId(null);
                                        // A pointer leaving a card must not cancel a touch-owned
                                        // preview. Touch and hover can overlap on hybrid devices.
                                        if (touchPreviewIdRef.current === String(file.id)) return;
                                        const video = hoveredVideoRef.current;
                                        if (video) {
                                            video.pause();
                                            try { video.currentTime = 0; } catch { /* Metadata may not be ready. */ }
                                            hoveredVideoRef.current = null;
                                        }
                                    }}
                                    ref={(node) => {
                                        if (!node || node.dataset.touchPreviewBound === "1") return;
                                        node.dataset.touchPreviewBound = "1";
                                        node.addEventListener("sl:touch-preview-start", () => {
                                            const fileId = String(file.id);
                                            // Re-touching the active card must not update preview
                                            // state or remount its video element. Let playback continue.
                                            if (touchPreviewIdRef.current === fileId &&
                                                activeTouchPreviewCardRef.current === node) {
                                                return;
                                            }
                                            const previousCard = activeTouchPreviewCardRef.current;
                                            if (previousCard && previousCard !== node) {
                                                previousCard.dispatchEvent(new CustomEvent("sl:touch-preview-end", {bubbles: true}));
                                            }
                                            activeTouchPreviewCardRef.current = node;
                                            touchPreviewIdRef.current = fileId;
                                            setTouchPreviewId(file.id);
                                            if (assets.video_preview_url && !videoPreview) void onLoadVideoPreview?.(file);
                                        });
                                        const stopTouchPreview = () => {
                                            if (touchPreviewIdRef.current === String(file.id)) {
                                                touchPreviewIdRef.current = null;
                                                setTouchPreviewId(null);
                                                if (activeTouchPreviewCardRef.current === node) {
                                                    activeTouchPreviewCardRef.current = null;
                                                }
                                            }
                                        };
                                        // A completed tap is not a request to stop playback. Keep the
                                        // preview active after touchend; explicit outside taps,
                                        // gesture cancellation/scroll handling, and switching cards
                                        // dispatch sl:touch-preview-end when the preview should stop.
                                        node.addEventListener("sl:touch-preview-end", stopTouchPreview);
                                    }}
                                    className={isSelected ? "group relative min-w-0 overflow-hidden rounded-xl border border-[#3ecf8e] bg-[#1c1c1c] text-left ring-1 ring-[#3ecf8e]/40" : "group relative min-w-0 overflow-hidden rounded-xl border border-[#303030] bg-[#1c1c1c] text-left transition-colors hover:border-[#4a4a4a]"}>
                                    <div className="relative flex aspect-[4/3] items-center justify-center overflow-hidden bg-[#111511]">
                                        {isPreviewActive && videoPreview ? <video key={videoPreview} src={videoPreview}
                                            ref={(node) => {
                                                if (!node) {
                                                    if (hoveredVideoRef.current && !hoveredVideoRef.current.isConnected) {
                                                        hoveredVideoRef.current.pause();
                                                        hoveredVideoRef.current = null;
                                                    }
                                                    return;
                                                }
                                                // A new DOM media element owns its own playback listeners.
                                                // Guard every callback against stale/unmounted elements so a
                                                // previous card cannot restart or seek the current preview.
                                                hoveredVideoRef.current = node;
                                                node.loop = true;
                                                node.muted = true;
                                                node.playsInline = true;
                                                node.preload = "auto";
                                                let startRequested = false;
                                                const startPreview = () => {
                                                    if (startRequested || !node.isConnected || hoveredVideoRef.current !== node) return;
                                                    startRequested = true;
                                                    const play = () => {
                                                        if (!node.isConnected || hoveredVideoRef.current !== node) return;
                                                        void node.play().catch(() => {
                                                            // Autoplay may be temporarily rejected; a later canplay
                                                            // event or activation render can retry without seeking.
                                                            startRequested = false;
                                                        });
                                                    };
                                                    if (node.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) play();
                                                    else {
                                                        const onReady = () => {
                                                            node.removeEventListener("loadeddata", onReady);
                                                            play();
                                                        };
                                                        node.addEventListener("loadeddata", onReady);
                                                    }
                                                };
                                                startPreview();
                                            }}
                                            onError={(event) => {
                                                const node = event.currentTarget;
                                                if (hoveredVideoRef.current === node) {
                                                    console.warn("Video preview playback failed:", node.error?.message || "Unknown media error");
                                                }
                                            }}
                                            muted playsInline preload="auto"
                                            className="h-full w-full object-cover"/> : thumbnail ? <img
                                            src={thumbnail} alt="" loading="lazy" decoding="async"
                                            className="h-full w-full object-cover"/> : textPreview ? <pre
                                            className="h-full w-full overflow-hidden whitespace-pre-wrap break-words p-3 text-left text-[10px] leading-relaxed text-[#a9b9ad]">{textPreview}</pre> : <span
                                            className={"material-symbols-outlined text-[52px] " + color} aria-hidden="true">{icon}</span>}
                                        {preview.kind === "video" && <span className="absolute bottom-2 right-2 rounded-md bg-black/70 px-2 py-1 text-[10px] text-white/85">VIDEO</span>}
                                        {file.preview_processing?.status === "processing" && <span className="absolute inset-x-2 bottom-2 rounded-md bg-black/75 px-2 py-1.5 text-center text-[10px] text-white/90">PREPARING PREVIEW</span>}
                                        {(file.preview_processing?.status === "failed" || file.preview?.preview_error || file.preview?.preview_warnings?.video_preview || (preview.kind === "video" && !assets.thumbnail_url && !assets.video_preview_url && !file.preview_processing)) && <span className="absolute inset-x-2 bottom-2 rounded-md bg-black/75 px-2 py-1.5 text-center text-[10px] text-white/90">PREVIEW UNAVAILABLE</span>}
                                        {isSelected && <span className="absolute left-2 top-2 rounded-md bg-[#3ecf8e] px-2 py-1 text-[10px] font-semibold text-[#07130c]">Selected</span>}
                                    </div>
                                    <div className="flex min-w-0 items-center gap-2 p-3">
                                        <span className={"material-symbols-outlined shrink-0 text-[18px] " + color} aria-hidden="true">{icon}</span>
                                        <div className="min-w-0 flex-1">
                                            <p className="truncate text-xs font-medium text-[#edf2ee]" title={file.name}>{file.name}</p>
                                            <p className="mt-1 truncate text-[10px] text-[#818d84]">{formatFileSize(file.size)}</p>
                                            {descriptionLabel && <p className="mt-1 truncate text-[10px] text-[#a0b0a5]" title={descriptionLabel}>{descriptionLabel}</p>}
                                        </div>
                                        {!isTrash && <button type="button" data-selection-ignore
                                            onClick={(event) => {event.stopPropagation(); void onToggleFileFavorite?.(file);}}
                                            aria-label={(file.favorite ? "Remove " : "Add ") + file.name + " " + (file.favorite ? "from" : "to") + " favorites"}
                                            className={file.favorite ? "flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-[#eec666] hover:bg-white/10" : "flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-[#777] hover:bg-white/10"}>
                                            <span className="material-symbols-outlined text-[17px]" style={{fontVariationSettings: "'FILL' " + (file.favorite ? 1 : 0)}}>star</span>
                                        </button>}
                                        <button type="button" data-selection-ignore
                                            onClick={(event) => handleItemMenuButton(event, selectionItem)}
                                            aria-label={"Options for file " + file.name}
                                            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-[#858585] hover:bg-white/10 hover:text-white">
                                            <span className="material-symbols-outlined text-[17px]">more_vert</span>
                                        </button>
                                    </div>
                                </div>;
                            })}
                        </div>}
                        {fileViewMode === "list" && <div
                            ref={fileListScrollRef}
                            className="min-w-0 overflow-x-auto rounded-lg border border-[#2e2e2e] bg-[#1c1c1c]"
                            style={{overflowAnchor: "none"}}
                            onWheel={(event) => {
                                const table = event.currentTarget;
                                const main = table.closest(".dashboard-main-scroll");
                                // Trackpads often report a tiny deltaX during ordinary
                                // vertical scrolling. Do not let that nudge the file table
                                // sideways and hide its ID column.
                                const intentionalHorizontalScroll = event.shiftKey
                                    || Math.abs(event.deltaX) > Math.abs(event.deltaY);
                                const horizontalDelta = event.shiftKey ? event.deltaY : event.deltaX;
                                const canScrollHorizontally = intentionalHorizontalScroll
                                    && Math.abs(horizontalDelta) > 2
                                    && table.scrollWidth > table.clientWidth
                                    && (horizontalDelta < 0
                                        ? table.scrollLeft > 0
                                        : table.scrollLeft + table.clientWidth < table.scrollWidth - 1);
                                const canScrollVertically = !event.shiftKey
                                    && event.deltaY !== 0
                                    && main
                                    && (event.deltaY < 0
                                        ? main.scrollTop > 0
                                        : main.scrollTop + main.clientHeight < main.scrollHeight - 1);

                                if (canScrollHorizontally || canScrollVertically) {
                                    event.preventDefault();
                                    if (canScrollHorizontally) table.scrollLeft += horizontalDelta;
                                    if (canScrollVertically) main.scrollTop += event.deltaY;
                                }
                            }}
                        >
                            <div className="min-w-0 sm:min-w-[1100px]">
                                <div className="hidden sm:grid sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] items-center gap-3 border-b border-[#2e2e2e] bg-[#1f1f1f] px-4 py-2.5">
                                    {[
                                        ["id", "ID"],
                                        ["name", "Name"],
                                        ["progress", ""],
                                        ["size", "Size"],
                                    ].map(([key, label]) => {
                                        const direction = fileSort?.key === key
                                            ? fileSort.direction
                                            : !fileSort && key === "name" ? "asc" : null;
                                        if (key === "progress") return <div key="progress" aria-hidden="true"/>;
                                        return <div key={key} role="columnheader"
                                            aria-sort={direction === "asc" ? "ascending" : direction === "desc" ? "descending" : "none"}>
                                            <button type="button" onClick={() => onSortFiles?.(key)}
                                                className="group inline-flex items-center gap-1 rounded-sm text-left text-xs font-medium text-[#a8b5ad] transition-colors hover:text-[#3ecf8e] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#3ecf8e]"
                                                aria-label={direction ? `Sort by ${label}, currently ${direction === "asc" ? "ascending" : "descending"}` : `Sort by ${label}`}>
                                                {label}
                                                <span className={`material-symbols-outlined text-[14px] ${direction ? "opacity-100 text-[#3ecf8e]" : "opacity-0 group-hover:opacity-60"}`}>
                                                    {direction === "asc" ? "arrow_upward" : direction === "desc" ? "arrow_downward" : "unfold_more"}
                                                </span>
                                            </button>
                                        </div>;
                                    })}
                                    <div role="columnheader"
                                        aria-sort={fileSort?.key === "modified" ? (fileSort.direction === "asc" ? "ascending" : "descending") : "none"}>
                                        <button type="button" onClick={() => onSortFiles?.("modified")}
                                            className="group inline-flex items-center gap-1 rounded-sm text-left text-xs font-medium text-[#a8b5ad] transition-colors hover:text-[#3ecf8e] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#3ecf8e]"
                                            aria-label={fileSort?.key === "modified" ? `Sort by Date Modified, currently ${fileSort.direction === "asc" ? "ascending" : "descending"}` : "Sort by Date Modified"}>
                                            Date Modified
                                            <span className={`material-symbols-outlined text-[14px] ${fileSort?.key === "modified" ? "opacity-100 text-[#3ecf8e]" : "opacity-0 group-hover:opacity-60"}`}>
                                                {fileSort?.key === "modified" ? fileSort.direction === "asc" ? "arrow_upward" : "arrow_downward" : "unfold_more"}
                                            </span>
                                        </button>
                                    </div>
                                    <div role="columnheader"
                                        aria-sort={fileSort?.key === "total_parts" ? (fileSort.direction === "asc" ? "ascending" : "descending") : "none"}>
                                        <button type="button" onClick={() => onSortFiles?.("total_parts")}
                                            className="group inline-flex items-center gap-1 rounded-sm text-left text-xs font-medium text-[#a8b5ad] transition-colors hover:text-[#3ecf8e] focus-visible:outline focus-visible:outline-1 focus-visible:outline-[#3ecf8e]"
                                            aria-label={fileSort?.key === "total_parts" ? `Sort by Total Parts, currently ${fileSort.direction === "asc" ? "ascending" : "descending"}` : "Sort by Total Parts"}>
                                            Total Parts
                                            <span className={`material-symbols-outlined text-[14px] ${fileSort?.key === "total_parts" ? "opacity-100 text-[#3ecf8e]" : "opacity-0 group-hover:opacity-60"}`}>
                                                {fileSort?.key === "total_parts" ? fileSort.direction === "asc" ? "arrow_upward" : "arrow_downward" : "unfold_more"}
                                            </span>
                                        </button>
                                    </div>
                                    <div aria-hidden="true"/>
                                </div>

                            {filteredFiles.map((file, index) => {
                                const {icon, color} = getFileIcon(file.name);
                                const progressPercent = fileProgressPercent(file);
                                const totalPartsValue = file.total_parts
                                    ?? file.totalParts
                                    ?? file.part_count
                                    ?? file.parts_count
                                    ?? (Array.isArray(file.links) ? file.links.length : undefined)
                                    ?? (Array.isArray(file.flinks) ? file.flinks.length : undefined);
                                const parsedTotalParts = totalPartsValue == null ? Number.NaN : Number(totalPartsValue);
                                const totalParts = Number.isFinite(parsedTotalParts) ? Math.max(0, Math.trunc(parsedTotalParts)) : null;
                                const descriptionLabel = formatFileDescription(file.description);
                                const isLast = index === filteredFiles.length - 1;
                                const itemKey = `file:${file.id}`;
                                const isSelected = selectedItems.has(itemKey);
                                const selectionItem = {
                                    key: itemKey,
                                    type: "file",
                                    id: file.id,
                                    name: file.name,
                                    directory: file.directory || "",
                                    is_deleted: Boolean(file.is_deleted),
                                    object: file
                                };

                                return (<div
                                    key={file.id}
                                    data-selection-id={itemKey}
                                    draggable={false}
                                    onMouseDown={(event) => beginMoveDrag(event, selectionItem)}
                                    onTouchStart={(event) => handleTouchItemStart(event, selectionItem)}
                                    onDragStart={(event) => {
                                        event.preventDefault();
                                        event.stopPropagation();
                                    }}
                                    onClick={(event) => handleSelectItem(selectionItem, event)}
                                    onContextMenu={(event) => handleItemContextMenu(event, selectionItem)}
                                    onDoubleClick={(event) => {
                                        if (isTrash || suppressClickRef.current) return;
                                        event.preventDefault();
                                        openSelectedItem(selectionItem);
                                    }}
                                    className={`group relative grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-3 py-3 select-none cursor-default transition-all duration-200 ease-out motion-reduce:transition-none sm:min-w-[1100px] sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] sm:px-4 sm:py-2.5 ${isSelected ? "bg-[#3ecf8e]/[0.08] ring-1 ring-inset ring-[#3ecf8e]/35" : "hover:bg-[#232323]"} ${isLast ? "" : "border-b border-[#2e2e2e]"}`}
                                    style={draggingKeys.has(itemKey) ? {
                                        opacity: 0, transform: "scale(0.995)", pointerEvents: "none",
                                    } : undefined}
                                >
                                    {/* Sequential database ID, displayed without zero padding. */}
                                    <div className="hidden font-mono text-xs tabular-nums text-[#898989] sm:block">
                                        {file.id ?? "—"}
                                    </div>

                                    {/* File name and type */}
                                    <div className="flex min-w-0 items-center gap-3">
                                        <span className={`material-symbols-outlined shrink-0 text-[18px] ${color}`} aria-hidden="true">
                                            {icon}
                                        </span>
                                        <div className="min-w-0">
                                            {isTrash ? (<p className="truncate text-sm text-[#fafafa]" title={file.name}>{file.name}</p>) : (<button
                                                type="button"
                                                draggable={false}
                                                title={file.name}
                                                className="block max-w-full select-none truncate text-left text-sm text-[#fafafa] transition-colors hover:text-white"
                                            >
                                                {file.name}
                                            </button>)}
                                            {descriptionLabel && <p className="mt-1 truncate text-[10px] text-[#a0b0a5]" title={descriptionLabel}>{descriptionLabel}</p>}
                                            <p className="mt-1 flex min-w-0 flex-wrap gap-x-2 gap-y-0.5 text-[11px] text-[#858585] sm:hidden">
                                                <span>ID {file.id ?? "—"}</span>
                                                <span>{formatFileSize(file.size)}</span>
                                                <span>{formatDate(file.modified_at)}</span>
                                                <span>{totalParts == null ? "Parts —" : `${totalParts} parts`}</span>
                                            </p>
                                        </div>
                                    </div>

                                    {/* Reading progress, shown only after a viewer has saved a position. */}
                                    <div className="hidden min-w-0 items-center gap-1.5 sm:flex">
                                        {progressPercent !== null && <>
                                            <span className="w-10 shrink-0 truncate text-[10px] tabular-nums text-[#9eb5a5]" title={fileProgressLabel(file)}>{fileProgressLabel(file)}</span>
                                            <div className="h-1 min-w-0 flex-1 overflow-hidden rounded-full bg-white/10" title={`Reading progress ${Math.round(progressPercent)}%`}>
                                                <span className="block h-full rounded-full bg-[#3ecf8e]" style={{width: progressPercent + "%"}}/>
                                            </div>
                                            <button type="button" data-selection-ignore onClick={(event) => {event.stopPropagation(); void onResetFileProgress?.(file);}}
                                                className="flex h-5 w-5 shrink-0 items-center justify-center rounded text-[#7f9a89] hover:bg-white/10 hover:text-[#3ecf8e]"
                                                aria-label={`Reset progress for ${file.name}`} title="Reset progress">
                                                <span className="material-symbols-outlined text-[14px]" aria-hidden="true">restart_alt</span>
                                            </button>
                                        </>}
                                    </div>

                                    {/* Content description */}
                                    {/* File size */}
                                    <div className="hidden font-mono text-xs tabular-nums text-[#898989] sm:block">
                                        {formatFileSize(file.size)}
                                    </div>

                                    {/* Last modified */}
                                    <div className="hidden text-xs tabular-nums text-[#898989] sm:block">
                                        {formatDate(file.modified_at)}
                                    </div>

                                    {/* Number of provider chunks */}
                                    <div className="hidden font-mono text-xs tabular-nums text-[#898989] sm:block">
                                        {totalParts ?? "—"}
                                    </div>

                                    {/* Per-file options */}
                                    <div
                                        data-selection-ignore
                                        onClick={(event) => event.stopPropagation()}
                                        onDoubleClick={(event) => event.stopPropagation()}
                                        className="flex min-w-0 items-center justify-end gap-1">
                                        {progressPercent !== null && <div className="flex shrink-0 items-center gap-1 text-[#3ecf8e] sm:hidden" data-selection-ignore>
                                            <span className="h-1.5 w-7 overflow-hidden rounded-full bg-white/10" title={"Reading progress " + Math.round(progressPercent) + "%"}>
                                                <span className="block h-full rounded-full bg-[#3ecf8e]" style={{width: progressPercent + "%"}}/>
                                            </span>
                                            <span className="text-[10px] tabular-nums">{fileProgressLabel(file)}</span>
                                            <button type="button" data-selection-ignore onClick={(event) => {event.stopPropagation(); void onResetFileProgress?.(file);}}
                                                className="flex h-5 w-5 shrink-0 items-center justify-center rounded text-[#7f9a89] hover:bg-white/10 hover:text-[#3ecf8e]"
                                                aria-label={"Reset progress for " + file.name} title="Reset progress">
                                                <span className="material-symbols-outlined text-[13px]" aria-hidden="true">restart_alt</span>
                                            </button>
                                        </div>}
                                        {!isTrash && <button type="button"
                                            onClick={(event) => {event.stopPropagation(); void onToggleFileFavorite?.(file);}}
                                            aria-label={file.favorite ? `Remove ${file.name} from favorites` : `Add ${file.name} to favorites`}
                                            aria-pressed={Boolean(file.favorite)}
                                            title={file.favorite ? "Remove from favorites" : "Add to favorites"}
                                            className={`flex h-8 w-8 items-center justify-center rounded-md transition-colors hover:bg-white/10 ${file.favorite ? "text-[#eec666]" : "text-[#777] hover:text-[#eec666]"}`}>
                                            <span className="material-symbols-outlined text-[18px]" style={{fontVariationSettings: "'FILL' " + (file.favorite ? 1 : 0)}}>star</span>
                                        </button>}
                                        <button
                                            type="button"
                                            onClick={(event) => handleItemMenuButton(event, selectionItem)}
                                            onContextMenu={(event) => {
                                                event.preventDefault();
                                                event.stopPropagation();
                                            }}
                                            title={isTrash ? "File options" : "File options"}
                                            aria-label={`Options for file ${file.name}`}
                                            className={iconBtn}
                                        >
                                            <span className="material-symbols-outlined text-[18px]">more_vert</span>
                                        </button>
                                    </div>
                                </div>);
                            })}
                            </div>
                        </div>}
                    </div>))}
                    {isHomeFolder && !isTrash && !isSearching && (() => {
                        if (!favoriteFolders.length && !favoriteFiles.length) return null;
                        return <section className="mt-10 border-t border-[#343434] pt-6">
                            <h3 className="mb-3 flex items-center gap-2 text-sm font-semibold text-[#d2ded6]">
                                <span className="material-symbols-outlined text-[18px] text-[#eec666]" style={{fontVariationSettings: "'FILL' 1"}} aria-hidden="true">star</span>
                                Favorites
                            </h3>
                            {favoriteFolders.length > 0 && <div className="mb-6">
                                <h4 className="mb-3 flex items-center gap-2 text-sm font-medium text-[#b4b4b4]">
                                    <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">folder</span>
                                    Folders
                                </h4>
                                <div className="grid min-w-0 grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
                                    {favoriteFolders.map(folder => {
                                        const displayName = String(folder.path || "").split("/").pop();
                                        return <div key={"favorite-folder:" + folder.id}
                                            className="group relative min-h-[112px] min-w-0 select-none rounded-lg border border-[#2e2e2e] bg-[#1f1f1f] p-4 text-left transition-colors hover:border-[#4d4d4d] hover:bg-[#232323]">
                                            <button type="button" onClick={() => openFolder(folder.path)}
                                                className="block w-full min-w-0 select-none text-left">
                                                <span className="material-symbols-outlined text-[36px] text-[#898989] transition-colors group-hover:text-[#3ecf8e]" style={{fontVariationSettings: "'FILL' 1"}} aria-hidden="true">folder</span>
                                                <p className="mt-3 truncate text-sm text-[#fafafa]" title={displayName}>{displayName}</p>
                                            </button>
                                            <button type="button" data-selection-ignore onClick={() => void onToggleFolderFavorite?.(folder)}
                                                aria-label={`Remove ${displayName} from favorites`} title="Remove from favorites"
                                                className="absolute right-2 top-2 flex h-8 w-8 items-center justify-center rounded-md text-[#eec666] transition-colors hover:bg-white/10">
                                                <span className="material-symbols-outlined text-[18px]" style={{fontVariationSettings: "'FILL' 1"}}>star</span>
                                            </button>
                                        </div>;
                                    })}
                                </div>
                            </div>}
                            {favoriteFiles.length > 0 && <div>
                                <h4 className="mb-3 flex items-center gap-2 text-sm font-medium text-[#b4b4b4]">
                                    <span className="material-symbols-outlined text-[18px] text-[#898989]" aria-hidden="true">description</span>
                                    Files
                                </h4>
                                <div ref={resetFavoriteFileListScroll} className="min-w-0 overflow-x-auto rounded-lg border border-[#2e2e2e] bg-[#1c1c1c]" style={{overflowAnchor: "none"}}>
                                    <div className="min-w-0 sm:min-w-[1100px]">
                                        <div className="hidden sm:grid sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] items-center gap-3 border-b border-[#2e2e2e] bg-[#1f1f1f] px-4 py-2.5">
                                            {["ID", "Name", "", "Size", "Date Modified", "Total Parts", ""].map((label, index) => (
                                                <div key={`favorite-file-heading-${index}`} aria-hidden={index === 2 || index === 7 ? "true" : undefined}>
                                                    {label ? (
                                                        <span className="group inline-flex items-center gap-1 rounded-sm text-left text-xs font-medium text-[#a8b5ad]">
                                                            {label}
                                                            <span className={`material-symbols-outlined text-[14px] ${index === 1 ? "opacity-100 text-[#3ecf8e]" : "opacity-0"}`}>
                                                                {index === 1 ? "arrow_upward" : "unfold_more"}
                                                            </span>
                                                        </span>
                                                    ) : null}
                                                </div>
                                            ))}
                                        </div>
                                        {favoriteFiles.map((file, index) => {
                                            const item = {key: "file:" + file.id, type: "file", id: file.id, name: file.name,
                                                directory: file.directory || "", is_deleted: Boolean(file.is_deleted), object: file};
                                            const icon = getFileIcon(file.name);
                                            const isLast = index === favoriteFiles.length - 1;
                                            return <div key={"favorite-file:" + file.id}
                                                className={`group relative grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-3 px-3 py-3 select-none cursor-default transition-all duration-200 ease-out motion-reduce:transition-none sm:min-w-[1100px] sm:grid-cols-[64px_minmax(280px,3fr)_124px_110px_150px_100px_72px] sm:px-4 sm:py-2.5 ${isLast ? "" : "border-b border-[#2e2e2e]"}`}>
                                                <div className="hidden font-mono text-xs tabular-nums text-[#898989] sm:block">{file.id ?? "—"}</div>
                                                <button type="button" onClick={() => openSelectedItem(item)}
                                                    className="flex min-w-0 items-center gap-3 text-left">
                                                    <span className={`material-symbols-outlined shrink-0 text-[18px] ${icon.color}`} aria-hidden="true">{icon.icon}</span>
                                                    <span className="min-w-0 truncate text-sm text-[#fafafa]" title={file.name}>{file.name}</span>
                                                </button>
                                                <div className="hidden sm:block"/>
                                                <div className="hidden font-mono text-xs tabular-nums text-[#898989] sm:block">{formatFileSize(file.size)}</div>
                                                <div className="hidden text-xs tabular-nums text-[#898989] sm:block">{formatDate(file.modified_at)}</div>
                                                <div className="hidden font-mono text-xs tabular-nums text-[#898989] sm:block">{file.total_parts ?? file.totalParts ?? file.part_count ?? file.parts_count ?? "—"}</div>
                                                <div className="flex min-w-0 items-center justify-end gap-1" data-selection-ignore>
                                                    <button type="button" onClick={(event) => {event.stopPropagation(); void onToggleFileFavorite?.(file);}}
                                                            aria-label={`Remove ${file.name} from favorites`} title="Remove from favorites"
                                                            className="flex h-8 w-8 items-center justify-center rounded-md text-[#eec666] transition-colors hover:bg-white/10">
                                                            <span className="material-symbols-outlined text-[18px]" style={{fontVariationSettings: "'FILL' 1"}}>star</span>
                                                        </button>
                                                        <button type="button" onClick={(event) => {event.stopPropagation(); openFolder(file.directory || "");}}
                                                            title="Show file location" aria-label={`Show location of ${file.name}`}
                                                            className="flex h-8 w-8 items-center justify-center rounded-md text-[#a8b5ad] transition-colors hover:bg-white/10 hover:text-[#3ecf8e]">
                                                            <span className="material-symbols-outlined text-[18px]">visibility</span>
                                                        </button>
                                                </div>
                                            </div>;
                                        })}
                                    </div>
                                </div>
                            </div>}
                        </section>;
                    })()}
                </>)}
                {marquee && (<div
                    aria-hidden="true"
                    className="pointer-events-none absolute z-30 rounded-sm border border-[#3ecf8e] bg-[#3ecf8e]/15"
                    style={{left: marquee.left, top: marquee.top, width: marquee.width, height: marquee.height}}
                />)}
            </div>
        </main>
    </div>);
}
