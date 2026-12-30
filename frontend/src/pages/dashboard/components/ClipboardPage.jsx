import {useModalBack} from "../../../useModalBack.js";
import {useCallback, useEffect, useRef, useState} from "react";
import {useLocation, useNavigate} from "react-router-dom";
import {API_URL, getDirectUploadApiUrl} from "../../../api.js";
import {ThemeToggle} from "../../../ThemeContext.jsx";
import {endAuthSession, getToken} from "../utils.js";
import {readClipboardCache, syncClipboardCache, writeClipboardCache} from "../clipboardCache.js";
import {PDFDocumentViewer} from "./FileContentPreview.jsx";

const CLIPBOARD_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);
const MAX_CLIPBOARD_FILE_BYTES = 10_000_000;
const MAX_CLIPBOARD_ATTACHMENTS = 20;

function readBlobAsDataUrl(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => typeof reader.result === "string"
            ? resolve(reader.result)
            : reject(new Error("Could not read this clipboard file."));
        reader.onerror = () => reject(new Error("Could not read this clipboard file."));
        reader.readAsDataURL(blob);
    });
}

function inferClipboardMimeType(file) {
    if (file.type) return file.type.toLowerCase();
    const extension = String(file.name || "").split(".").pop().toLowerCase();
    const knownTypes = {
        pdf: "application/pdf",
        mp3: "audio/mpeg",
        m4a: "audio/mp4",
        aac: "audio/aac",
        wav: "audio/wav",
        ogg: "audio/ogg",
        opus: "audio/opus",
        flac: "audio/flac",
        mp4: "video/mp4",
        mkv: "video/x-matroska",
        png: "image/png",
        jpg: "image/jpeg",
        jpeg: "image/jpeg",
        webp: "image/webp",
        gif: "image/gif",
        avif: "image/avif",
        svg: "image/svg+xml",
    };
    return knownTypes[extension] || "application/octet-stream";
}

async function prepareClipboardFile(source) {
    if (!(source instanceof Blob)) throw new Error("Choose or paste a file first.");
    if (source.size > MAX_CLIPBOARD_FILE_BYTES) {
        throw new Error("Clipboard files must be 10 MB or smaller.");
    }
    if (source.size <= 0) throw new Error("Empty files cannot be saved to the clipboard.");

    const rawDataUrl = await readBlobAsDataUrl(source);
    const mimeType = inferClipboardMimeType(source);
    const comma = rawDataUrl.indexOf(",");
    if (comma < 0) throw new Error("Could not prepare this clipboard file.");
    // FileReader may use application/octet-stream when a pasted File has no
    // browser MIME type. Rebuild only the Data URL header using the MIME type
    // inferred from its filename; the original base64 bytes remain untouched.
    const dataUrl = `data:${mimeType};base64,${rawDataUrl.slice(comma + 1)}`;
    const name = String(source.name || "Clipboard file").trim().slice(0, 255) || "Clipboard file";
    return {dataUrl, mimeType, name, size: source.size};
}

function getClipboardItemData(item) {
    if (item?.type === "image") return item.image_data || "";
    if (item?.type === "file") return item.file_data || "";
    return "";
}

function getClipboardItemMimeType(item) {
    if (item?.mime_type) return String(item.mime_type).toLowerCase();
    const header = getClipboardItemData(item).split(",", 1)[0] || "";
    return header.startsWith("data:") ? header.slice(5).replace(";base64", "").toLowerCase() : "";
}

function isClipboardImage(item) {
    return item?.type === "image" || getClipboardItemMimeType(item).startsWith("image/");
}

function isClipboardPreviewable(item) {
    const mimeType = getClipboardItemMimeType(item);
    return isClipboardImage(item) || mimeType === "application/pdf" || mimeType.startsWith("audio/");
}

function clipboardDataToBlob(dataUrl, fallbackMimeType = "application/octet-stream") {
    const [header, encoded] = String(dataUrl || "").split(",", 2);
    if (!encoded) throw new Error("This saved clipboard file is empty or invalid.");
    const mimeType = header?.startsWith("data:")
        ? header.slice(5).replace(";base64", "")
        : fallbackMimeType;
    const binary = atob(encoded);
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
    return new Blob([bytes], {type: mimeType || fallbackMimeType});
}

