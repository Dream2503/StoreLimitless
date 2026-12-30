import {useEffect, useRef, useState} from "react";
import {useModalBack} from "../../../useModalBack.js";
import {API_URL} from "../../../api.js";
import {getToken} from "../utils.js";

const bytes = value => {
    const amount = Number(value);
    if (!Number.isFinite(amount)) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let size = Math.max(0, amount), index = 0;
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
    return (index ? size.toFixed(1) : Math.round(size)) + " " + units[index];
};
const duration = value => {
    if (!Number.isFinite(Number(value))) return "—";
    let seconds = Math.max(0, Math.floor(Number(value)));
    const days = Math.floor(seconds / 86400); seconds %= 86400;
    const hours = Math.floor(seconds / 3600); seconds %= 3600;
    const minutes = Math.floor(seconds / 60);
    return [days ? days + "d" : "", hours ? hours + "h" : "", minutes + "m"].filter(Boolean).join(" ") || "<1m";
};
const speed = value => {
    if (!Number.isFinite(Number(value))) return "Sampling…";
    const amount = Number(value);
    if (amount >= 1024 * 1024) return (amount / 1024 / 1024).toFixed(2) + " MiB/s";
    if (amount >= 1024) return (amount / 1024).toFixed(1) + " KiB/s";
    return Math.round(amount) + " B/s";
};

function Meter({label, value, detail}) {
    const percent = Math.max(0, Math.min(100, Number(value) || 0));
    return <div className="grid grid-cols-[76px_minmax(0,1fr)_48px] items-center gap-3">
        <span className="text-xs text-[#a6b0aa]">{label}</span>
        <div className="h-2.5 overflow-hidden rounded-full bg-[#29332e]">
            <div className="h-full rounded-full bg-[#3ecf8e] transition-[width] duration-500" style={{width: percent + "%"}}/>
        </div>
        <span className="text-right text-xs tabular-nums text-[#e7eee9]">{percent.toFixed(1)}%</span>
        {detail && <span className="col-start-2 col-span-2 -mt-2 text-[11px] text-[#7f8d84]">{detail}</span>}
    </div>;
}

function Metric({label, value}) {
    return <div className="min-w-0 rounded-lg border border-[#303a34] bg-[#101713] p-3">
        <div className="text-[11px] uppercase tracking-wide text-[#829087]">{label}</div>
        <div className="mt-1 truncate text-sm font-medium text-[#edf4ef]" title={String(value ?? "—")}>{value ?? "—"}</div>
    </div>;
}

