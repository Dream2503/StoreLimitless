import {useEffect, useState} from "react";
import {NAV_ITEMS} from "../constants.js";
import {canClearLocalTransferCache, formatFileSize} from "../utils.js";

export default function Sidebar({activeTab, onTabSelect, onLogout, onClearCache, onUploadClick, onCreateFolderClick, onStorageClick, onLibraryClick, onSessionsClick, storageUsed}) {
    const [cloudMode, setCloudMode] = useState(() => Boolean(window.AndroidTransfers?.isHostedBackend?.()));
    const [switchingBackend, setSwitchingBackend] = useState(false);
    const [backendNotice, setBackendNotice] = useState("");

    useEffect(() => {
        const handleSwitchResult = event => {
            const detail = event.detail || {};
            setSwitchingBackend(false);
            if (detail.status !== "switched") window.__storeLimitlessBackendSwitching = false;
            if (detail.status === "switched") {
                setCloudMode(detail.mode === "cloud");
                setBackendNotice("");
            } else if (detail.status === "offline") {
                setBackendNotice("Cloud mode is unavailable because the hosted backend or its tunnel is offline. Your local server is still running. Start the cloud backend and tunnel, then retry.");
            } else if (detail.status === "busy") {
                setBackendNotice("Another backend switch is already in progress.");
            } else if (detail.status === "error") {
                setBackendNotice(detail.message || "The backend could not be switched.");
            }
        };
        window.addEventListener("storelimitless:backend-switch-result", handleSwitchResult);
        return () => window.removeEventListener("storelimitless:backend-switch-result", handleSwitchResult);
    }, []);

    const isAndroidApp = typeof window !== "undefined" && typeof window.AndroidTransfers?.requestBackendSwitch === "function";
    const switchBackend = async () => {
        const target = cloudMode ? "local" : "cloud";
        if (!isAndroidApp || switchingBackend) return;
        setBackendNotice("Cancelling active transfers before switching…");
        setSwitchingBackend(true);
        try {
            const cancelTransfers = window.__storeLimitlessCancelActiveTransfersForBackendSwitch;
            if (typeof cancelTransfers !== "function") {
                throw new Error("Transfer controls are still initializing. Try switching again in a moment.");
            }
            const result = await cancelTransfers();
            setBackendNotice(result?.cancelled
                ? `Cancelled ${result.cancelled} active transfer${result.cancelled === 1 ? "" : "s"}. Switching backend…`
                : "Switching backend…");
            window.AndroidTransfers.requestBackendSwitch(target, window.location.pathname + window.location.search);
        } catch (error) {
            window.__storeLimitlessBackendSwitching = false;
            setSwitchingBackend(false);
            setBackendNotice(error?.message || "Could not cancel active transfers or request a backend switch.");
        }
    };

    return (<nav className="flex h-[100dvh] max-h-[100dvh] w-60 min-h-0 flex-col border-r border-[#2e2e2e] bg-[#171717]">
        {/* Brand */}
        <div className="flex h-14 items-center gap-2.5 border-b border-[#2e2e2e] px-4">
            <div className="flex h-7 w-7 items-center justify-center rounded-md bg-[#3ecf8e]">
                    <span
                        className="material-symbols-outlined text-[18px] text-[#0f0f0f]"
                        style={{fontVariationSettings: "'FILL' 1"}}
                        aria-hidden="true"
                    >
                        cloud
                    </span>
            </div>
            <div className="leading-tight">
                <h1 className="text-sm font-medium tracking-tight text-[#fafafa]">StoreLimitless</h1>
                <p className="text-[11px] text-[#707070]">File Management</p>
            </div>
        </div>

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-3">
            <div className="flex flex-col gap-2">
                <button
                    type="button"
                    onClick={onUploadClick}
                    className="flex h-10 w-full min-w-0 items-center justify-start gap-2.5 rounded-lg border border-[#2e8058]/70 bg-[#17643d] px-3 text-xs font-medium text-white shadow-sm shadow-black/10 transition-colors hover:border-[#3ecf8e] hover:bg-[#1d794a] focus:outline-none focus:ring-2 focus:ring-[#3ecf8e]/35"
                >
                    <span className="material-symbols-outlined text-[17px]" aria-hidden="true">cloud_upload</span>
                    <span>Upload files</span>
                </button>
                <button
                    type="button"
                    onClick={onCreateFolderClick}
                    className="flex h-10 w-full min-w-0 items-center justify-start gap-2.5 rounded-lg border border-[#363636] bg-white/[0.026] px-3 text-xs font-medium text-[#b4b4b4] transition-colors hover:border-[#4d4d4d] hover:bg-[#232323] hover:text-[#fafafa] focus:outline-none focus:ring-2 focus:ring-[#3ecf8e]/25"
                >
                    <span className="material-symbols-outlined text-[17px]" aria-hidden="true">create_new_folder</span>
                    <span>Create folder</span>
                </button>
            </div>
            <div className="flex min-h-0 flex-1 flex-col gap-0.5">
                {NAV_ITEMS.map(({id, icon, label, enabled}) => {
                    const isActive = activeTab === id;
                    return (<button
                        key={id}
                        type="button"
                        disabled={!enabled}
                        onClick={enabled ? () => onTabSelect(id) : undefined}
                        title={enabled ? undefined : "Coming soon"}
                        className={`flex h-8 items-center gap-2.5 rounded-md px-2.5 text-left text-sm transition-colors ${isActive ? "bg-[#2a2a2a] text-[#fafafa]" : enabled ? "text-[#898989] hover:bg-[#232323] hover:text-[#fafafa]" : "cursor-not-allowed text-[#4d4d4d]"}`}
                    >
                                <span className="material-symbols-outlined text-[18px]" aria-hidden="true">
                                    {icon}
                                </span>
                        {label}
                    </button>);
                })}
                <button type="button" onClick={onLibraryClick} className="flex h-8 items-center gap-2.5 rounded-md px-2.5 text-left text-sm text-[#898989] transition-colors hover:bg-[#232323] hover:text-[#fafafa]">
                    <span className="material-symbols-outlined text-[18px]" aria-hidden="true">collections_bookmark</span>
                    Library
                </button>
            </div>

            <button type="button" onClick={onStorageClick}
                    aria-label="Open storage analysis"
                    className="group w-full rounded-lg border border-[#343434] bg-[#1d1d1d] px-3 py-3 text-left transition-colors hover:border-[#3ecf8e]/50 hover:bg-[#202820] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#3ecf8e]">
                <span className="flex items-center gap-2 text-[#a0a0a0] group-hover:text-[#c6d2ca]">
                    <span className="material-symbols-outlined text-[17px] text-[#3ecf8e]" aria-hidden="true">
                        database
                    </span>
                    <span className="text-xs">Storage used</span>
                </span>
                <span className="mt-2 block text-lg font-medium tracking-tight text-[#fafafa]">
                    {storageUsed === null ? "Calculating…" : formatFileSize(storageUsed)}
                </span>
                <span className="mt-0.5 block text-[10px] text-[#707070]">Across your files and trash · Click to analyze</span>
            </button>

            <div className="flex flex-col gap-0.5 border-t border-[#2e2e2e] pt-3">
                {isAndroidApp && <>
                    <button type="button" onClick={switchBackend} disabled={switchingBackend}
                        className="flex h-9 items-center gap-2.5 rounded-md border border-[#315440] bg-[#1c2c22] px-2.5 text-left text-xs font-medium text-[#bcebd0] transition-colors hover:border-[#3ecf8e]/70 hover:bg-[#243a2c] disabled:cursor-wait disabled:opacity-60">
                        <span className="material-symbols-outlined text-[18px] text-[#3ecf8e]" aria-hidden="true">{switchingBackend ? "progress_activity" : "swap_horiz"}</span>
                        {switchingBackend ? "Switching backend…" : cloudMode ? "Switch to local mode" : "Switch to cloud mode"}
                    </button>
                    {backendNotice && <div role="alert" className="rounded-lg border border-[#765d32] bg-[#292317] px-3 py-2 text-[11px] leading-5 text-[#f2d79d]">
                        <div className="flex items-start gap-2">
                            <span className="material-symbols-outlined mt-0.5 text-[16px]" aria-hidden="true">info</span>
                            <span className="min-w-0 flex-1">{backendNotice}</span>
                            <button type="button" onClick={() => setBackendNotice("")} aria-label="Dismiss backend notice" className="text-[#d9bd80] hover:text-white">
                                <span className="material-symbols-outlined text-[15px]" aria-hidden="true">close</span>
                            </button>
                        </div>
                    </div>}
                </>}
                <button type="button" onClick={onSessionsClick} className="flex h-8 items-center gap-2.5 rounded-md px-2.5 text-sm text-[#898989] hover:bg-white/5 hover:text-[#fafafa]"><span className="material-symbols-outlined text-[18px]" aria-hidden="true">devices</span>Signed-in devices</button>
                {canClearLocalTransferCache() && <button
                    type="button"
                    onClick={onClearCache}
                    className="flex h-8 items-center gap-2.5 rounded-md px-2.5 text-sm text-[#898989] transition-colors hover:bg-white/5 hover:text-[#fafafa]"
                    title="Clear reusable downloaded chunks; keep active transfers"
                >
                    <span className="material-symbols-outlined text-[18px]" aria-hidden="true">delete_sweep</span>
                    Clear cache
                </button>}
                <button
                    type="button"
                    onClick={onLogout}
                    className="flex h-8 items-center gap-2.5 rounded-md px-2.5 text-sm text-[#898989] transition-colors hover:bg-[#e5484d]/10 hover:text-[#ff6369]"
                >
                        <span className="material-symbols-outlined text-[18px]" aria-hidden="true">
                            logout
                        </span>
                    Sign Out
                </button>
            </div>
        </div>
    </nav>);
}