async function copyImageToClipboard(item) {
    if (!window.isSecureContext || !navigator.clipboard?.write || typeof ClipboardItem === "undefined") {
        throw new Error("Your browser does not support copying images to the system clipboard here.");
    }

    const [header, encoded] = String(item.image_data || "").split(",", 2);
    const mimeType = item.mime_type || header?.slice(5).replace(";base64", "");
    if (!encoded || !CLIPBOARD_IMAGE_TYPES.has(mimeType)) {
        throw new Error("This saved clipboard image is invalid.");
    }
    const binary = atob(encoded);
    const bytes = new Uint8Array(binary.length);
    for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
    let imageBlob = new Blob([bytes], {type: mimeType});

    // Chromium's system clipboard write support is most consistent with PNG.
    // Convert JPEG/WebP clips to PNG before copying them back to the OS clipboard.
    if (mimeType !== "image/png") {
        const bitmap = await createImageBitmap(imageBlob);
        try {
            const canvas = document.createElement("canvas");
            canvas.width = bitmap.width;
            canvas.height = bitmap.height;
            const context = canvas.getContext("2d");
            if (!context) throw new Error("Could not prepare this image for the system clipboard.");
            context.drawImage(bitmap, 0, 0);
            imageBlob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
            if (!imageBlob) throw new Error("Could not convert this image for the system clipboard.");
        } finally {
            bitmap.close?.();
        }
    }

    await navigator.clipboard.write([new ClipboardItem({"image/png": imageBlob})]);
}


function formatCreatedAt(value) {
    if (!value) return "Saved";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "Saved";
    return date.toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        year: "numeric",
        hour: "numeric",
        minute: "2-digit",
    });
}

async function copyTextToClipboard(value) {
    if (navigator.clipboard?.writeText && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
        return;
    }

    const textarea = document.createElement("textarea");
    textarea.value = value;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    textarea.style.pointerEvents = "none";
    document.body.appendChild(textarea);
    textarea.select();
    const copied = document.execCommand("copy");
    textarea.remove();

    if (!copied) throw new Error("Your browser did not allow clipboard access.");
}

/**
 * Account-synchronised text and image clipboard. Entries are stored by the API,
 * not in browser storage, so the same signed-in account can access them
 * from another device.
 */
