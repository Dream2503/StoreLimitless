const SHAKA_VERSION = "5.3.6";
const SHAKA_URL = "https://cdn.jsdelivr.net/npm/shaka-player@" + SHAKA_VERSION + "/dist/shaka-player.experimental.js";
const MATROSKA_VIDEO_MIME_TYPE = "video/x-matroska";

let shakaLoadPromise = null;

export function isMatroskaVideo(name) {
    return /\.(mkv|mk3d)$/i.test(String(name || ""));
}

async function loadShaka() {
    if (window.shaka?.Player) return window.shaka;
    if (shakaLoadPromise) return shakaLoadPromise;

    shakaLoadPromise = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = SHAKA_URL;
        script.async = true;
        script.crossOrigin = "anonymous";
        script.onload = () => {
            if (window.shaka?.Player) resolve(window.shaka);
            else reject(new Error("Shaka loaded, but its Player API was unavailable."));
        };
        script.onerror = () => reject(new Error("The browser could not load the MKV playback engine."));
        document.head.appendChild(script);
    }).catch((error) => {
        shakaLoadPromise = null;
        throw error;
    });

    return shakaLoadPromise;
}

function readEbmlVint(bytes, offset, keepMarker) {
    if (offset >= bytes.length) return null;
    const first = bytes[offset];
    let mask = 0x80;
    let length = 1;
    while (length <= 8 && !(first & mask)) { mask >>= 1; length += 1; }
    if (length > 8 || offset + length > bytes.length) return null;
    let value = BigInt(keepMarker ? first : first & (mask - 1));
    for (let index = 1; index < length; index += 1) value = (value << 8n) | BigInt(bytes[offset + index]);
    const unknownSize = !keepMarker && value === ((1n << BigInt(7 * length)) - 1n);
    if (!unknownSize && value > BigInt(Number.MAX_SAFE_INTEGER)) return null;
    return {value: unknownSize ? 0 : Number(value), length, unknownSize};
}

function readEbmlElement(bytes, offset) {
    const id = readEbmlVint(bytes, offset, true);
    if (!id) return null;
    const size = readEbmlVint(bytes, offset + id.length, false);
    if (!size) return null;
    const dataStart = offset + id.length + size.length;
    if (dataStart > bytes.length) return null;
    return {id: id.value, dataStart, end: size.unknownSize ? Infinity : dataStart + size.value};
}

function readEbmlUint(bytes, start, end) {
    if (end <= start || end - start > 8) return null;
    let value = 0n;
    for (let index = start; index < end; index += 1) value = (value << 8n) | BigInt(bytes[index]);
    return Number(value);
}

function readEbmlString(bytes, start, end) {
    return new TextDecoder("utf-8").decode(bytes.subarray(start, end)).replace(/\0+$/g, "");
}

function readEbmlFloat(bytes, start, end) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    if (end - start === 4) return view.getFloat32(start, false);
    if (end - start === 8) return view.getFloat64(start, false);
    return null;
}

function parseMatroskaAacCodec(codecPrivate) {
    if (!codecPrivate?.length) return "";
    let audioObjectType = (codecPrivate[0] >> 3) & 0x1f;
    if (audioObjectType === 31 && codecPrivate.length > 1) {
        audioObjectType = 32 + ((codecPrivate[0] & 0x07) << 3) + (codecPrivate[1] >> 5);
    }
    if (!audioObjectType) return "";
    return audioObjectType === 5 || audioObjectType === 29 ? "mp4a.40.5" : "mp4a.40." + audioObjectType;
}