export default function ServerStatusModal({onClose}) {
    const [status, setStatus] = useState(null);
    const [error, setError] = useState("");
    const [lastUpdated, setLastUpdated] = useState(null);
    const requestRef = useRef(null);
    useModalBack(true, onClose, 242, true);

    useEffect(() => {
        let mounted = true;
        let busy = false;
        const refresh = async () => {
            if (busy) return;
            busy = true;
            const controller = new AbortController();
            requestRef.current = controller;
            try {
                const token = getToken();
                if (!token) throw new Error("Your session has ended. Sign in again.");
                const response = await fetch(API_URL + "/auth/server-status", {
                    headers: {Authorization: "Bearer " + token, Accept: "application/json"},
                    cache: "no-store",
                    signal: controller.signal,
                });
                if (!response.ok) {
                    if (response.status === 401) throw new Error("Your session has ended. Sign in again.");
                    throw new Error("Server status unavailable (HTTP " + response.status + ").");
                }
                const result = await response.json();
                if (mounted && token === getToken()) {
                    setStatus(result);
                    setError("");
                    setLastUpdated(new Date());
                }
            } catch (err) {
                if (mounted && err.name !== "AbortError") setError(err.message || "Could not load server status.");
            } finally {
                busy = false;
                if (requestRef.current === controller) requestRef.current = null;
            }
        };
        void refresh();
        const timer = window.setInterval(refresh, 1000);
        return () => {
            mounted = false;
            window.clearInterval(timer);
            requestRef.current?.abort();
        };
    }, []);

    useEffect(() => {
        const handleKey = event => {
            if (event.key === "Escape") { event.stopPropagation(); onClose(); }
        };
        window.addEventListener("keydown", handleKey, true);
        return () => window.removeEventListener("keydown", handleKey, true);
    }, [onClose]);

    const app = status?.application || {};
    const resources = status?.resources || {};
    const memory = resources.memory || {};
    const disk = resources.disk || {};
    const network = resources.network || {};
    const host = status?.host || {};
    const health = status?.status || "loading";
    const healthStyle = health === "healthy" ? "text-[#3ecf8e] bg-[#123b2b]" : health === "warning" ? "text-[#f2bd62] bg-[#49351a]" : health === "critical" ? "text-[#ff777d] bg-[#4b2023]" : "text-[#9ca3af] bg-[#30343a]";

    return <div className="fixed inset-0 z-[245] flex items-center justify-center bg-black/75 p-3 backdrop-blur-sm" onMouseDown={event => {if (event.target === event.currentTarget) onClose();}}>
        <section role="dialog" aria-modal="true" aria-label="Server status" className="flex max-h-[92dvh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[#344239] bg-[#151d18] text-[#edf4ef] shadow-2xl">
            <header className="flex items-center justify-between border-b border-[#303a34] px-5 py-4">
                <div className="flex items-center gap-3">
                    <span className="material-symbols-outlined rounded-lg bg-[#173b2c] p-2 text-[#3ecf8e]">monitor_heart</span>
                    <div><h2 className="font-semibold">Server status</h2><p className="text-xs text-[#829087]">Live host and application metrics · refreshes every second</p></div>
                </div>
                <div className="flex items-center gap-3">
                    <span className={"rounded-full px-2.5 py-1 text-[11px] font-semibold uppercase " + healthStyle}>{health}</span>
                    <button type="button" aria-label="Close" onClick={onClose} className="rounded-lg p-2 text-[#9aa69e] hover:bg-white/10"><span className="material-symbols-outlined">close</span></button>
                </div>
            </header>
            <div className="min-h-0 flex-1 space-y-5 overflow-y-auto p-5">
                {error && <div role="alert" className="rounded-lg border border-[#733c3f] bg-[#3a2022] px-3 py-2 text-sm text-[#ff9a9f]">{error}</div>}
                {!status && !error && <div className="py-10 text-center text-sm text-[#9aa69e]">Connecting to server…</div>}
                {status && <>
                    <section>
                        <div className="mb-3 flex items-center justify-between"><h3 className="text-xs font-semibold uppercase tracking-wider text-[#9aa69e]">System resources</h3><span className="text-[11px] text-[#728078]">Live sample</span></div>
                        <div className="space-y-4">
                            <Meter label="CPU" value={resources.cpu_percent} detail={host.cpu_cores ? host.cpu_cores + " logical cores · load " + (host.load_average || []).map(v => Number(v).toFixed(2)).join(" / ") : "CPU usage"}/>
                            <Meter label="Memory" value={memory.percent} detail={bytes(memory.used_bytes) + " used of " + bytes(memory.total_bytes)}/>
                            {disk.percent == null ? <div className="grid grid-cols-[76px_minmax(0,1fr)_48px] items-center gap-3"><span className="text-xs text-[#a6b0aa]">Disk</span><div className="col-span-2 text-right text-xs text-[#829087]">Unavailable on Android</div></div> : <Meter label="Disk" value={disk.percent} detail={bytes(disk.used_bytes) + " used of " + bytes(disk.total_bytes)}/>}
                            <Meter label="Swap" value={memory.swap_percent} detail={bytes(memory.swap_used_bytes) + " used of " + bytes(memory.swap_total_bytes)}/>
                        </div>
                    </section>
                    <section>
                        <h3 className="mb-3 text-xs font-semibold uppercase tracking-wider text-[#9aa69e]">Application process</h3>
                        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                            <Metric label="Process" value={app.name || (app.state === "running" ? "StoreLimitless" : app.state || "—")}/>
                            <Metric label="PID" value={app.pid}/>
                            <Metric label="CPU" value={app.cpu_percent == null ? "Sampling…" : app.cpu_percent + "%"}/>
                            <Metric label="RAM" value={bytes(app.memory_bytes)}/>
                            <Metric label="Virtual memory" value={bytes(app.virtual_memory_bytes)}/>
                            <Metric label="Threads" value={app.threads}/>
                            <Metric label="Open FDs" value={app.open_fds}/>
                            <Metric label="Process uptime" value={duration(app.uptime_seconds)}/>
                        </div>
                    </section>
                    <section>
                        <h3 className="mb-3 text-xs font-semibold uppercase tracking-wider text-[#9aa69e]">Network I/O</h3>
                        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                            <Metric label="Interface" value={network.interface || "—"}/>
                            <Metric label="↓ Download" value={speed(network.download_bytes_per_second)}/>
                            <Metric label="↑ Upload" value={speed(network.upload_bytes_per_second)}/>
                        </div>
                    </section>
                    <section>
                        <h3 className="mb-3 text-xs font-semibold uppercase tracking-wider text-[#9aa69e]">Host</h3>
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                            <Metric label="Hostname" value={host.hostname}/>
                            <Metric label="CPU cores" value={host.cpu_cores}/>
                            <Metric label="Operating system" value={host.os}/>
                            <Metric label="Host uptime" value={duration(host.uptime_seconds)}/>
                        </div>
                    </section>
                </>}
            </div>
            <footer className="flex items-center justify-between border-t border-[#303a34] px-5 py-3 text-[11px] text-[#829087]">
                <span>Metrics are read-only and visible to signed-in users.</span>
                <span>{lastUpdated ? "Updated " + lastUpdated.toLocaleTimeString() : "Waiting for sample"}</span>
            </footer>
        </section>
    </div>;
}