export default function ClipboardPage() {
    const navigate = useNavigate();
    const location = useLocation();
    const [items, setItems] = useState([]);
    const [loading, setLoading] = useState(true);
    const [refreshing, setRefreshing] = useState(false);
    const [composerOpen, setComposerOpen] = useState(false);
    const [draft, setDraft] = useState("");
    const [titleDraft, setTitleDraft] = useState("");
    const [fileDrafts, setFileDrafts] = useState([]);
    const [editingItemId, setEditingItemId] = useState(null);
    const [preparingFile, setPreparingFile] = useState(false);
    const [saving, setSaving] = useState(false);
    const [deletingId, setDeletingId] = useState(null);
    const [copiedId, setCopiedId] = useState(null);
    const [previewItem, setPreviewItem] = useState(null);
    const [error, setError] = useState("");
    const [notice, setNotice] = useState("");
    const textareaRef = useRef(null);
    const fileInputRef = useRef(null);
    const feedbackTimerRef = useRef(null);
    const [previewUrl, setPreviewUrl] = useState("");
    useModalBack(composerOpen, () => {
        if (saving || preparingFile) return;
        setComposerOpen(false);
        setDraft("");
        setTitleDraft("");
        setFileDrafts([]);
        setEditingItemId(null);
        setError("");
    }, 200);
    useModalBack(Boolean(previewItem), () => setPreviewItem(null), 300);

    const loadClipboard = useCallback(async ({quiet = false} = {}) => {
        const token = getToken();
        if (!token) {
            navigate("/login", {replace: true});
            return;
        }

        if (quiet) setRefreshing(true);
        else setLoading(true);
        setError("");

        try {
            // Fetch the authoritative Discord-backed document only after this
            // page is opened. Keep the loading state visible until it completes.
            const freshItems = await syncClipboardCache(token);
            if (getToken() !== token) return;
            setItems(freshItems);
        } catch (loadError) {
            if (getToken() !== token) return;
            // The account-scoped IndexedDB snapshot is an offline fallback only;
            // it must never trigger a background Discord read during app startup.
            const cachedItems = await readClipboardCache(token);
            if (getToken() !== token) return;
            if (Array.isArray(cachedItems)) setItems(cachedItems);
            setError(loadError instanceof Error ? loadError.message : "Could not load your clipboard.");
        } finally {
            setLoading(false);
            setRefreshing(false);
        }
    }, [navigate]);

    useEffect(() => {
        void loadClipboard();
    }, [loadClipboard]);

    useEffect(() => () => {
        if (feedbackTimerRef.current !== null) window.clearTimeout(feedbackTimerRef.current);
    }, []);

    useEffect(() => {
        if (!previewItem) {
            setPreviewUrl("");
            return undefined;
        }

        let objectUrl = "";
        try {
            const dataUrl = getClipboardItemData(previewItem);
            const blob = clipboardDataToBlob(dataUrl, getClipboardItemMimeType(previewItem));
            objectUrl = URL.createObjectURL(blob);
            setPreviewUrl(objectUrl);
        } catch (previewError) {
            setError(previewError instanceof Error ? previewError.message : "Could not prepare this preview.");
        }

        const previousOverflow = document.body.style.overflow;
        const handleKeyDown = (event) => {
            if (event.key === "Escape") setPreviewItem(null);
        };

        document.body.style.overflow = "hidden";
        window.addEventListener("keydown", handleKeyDown);
        return () => {
            document.body.style.overflow = previousOverflow;
            window.removeEventListener("keydown", handleKeyDown);
            if (objectUrl) URL.revokeObjectURL(objectUrl);
        };
    }, [previewItem]);

    const resetComposer = useCallback(() => {
        setComposerOpen(false);
        setDraft("");
        setTitleDraft("");
        setFileDrafts([]);
        setEditingItemId(null);
        setError("");
    }, []);

    const openComposer = useCallback(() => {
        setDraft("");
        setTitleDraft("");
        setFileDrafts([]);
        setEditingItemId(null);
        setPreparingFile(false);
        setError("");
        setNotice("");
        setComposerOpen(true);
    }, []);

    const chooseFile = useCallback(() => {
        setError("");
        if (!composerOpen) {
            setDraft("");
            setTitleDraft("");
            setFileDrafts([]);
            setEditingItemId(null);
            setComposerOpen(true);
        }
        fileInputRef.current?.click();
    }, [composerOpen]);

    const appendClipboardFiles = useCallback(async (files) => {
        const selectedFiles = Array.from(files || []).filter((file) => file instanceof Blob);
        if (!selectedFiles.length || preparingFile) return;

        const availableSlots = MAX_CLIPBOARD_ATTACHMENTS - fileDrafts.length;
        if (availableSlots <= 0) {
            setError(`A clipboard entry can contain at most ${MAX_CLIPBOARD_ATTACHMENTS} attachments.`);
            return;
        }

        setPreparingFile(true);
        setError("");
        setNotice("");
        const prepared = [];
        const failures = [];
        for (const file of selectedFiles.slice(0, availableSlots)) {
            try {
                prepared.push(await prepareClipboardFile(file));
            } catch (fileError) {
                failures.push(fileError instanceof Error ? fileError.message : "Could not add one of the files.");
            }
        }

        if (selectedFiles.length > availableSlots) {
            failures.push(`Only ${availableSlots} more attachment(s) fit in this entry.`);
        }
        if (prepared.length) {
            setFileDrafts((current) => [...current, ...prepared]);
            setComposerOpen(true);
            setNotice(`${prepared.length} file(s) added. Each attachment can be up to 10 MB.`);
        }
        if (failures.length) setError(failures.join(" "));
        setPreparingFile(false);
    }, [fileDrafts.length, preparingFile]);

    const handleFileSelected = useCallback(async (event) => {
        const selected = Array.from(event.target.files || []);
        event.target.value = "";
        if (!selected.length) return;
        setComposerOpen(true);
        await appendClipboardFiles(selected);
    }, [appendClipboardFiles]);

    const handlePagePaste = useCallback(async (event) => {
        const pastedFiles = Array.from(event.clipboardData?.files || []).filter((file) => file instanceof File);
        const clipboardFiles = Array.from(event.clipboardData?.items || [])
            .filter((item) => item.kind === "file")
            .map((item) => item.getAsFile?.())
            .filter(Boolean);
        const files = pastedFiles.length ? pastedFiles : clipboardFiles;

        if (files.length) {
            event.preventDefault();
            if (!composerOpen) {
                setDraft("");
                setTitleDraft("");
                setFileDrafts([]);
                setEditingItemId(null);
                setComposerOpen(true);
            }
            await appendClipboardFiles(files);
            return;
        }

        if (composerOpen) return;
        const target = event.target;
        if (target instanceof Element && target.closest("input, textarea, select, [contenteditable='true']")) return;

        const pastedText = event.clipboardData?.getData("text/plain");
        if (!pastedText) return;

        event.preventDefault();
        setDraft(pastedText);
        setTitleDraft("");
        setFileDrafts([]);
        setEditingItemId(null);
        setError("");
        setNotice("");
        setComposerOpen(true);
    }, [appendClipboardFiles, composerOpen]);

    const openEditComposer = useCallback((item) => {
        const isComposite = item.type === "entry";
        const attachments = isComposite
            ? (Array.isArray(item.attachments) ? item.attachments : []).map((attachment) => ({
                dataUrl: attachment.file_data || "",
                mimeType: attachment.mime_type || "application/octet-stream",
                name: attachment.name || "Clipboard file",
                size: Number(attachment.size || 0),
            }))
            : (item.type === "file" || item.type === "image")
                ? [{
                    dataUrl: getClipboardItemData(item),
                    mimeType: getClipboardItemMimeType(item),
                    name: item.name || "Clipboard file",
                    size: Number(item.size || 0),
                }]
                : [];

        setEditingItemId(item.id);
        setTitleDraft(isComposite ? item.title || "" : "");
        setDraft(isComposite || item.type === "text" ? item.content || "" : "");
        setFileDrafts(attachments);
        setPreparingFile(false);
        setError("");
        setNotice("");
        setComposerOpen(true);
    }, []);

    const saveClip = useCallback(async (event) => {
        event.preventDefault();
        const token = getToken();
        if (!token) {
            navigate("/login", {replace: true});
            return;
        }
        if (!draft.trim() && !fileDrafts.length) {
            setError("Add text or at least one attachment before saving.");
            textareaRef.current?.focus();
            return;
        }
        setSaving(true);
        setError("");
        setNotice("");

        try {
            // Base64 expands each attachment. Send file-bearing requests directly
            // to the active API origin instead of routing large bodies through Vercel.
            const clipboardApiUrl = fileDrafts.length ? await getDirectUploadApiUrl() : API_URL;
            const isEditing = Boolean(editingItemId);
            const response = await fetch(
                clipboardApiUrl + "/auth/clipboard" + (isEditing ? "/" + encodeURIComponent(editingItemId) : ""),
                {
                    method: isEditing ? "PUT" : "POST",
                    headers: {
                        Authorization: "Bearer " + token,
                        "Content-Type": "application/json",
                        Accept: "application/json",
                    },
                    cache: "no-store",
                    body: JSON.stringify({
                        title: titleDraft,
                        content: draft,
                        attachments: fileDrafts.map((attachment) => ({
                            file_data: attachment.dataUrl,
                            mime_type: attachment.mimeType,
                            name: attachment.name,
                        })),
                    }),
                },
            );
            const payload = await response.json().catch(() => null);

            if (response.status === 401) {
                endAuthSession(token);
                navigate("/login", {replace: true});
                return;
            }
            if (!response.ok) {
                throw new Error(payload?.detail || payload?.message || "Could not save clipboard entry (HTTP " + response.status + ").");
            }

            const nextItems = isEditing
                ? items.map((entry) => entry.id === payload.id ? payload : entry)
                : [payload, ...items];
            setItems(nextItems);
            await writeClipboardCache(token, nextItems);
            resetComposer();
            setNotice(isEditing
                ? "Clipboard entry updated."
                : "Clipboard entry saved. It is now available anywhere you sign in.");
        } catch (saveError) {
            setError(saveError instanceof Error ? saveError.message : "Could not save this clipboard entry.");
        } finally {
            setSaving(false);
        }
    }, [draft, titleDraft, fileDrafts, editingItemId, navigate, items, resetComposer]);

    const downloadClip = useCallback((item) => {
        try {
            const blob = clipboardDataToBlob(getClipboardItemData(item), getClipboardItemMimeType(item));
            const url = URL.createObjectURL(blob);
            const anchor = document.createElement("a");
            anchor.href = url;
            anchor.download = item.name || "clipboard-file";
            anchor.style.display = "none";
            document.body.appendChild(anchor);
            anchor.click();
            anchor.remove();
            window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
            setNotice("File download started.");
        } catch (downloadError) {
            setError(downloadError instanceof Error ? downloadError.message : "Could not download this clipboard file.");
        }
    }, []);

    const copyClip = useCallback(async (item) => {
        try {
            const mimeType = getClipboardItemMimeType(item);
            const isImage = item.type === "image"
                || (item.type === "file" && CLIPBOARD_IMAGE_TYPES.has(mimeType));
            if (isImage) {
                const imageItem = item.type === "image"
                    ? item
                    : {...item, type: "image", image_data: item.file_data};
                await copyImageToClipboard(imageItem);
            } else if (item.type === "file") {
                downloadClip(item);
                return;
            } else {
                await copyTextToClipboard(item.content);
            }
            setCopiedId(item.id);
            setNotice(isImage ? "Image copied to this device's clipboard." : "Text copied to this device's clipboard.");
            if (feedbackTimerRef.current !== null) window.clearTimeout(feedbackTimerRef.current);
            feedbackTimerRef.current = window.setTimeout(() => setCopiedId(null), 1800);
        } catch (copyError) {
            setError(copyError instanceof Error ? copyError.message : "Could not copy this clipboard entry.");
        }
    }, [downloadClip]);

    const deleteClip = useCallback(async (item) => {
        const token = getToken();
        if (!token) {
            navigate("/login", {replace: true});
            return;
        }

        setDeletingId(item.id);
        setError("");
        setNotice("");
        try {
            const response = await fetch(API_URL + "/auth/clipboard/" + encodeURIComponent(item.id), {
                method: "DELETE",
                headers: {Authorization: "Bearer " + token, Accept: "application/json"},
            });
            const payload = await response.json().catch(() => null);

            if (response.status === 401) {
                endAuthSession(token);
                navigate("/login", {replace: true});
                return;
            }
            if (!response.ok) {
                throw new Error(payload?.detail || payload?.message || "Could not delete clipboard entry (HTTP " + response.status + ").");
            }

            const nextItems = items.filter((entry) => entry.id !== item.id);
            setItems(nextItems);
            await writeClipboardCache(token, nextItems);
            setNotice("Clipboard entry deleted.");
        } catch (deleteError) {
            setError(deleteError instanceof Error ? deleteError.message : "Could not delete this clipboard entry.");
        } finally {
            setDeletingId(null);
        }
    }, [items, navigate]);

    const renderComposer = (inline = false) => (
                    <form onSubmit={saveClip} className={"clipboard-composer overflow-hidden rounded-xl border " + (inline ? "m-3" : "mb-6")}>
                    <div className="clipboard-card-heading flex items-center justify-between gap-3 border-b px-4 py-3">
                        <div className="flex min-w-0 items-center gap-2">
                            <span className="material-symbols-outlined clipboard-accent" aria-hidden="true">{inline ? "edit" : "edit_note"}</span>
                            <h3 className="text-sm font-semibold">{inline ? "Edit clipboard entry" : "New clipboard entry"}</h3>
                        </div>
                        <span className="clipboard-muted text-[10px] tabular-nums">
                            {preparingFile ? "Preparing attachments…" : `${draft.length.toLocaleString()} characters · ${fileDrafts.length} attachment(s)`}
                        </span>
                    </div>
                    <div className="space-y-3 p-4">
                        <input
                            type="text"
                            value={titleDraft}
                            onChange={(event) => setTitleDraft(event.target.value)}
                            maxLength={255}
                            placeholder="Title (optional)"
                            aria-label="Optional clipboard title"
                            className="clipboard-title-input block w-full shrink-0 rounded-lg border px-3 py-2 text-sm outline-none" style={{height: "40px", minHeight: "40px", maxHeight: "40px"}}
                        />
                        <textarea
                            ref={textareaRef}
                            autoFocus
                            value={draft}
                            onChange={(event) => setDraft(event.target.value)}
                            onKeyDown={(event) => {
                                if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
                                    event.preventDefault();
                                    event.currentTarget.form?.requestSubmit();
                                }
                            }}
                            rows={7}
                            wrap="off"
                            placeholder="Paste or type text here…"
                            aria-label="Clipboard text"
                            className="clipboard-textarea w-full resize-y rounded-lg border px-3 py-3 text-sm leading-6 outline-none"
                        />
                        {fileDrafts.length > 0 && <div className="space-y-2">
                            <p className="clipboard-muted text-[11px] font-medium">Attachments ({fileDrafts.length}/{MAX_CLIPBOARD_ATTACHMENTS})</p>
                            {fileDrafts.map((attachment, index) => (
                                <div key={`${attachment.name}-${index}`} className="clipboard-image-draft flex flex-wrap items-center gap-3 rounded-lg border p-3">
                                    {attachment.mimeType.startsWith("image/") ? (
                                        <img src={attachment.dataUrl} alt={attachment.name} className="clipboard-image-draft-preview"/>
                                    ) : (
                                        <div className="clipboard-empty-icon flex h-12 w-12 shrink-0 items-center justify-center rounded-lg">
                                            <span className="material-symbols-outlined text-[25px]" aria-hidden="true">
                                                {attachment.mimeType === "application/pdf" ? "picture_as_pdf" : attachment.mimeType.startsWith("audio/") ? "audio_file" : "draft"}
                                            </span>
                                        </div>
                                    )}
                                    <div className="min-w-0 flex-1">
                                        <p className="truncate text-xs font-semibold">{attachment.name}</p>
                                        <p className="clipboard-muted mt-1 text-[10px]">{(attachment.size / 1024).toFixed(0)} KB · {attachment.mimeType}</p>
                                    </div>
                                    <button type="button" onClick={() => setFileDrafts((current) => current.filter((_, fileIndex) => fileIndex !== index))}
                                            disabled={saving} className="clipboard-secondary-button">Remove</button>
                                </div>
                            ))}
                        </div>}
                        <div className="flex flex-wrap items-center justify-between gap-3">
                            <div className="flex flex-wrap items-center gap-2">
                                <p className="clipboard-muted mr-2 text-[11px]">
                                    {preparingFile ? "Preparing files…" : "Ctrl+Enter to save"}
                                </p>
                                <button type="button" onClick={chooseFile} disabled={saving || preparingFile || fileDrafts.length >= MAX_CLIPBOARD_ATTACHMENTS}
                                        className="clipboard-secondary-button">Add files</button>
                            </div>
                            <div className="flex items-center gap-2">
                                <button type="button" onClick={resetComposer}
                                        disabled={saving || preparingFile} className="clipboard-secondary-button">Cancel</button>
                                <button type="submit" disabled={saving || preparingFile || (!fileDrafts.length && !draft.trim())}
                                        className="clipboard-primary-button">
                                    <span className="material-symbols-outlined text-[17px]" aria-hidden="true">{saving ? "progress_activity" : "save"}</span>
                                    {saving ? "Saving…" : editingItemId ? "Update entry" : "Save entry"}
                                </button>
                            </div>
                        </div>
                    </div>
                </form>
    );

    return <div className="clipboard-page min-h-screen" onPaste={handlePagePaste}>
        <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={handleFileSelected}
            aria-label="Choose a clipboard file"
        />
        <header className="clipboard-topbar sticky top-0 z-40 flex min-h-14 items-center justify-between gap-3 border-b px-4 py-2.5 sm:px-6">
            <div className="flex min-w-0 items-center gap-3">
                <button type="button" onClick={() => navigate(location.state?.returnTo || "/home", {replace: true})}
                        className="clipboard-icon-button" aria-label="Back to files" title="Back to files">
                    <span className="material-symbols-outlined" aria-hidden="true">arrow_back</span>
                </button>
                <div className="flex min-w-0 items-center gap-2.5">
                    <div className="clipboard-brand-icon flex h-9 w-9 shrink-0 items-center justify-center rounded-lg">
                        <span className="material-symbols-outlined text-[20px]" aria-hidden="true">content_paste</span>
                    </div>
                    <div className="min-w-0">
                        <h1 className="truncate text-sm font-semibold">Cross-device clipboard</h1>
                        <p className="clipboard-muted hidden text-[11px] sm:block">Text and files under 10 MB, wherever you sign in</p>
                    </div>
                </div>
            </div>
            <div className="flex shrink-0 items-center gap-2">
                <button type="button" onClick={() => void loadClipboard({quiet: true})}
                        className="clipboard-icon-button" aria-label="Refresh clipboard" title="Refresh clipboard"
                        disabled={refreshing || loading}>
                    <span className={"material-symbols-outlined text-[19px]" + (refreshing ? " animate-spin" : "")} aria-hidden="true">refresh</span>
                </button>
                <ThemeToggle/>
            </div>
        </header>

        <main className="clipboard-main mx-auto w-full max-w-5xl px-4 py-7 sm:px-6 sm:py-10">
            <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
                <div>
                    <p className="clipboard-eyebrow mb-2">PERSONAL WORKSPACE</p>
                    <h2 className="text-2xl font-semibold tracking-tight sm:text-3xl">Your clipboard</h2>
                    <p className="clipboard-muted mt-2 max-w-xl text-sm leading-6">
                        Combine text, an optional title, and multiple files under 10 MB each, then pick the entry up from another device.
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <button type="button" onClick={openComposer} className="clipboard-primary-button">
                        <span className="material-symbols-outlined text-[19px]" aria-hidden="true">edit_note</span>
                        New clip
                    </button>
                </div>
            </div>

            <div className="clipboard-hint mb-6 flex items-start gap-3 rounded-xl border px-4 py-3.5">
                <span className="material-symbols-outlined mt-0.5 text-[20px]" aria-hidden="true">sync</span>
                <div>
                    <p className="text-xs font-semibold">Synced to your account</p>
                    <p className="clipboard-muted mt-1 text-xs leading-5">
                        Open New clip to write text, add multiple files, or combine both. Each attachment can be up to 10 MB. Images, audio, and PDFs can be previewed here.
                    </p>
                </div>
            </div>

            {notice && <div role="status" className="clipboard-notice mb-4 rounded-lg px-3 py-2.5 text-xs">{notice}</div>}
            {error && <div role="alert" className="clipboard-error mb-4 rounded-lg px-3 py-2.5 text-xs">{error}</div>}

            {composerOpen && !editingItemId && renderComposer(false)}

            <div className="mb-3 flex items-center justify-between gap-3">
                <h3 className="text-sm font-semibold">Saved entries</h3>
                <span className="clipboard-muted text-[11px]">{items.length.toLocaleString()} {items.length === 1 ? "entry" : "entries"}</span>
            </div>

            {loading ? (
                <div className="clipboard-empty-state rounded-xl border px-5 py-12 text-center">
                    <span className="material-symbols-outlined mb-3 animate-spin text-[28px]" aria-hidden="true">progress_activity</span>
                    <p className="text-sm font-medium">Loading your clipboard…</p>
                </div>
            ) : items.length === 0 ? (
                <div className="clipboard-empty-state rounded-xl border px-5 py-14 text-center">
                    <div className="clipboard-empty-icon mx-auto mb-4 flex h-14 w-14 items-center justify-center rounded-2xl">
                        <span className="material-symbols-outlined text-[28px]" aria-hidden="true">content_paste</span>
                    </div>
                    <p className="text-sm font-semibold">Your clipboard is empty</p>
                    <p className="clipboard-muted mx-auto mt-2 max-w-md text-xs leading-5">
                        Paste text or files with Ctrl+V, choose Add files, or write text. Each attachment can be up to 10 MB.
                    </p>
                    <button type="button" onClick={openComposer} className="clipboard-secondary-button mt-5">
                        <span className="material-symbols-outlined text-[17px]" aria-hidden="true">add</span>
                        Add your first clip
                    </button>
                </div>
            ) : (
                <div className="space-y-3">
                    {items.map((item) => {
                        const isComposite = item.type === "entry";
                        const textContent = isComposite || item.type === "text" ? item.content || "" : "";
                        const attachments = isComposite
                            ? (Array.isArray(item.attachments) ? item.attachments : []).map((attachment, index) => ({
                                ...attachment,
                                id: `${item.id}-attachment-${index}`,
                                type: "file",
                                file_data: attachment.file_data || "",
                            }))
                            : (item.type === "file" || item.type === "image") ? [item] : [];
                        return <article key={item.id} className="clipboard-entry overflow-hidden rounded-xl border">
                            <div className="clipboard-card-heading flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2.5">
                                <div className="flex min-w-0 items-center gap-2">
                                    <span className="material-symbols-outlined clipboard-accent text-[18px]" aria-hidden="true">
                                        {attachments.length ? "attach_file" : "description"}
                                    </span>
                                    <div className="min-w-0">
                                        <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-0.5">
                                            <p className="clipboard-muted text-[11px]">{formatCreatedAt(item.created_at)}</p>
                                            {item.title && <p className="truncate text-xs font-semibold">{item.title}</p>}
                                        </div>
                                    </div>
                                </div>
                                <div className="flex items-center gap-2">
                                    <button type="button" onClick={() => openEditComposer(item)}
                                            className="clipboard-entry-copy" aria-label="Edit clipboard entry" title="Edit entry">
                                        <span className="material-symbols-outlined text-[16px]" aria-hidden="true">edit</span>
                                        <span>Edit</span>
                                    </button>
                                    {textContent.trim() && <button type="button" onClick={() => void copyClip({id: item.id, type: "text", content: textContent})}
                                            className="clipboard-entry-copy" aria-label="Copy entry text" title="Copy text">
                                        <span className="material-symbols-outlined text-[16px]" aria-hidden="true">{copiedId === item.id ? "check" : "content_copy"}</span>
                                        <span>{copiedId === item.id ? "Copied" : "Copy text"}</span>
                                    </button>}
                                    <button type="button" onClick={() => void deleteClip(item)}
                                            disabled={deletingId === item.id}
                                            className="clipboard-entry-delete" aria-label="Delete clipboard entry" title="Delete entry">
                                        <span className="material-symbols-outlined text-[17px]" aria-hidden="true">{deletingId === item.id ? "progress_activity" : "delete"}</span>
                                        <span className="hidden sm:inline">{deletingId === item.id ? "Deleting…" : "Delete"}</span>
                                    </button>
                                </div>
                            </div>
                            {editingItemId === item.id && renderComposer(true)}
                            {editingItemId !== item.id && textContent && <pre className="clipboard-entry-content whitespace-pre-wrap break-words px-4 py-4 text-sm leading-6">{textContent}</pre>}
                            {editingItemId !== item.id && attachments.length > 0 && <div className="space-y-2 px-4 py-3">
                                {attachments.map((attachment) => {
                                    const mimeType = getClipboardItemMimeType(attachment);
                                    const image = isClipboardImage(attachment);
                                    const previewable = isClipboardPreviewable(attachment);
                                    const dataUrl = getClipboardItemData(attachment);
                                    const imageCanCopy = image && CLIPBOARD_IMAGE_TYPES.has(mimeType);
                                    return <div key={attachment.id} className="clipboard-image-preview flex flex-wrap items-center gap-3 rounded-lg border p-3">
                                        {image && dataUrl ? (
                                            <button type="button" onClick={() => setPreviewItem(attachment)}
                                                    className="inline-block cursor-zoom-in rounded-lg text-left outline-none focus-visible:ring-2 focus-visible:ring-[#3ecf8e] focus-visible:ring-offset-2"
                                                    aria-haspopup="dialog" aria-label={"Open image preview: " + (attachment.name || "Saved image")}>
                                                <img src={dataUrl} alt={attachment.name || "Saved clipboard image"} loading="lazy"
                                                     className="clipboard-image-draft-preview"/>
                                            </button>
                                        ) : (
                                            <span className="clipboard-empty-icon flex h-12 w-12 shrink-0 items-center justify-center rounded-lg">
                                                <span className="material-symbols-outlined text-[24px]" aria-hidden="true">
                                                    {mimeType === "application/pdf" ? "picture_as_pdf" : mimeType.startsWith("audio/") ? "audio_file" : "attach_file"}
                                                </span>
                                            </span>
                                        )}
                                        <div className="min-w-0 flex-1">
                                            <p className="truncate text-xs font-medium">{attachment.name || "Clipboard file"}</p>
                                            <p className="clipboard-muted mt-1 text-[10px]">{((attachment.size || 0) / 1024).toFixed(0)} KB · {mimeType || "Unknown file type"}</p>
                                        </div>
                                        <div className="flex items-center gap-2">
                                            {previewable && <button type="button" onClick={() => setPreviewItem(attachment)}
                                                    className="clipboard-entry-copy" aria-label={"Preview " + (attachment.name || "clipboard item")}>
                                                <span className="material-symbols-outlined text-[16px]" aria-hidden="true">visibility</span>
                                                <span>Preview</span>
                                            </button>}
                                            <button type="button" onClick={() => downloadClip(attachment)}
                                                    className="clipboard-entry-copy" aria-label={"Download " + (attachment.name || "clipboard file")}>
                                                <span className="material-symbols-outlined text-[16px]" aria-hidden="true">download</span>
                                                <span>Download</span>
                                            </button>
                                            {imageCanCopy && <button type="button" onClick={() => void copyClip(attachment)}
                                                    className="clipboard-entry-copy" aria-label="Copy image to device clipboard">
                                                <span className="material-symbols-outlined text-[16px]" aria-hidden="true">{copiedId === attachment.id ? "check" : "content_copy"}</span>
                                                <span>{copiedId === attachment.id ? "Copied" : "Copy image"}</span>
                                            </button>}
                                        </div>
                                    </div>;
                                })}
                            </div>}
                        </article>;
                    })}
                </div>
            )}
        </main>

        {previewItem && previewUrl && (
            <div className="fixed inset-0 z-[100] flex items-center justify-center p-3 sm:p-6">
                <button
                    type="button"
                    onClick={() => setPreviewItem(null)}
                    className="absolute inset-0 cursor-zoom-out bg-black/85 backdrop-blur-sm"
                    aria-label="Close clipboard preview"
                />
                <section
                    role="dialog"
                    aria-modal="true"
                    aria-label={previewItem.name || "Clipboard preview"}
                    className="relative z-10 flex h-[min(88vh,900px)] w-[min(96vw,1100px)] max-w-full flex-col overflow-hidden rounded-xl border border-white/15 bg-[#111713] shadow-2xl"
                >
                    <header className="flex shrink-0 items-center justify-between gap-3 border-b border-white/10 px-4 py-3">
                        <div className="min-w-0">
                            <p className="truncate text-sm font-semibold text-white">{previewItem.name || "Clipboard preview"}</p>
                            <p className="mt-0.5 truncate text-[10px] text-white/50">{getClipboardItemMimeType(previewItem)}</p>
                        </div>
                        <button
                            type="button"
                            onClick={() => setPreviewItem(null)}
                            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-full border border-white/20 bg-white/10 text-white transition hover:bg-white/20"
                            aria-label="Close preview"
                            title="Close preview"
                        >
                            <span className="material-symbols-outlined" aria-hidden="true">close</span>
                        </button>
                    </header>
                    <div className="min-h-0 flex-1 overflow-hidden bg-[#090d0b]">
                        {isClipboardImage(previewItem) ? (
                            <div className="flex h-full items-center justify-center overflow-auto p-3">
                                <img src={previewUrl} alt={previewItem.name || "Clipboard image"}
                                     className="block max-h-full max-w-full object-contain"/>
                            </div>
                        ) : getClipboardItemMimeType(previewItem) === "application/pdf" ? (
                            <PDFDocumentViewer streamUrl={previewUrl} fileName={previewItem.name}/>
                        ) : getClipboardItemMimeType(previewItem).startsWith("audio/") ? (
                            <div className="flex h-full flex-col items-center justify-center gap-6 p-6">
                                <span className="material-symbols-outlined text-7xl text-[#3ecf8e]" aria-hidden="true">audio_file</span>
                                <p className="max-w-full truncate text-sm font-medium text-white">{previewItem.name}</p>
                                <audio controls preload="metadata" src={previewUrl} className="w-full max-w-2xl"/>
                            </div>
                        ) : <div className="flex h-full items-center justify-center p-6 text-sm text-white/60">Preview is not supported for this file type.</div>}
                    </div>
                </section>
            </div>
        )}
    </div>;
}