function parseMatroskaAudioTrackEntry(bytes, entry) {
    const track = {
        number: null, type: null, codecId: "", name: "", language: "und",
        enabled: true, isDefault: true, channels: null, sampleRate: null, codecPrivate: null,
    };
    let bcp47Language = "";
    let position = entry.dataStart;
    while (position < entry.end) {
        const field = readEbmlElement(bytes, position);
        if (!field || field.end > entry.end || field.end > bytes.length) return null;
        const readUint = () => readEbmlUint(bytes, field.dataStart, field.end);
        switch (field.id) {
            case 0xD7: track.number = readUint(); break;
            case 0x83: track.type = readUint(); break;
            case 0xB9: track.enabled = readUint() !== 0; break;
            case 0x88: track.isDefault = readUint() !== 0; break;
            case 0x86: track.codecId = readEbmlString(bytes, field.dataStart, field.end); break;
            case 0x536E: track.name = readEbmlString(bytes, field.dataStart, field.end); break;
            case 0x22B59C: track.language = readEbmlString(bytes, field.dataStart, field.end); break;
            case 0x22B59D: bcp47Language = readEbmlString(bytes, field.dataStart, field.end); break;
            case 0x63A2: track.codecPrivate = bytes.slice(field.dataStart, field.end); break;
            case 0xE1: {
                let audioPosition = field.dataStart;
                while (audioPosition < field.end) {
                    const audioField = readEbmlElement(bytes, audioPosition);
                    if (!audioField || audioField.end > field.end || audioField.end > bytes.length) return null;
                    if (audioField.id === 0x9F) track.channels = readEbmlUint(bytes, audioField.dataStart, audioField.end);
                    else if (audioField.id === 0xB5) track.sampleRate = readEbmlFloat(bytes, audioField.dataStart, audioField.end);
                    audioPosition = audioField.end;
                }
                break;
            }
        }
        position = field.end;
    }
    if (bcp47Language) track.language = bcp47Language;
    if (track.type !== 2) return {notAudio: true};
    switch (track.codecId) {
        case "A_EAC3": track.codecString = "ec-3"; break;
        case "A_AC3": track.codecString = "ac-3"; break;
        case "A_AAC": track.codecString = parseMatroskaAacCodec(track.codecPrivate); break;
        case "A_OPUS": track.codecString = "opus"; break;
        case "A_MPEG/L3": track.codecString = "mp3"; break;
        case "A_FLAC": track.codecString = "flac"; break;
        case "A_VORBIS": track.codecString = "vorbis"; break;
        default: track.codecString = ""; break;
    }
    const usesWebm = ["A_OPUS", "A_VORBIS"].includes(track.codecId);
    track.mimeType = track.codecString
        ? (track.codecId === "A_MPEG/L3" ? "audio/mpeg" : "audio/" + (usesWebm ? "webm" : "mp4") + '; codecs="' + track.codecString + '"')
        : "";
    return track;
}

function parseMatroskaAudioTrackHeader(bytes) {
    const ebml = readEbmlElement(bytes, 0);
    if (!ebml || ebml.id !== 0x1A45DFA3 || ebml.end > bytes.length) return {complete: false, tracks: []};
    const segment = readEbmlElement(bytes, ebml.end);
    if (!segment || segment.id !== 0x18538067) return {complete: false, tracks: []};
    const segmentEnd = Math.min(segment.end, bytes.length);
    let position = segment.dataStart;
    while (position < segmentEnd) {
        const element = readEbmlElement(bytes, position);
        if (!element || element.end > segmentEnd) return {complete: false, tracks: []};
        if (element.id === 0x1F43B675) return {complete: true, tracks: []};
        if (element.id === 0x1654AE6B) {
            const tracks = [];
            let trackPosition = element.dataStart;
            while (trackPosition < element.end) {
                const entry = readEbmlElement(bytes, trackPosition);
                if (!entry || entry.end > element.end || entry.end > bytes.length) return {complete: false, tracks: []};
                if (entry.id === 0xAE) {
                    const track = parseMatroskaAudioTrackEntry(bytes, entry);
                    if (!track) return {complete: false, tracks: []};
                    if (!track.notAudio) {
                        track.audioIndex = tracks.length;
                        tracks.push(track);
                    }
                }
                trackPosition = entry.end;
            }
            return {complete: true, tracks};
        }
        position = element.end;
    }
    return {complete: false, tracks: []};
}

async function inspectMatroskaSourceTracks(streamUrl) {
    const mediaSource = window.ManagedMediaSource || window.MediaSource;
    const maxHeaderBytes = 4 * 1024 * 1024;

    for (let requestedBytes = 65536; requestedBytes <= maxHeaderBytes; requestedBytes *= 2) {
        try {
            const requestController = new AbortController();
            const requestTimeout = window.setTimeout(() => requestController.abort(), 20000);
            let bytes;
            try {
                const response = await fetch(streamUrl, {
                    method: "GET",
                    headers: {Range: "bytes=0-" + (requestedBytes - 1)},
                    cache: "no-store",
                    credentials: "omit",
                    signal: requestController.signal,
                });
                if (response.status !== 206) {
                    await response.body?.cancel().catch(() => {});
                    throw new Error("MKV track inventory expected HTTP 206 but received HTTP " + response.status + ".");
                }
                bytes = new Uint8Array(await response.arrayBuffer());
            } finally {
                window.clearTimeout(requestTimeout);
            }
            const parsed = parseMatroskaAudioTrackHeader(bytes);
            if (!parsed.complete) {
                if (bytes.byteLength < requestedBytes) break;
                continue;
            }

            const audioTracks = parsed.tracks.map((track, index) => {
                let mseSupported = false;
                if (track.codecString && track.mimeType) {
                    try {
                        mseSupported = Boolean(mediaSource?.isTypeSupported?.(track.mimeType));
                    } catch {
                        mseSupported = false;
                    }
                }
                return {
                    id: "source-audio-" + String(track.number ?? index + 1) + "-" + index,
                    kind: "audio",
                    number: track.number ?? index + 1,
                    name: String(track.name || "").trim(),
                    language: track.language || "und",
                    codecId: track.codecId || "",
                    codecs: track.codecString || "",
                    mimeType: track.mimeType || "",
                    mseSupported,
                    enabled: Boolean(track.enabled),
                    isDefault: Boolean(track.isDefault),
                    channels: Number(track.channels) || 0,
                    width: 0,
                    height: 0,
                    unsupportedEncoding: false,
                };
            });

            return audioTracks;
        } catch (error) {
            console.warn("StoreLimitless could not inspect MKV source tracks:", error);
            return [];
        }
    }
    console.warn("StoreLimitless could not find a complete Matroska Tracks element within the 4 MiB scan limit.");
    return [];
}
export function defaultAudioChannelCount(sourceTracks) {
    const tracks = Array.isArray(sourceTracks) ? sourceTracks : [];
    const selected = tracks.find((track) => track.enabled && track.isDefault)
        || tracks.find((track) => track.isDefault)
        || tracks.find((track) => track.enabled)
        || tracks[0];
    return Math.max(0, Number(selected?.channels) || 0);
}

export function readNativeAudioChannelCount(video) {
    if (!video) return 0;
    const tracks = Array.from(video.audioTracks || []);
    const selected = tracks.find((track) => track.enabled) || tracks[0];
    return Math.max(0, Number(selected?.channels || selected?.channelCount) || 0);
}

export async function attachBrowserMatroskaPlayer(video, streamUrl, onAudioChannelsChanged, onPlaybackError) {
    if (!video) throw new Error("The video element is not ready.");

    const shaka = await loadShaka();
    shaka.polyfill?.installAll?.();

    const player = new shaka.Player();
    await player.attach(video);

    let sourceTracks = [];
    let streamingRecoveryAttempts = 0;
    let destroyed = false;
    const retryParameters = {
        timeout: 45000,
        stallTimeout: 12000,
        connectionTimeout: 15000,
        maxAttempts: 4,
        baseDelay: 1000,
        backoffFactor: 2,
        fuzzFactor: 0.5,
    };

    const publishAudioChannels = () => {
        const playerTracks = player.getAudioTracks?.() || [];
        const activeTrack = playerTracks.find((track) => track.active) || playerTracks[0];
        const channels = Math.max(0, Number(activeTrack?.channelsCount) || defaultAudioChannelCount(sourceTracks));
        onAudioChannelsChanged?.(channels);
        return channels;
    };

    const handleStreamingFailure = (error) => {
        if (destroyed) return;

        if (streamingRecoveryAttempts < 2) {
            streamingRecoveryAttempts += 1;
            const retryDelay = Math.min(4, streamingRecoveryAttempts * 1.5);
            const resumed = player.retryStreaming?.(retryDelay);
            if (resumed) {
                console.warn("StoreLimitless is retrying a stalled MKV stream.", {
                    attempt: streamingRecoveryAttempts,
                    retryDelay,
                    severity: error?.severity,
                    errorCode: error?.code,
                });
                return;
            }
        }

        console.error("StoreLimitless could not automatically recover the MKV stream:", error);
        onPlaybackError?.(error);
    };

    const handleTracksChanged = () => publishAudioChannels();
    const handleVideoPlaying = () => { streamingRecoveryAttempts = 0; };
    const loadWithTimeout = async (startTime) => {
        let timeoutId = null;
        // Private stream URLs contain an opaque token rather than an .mkv
        // filename. Supply the known Matroska MIME type explicitly so Shaka
        // selects its Matroska parser without issuing a HEAD request to guess
        // the type. Some Colab/Quick Tunnel backends still answer HEAD with 405.
        const loadPromise = player.load(streamUrl, startTime, MATROSKA_VIDEO_MIME_TYPE);
        const timeoutPromise = new Promise((_, reject) => {
            timeoutId = window.setTimeout(() => {
                reject(new Error("The MKV player did not finish loading within 90 seconds."));
            }, 90000);
        });
        try {
            await Promise.race([loadPromise, timeoutPromise]);
        } finally {
            if (timeoutId !== null) window.clearTimeout(timeoutId);
        }
    };
    player.addEventListener("trackschanged", handleTracksChanged);
    player.addEventListener("variantchanged", handleTracksChanged);
    player.addEventListener("adaptation", handleTracksChanged);
    video.addEventListener("playing", handleVideoPlaying);

    try {
        player.configure({
            manifest: {retryParameters},
            streaming: {
                retryParameters,
                bufferingGoal: 20,
                rebufferingGoal: 4,
                bufferBehind: 30,
                stallEnabled: true,
                stallThreshold: 3,
                stallSkip: 0,
                failureCallback: handleStreamingFailure,
            },
        });

        try {
            await loadWithTimeout(undefined);
        } catch (error) {
            if (Number(error?.code) !== 4032) throw error;

            // 4032 is CONTENT_UNSUPPORTED_BY_BROWSER. Collect a best-effort
            // codec inventory for the fallback error message, but do not delay
            // native <video> fallback while the extra range request is running.
            const diagnosticError = new Error("The browser does not support the codecs in this Matroska file.");
            diagnosticError.code = error.code;
            diagnosticError.severity = error.severity;
            diagnosticError.data = error.data;
            diagnosticError.trackDiagnosticsPromise = inspectMatroskaSourceTracks(streamUrl);
            throw diagnosticError;
        }
        publishAudioChannels();

        let inventoryGeneration = 0;
        const refreshSourceInventory = async () => {
            const generation = ++inventoryGeneration;
            const discoveredTracks = await inspectMatroskaSourceTracks(shaka, streamUrl);
            if (destroyed || generation !== inventoryGeneration) return;
            sourceTracks = discoveredTracks;
            publishAudioChannels();
        };
        // Track inventory is optional metadata work. Do not hold player attachment
        // open while a large range request is being inspected.
        void refreshSourceInventory();

        const reload = async (startTime = 0) => {
            const safeStartTime = Number.isFinite(Number(startTime))
                ? Math.max(0, Number(startTime))
                : 0;
            streamingRecoveryAttempts = 0;
            await loadWithTimeout(safeStartTime);
            publishAudioChannels();
            void refreshSourceInventory();
        };

        const destroy = () => {
            destroyed = true;
            inventoryGeneration += 1;
            player.removeEventListener("trackschanged", handleTracksChanged);
            player.removeEventListener("variantchanged", handleTracksChanged);
            player.removeEventListener("adaptation", handleTracksChanged);
            video.removeEventListener("playing", handleVideoPlaying);
            return player.destroy();
        };

        return {player, refreshAudioChannels: publishAudioChannels, reload, destroy};
    } catch (error) {
        destroyed = true;
        player.removeEventListener("trackschanged", handleTracksChanged);
        player.removeEventListener("variantchanged", handleTracksChanged);
        player.removeEventListener("adaptation", handleTracksChanged);
        video.removeEventListener("playing", handleVideoPlaying);
        await player.destroy().catch(() => {});
        throw error;
    }
}
