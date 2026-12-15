"""Shared libtorrent download tuning and low-overhead throughput diagnostics.

The C++ engine still verifies every piece and owns the existing staging files.
These settings do not replace the storage backend, bypass trackers' rules, or
change Discord upload concurrency.
"""
from __future__ import annotations

import math
import os
from time import monotonic


MIB = 1024 * 1024
DISK_QUEUE_LIMIT = 8 * MIB
DIAGNOSTIC_INTERVAL = 15.0


def torrent_performance_settings(*, metadata_only=False, profile=None):
    """Return settings supported by libtorrent 1.2 and 2.x.

    Metadata-only sessions use a bounded peer discovery profile independent
    of the payload and disk-queue settings.
    """
    settings = {
        "listen_interfaces": "0.0.0.0:0",
        "enable_dht": True,
        "enable_lsd": True,
        "enable_upnp": True,
        "enable_natpmp": True,
        "download_rate_limit": 0,
    }
    profile = (profile or os.environ.get("STORELIMITLESS_TORRENT_PROFILE", "fast")).strip().lower()
    if metadata_only:
        settings.update({
            "connections_limit": 160,
            "connection_speed": 50,
            "torrent_connect_boost": 60,
            "announce_to_all_trackers": True,
            "announce_to_all_tiers": True,
        })
    elif profile == "fast":
        settings.update({
            "connections_limit": 320,
            "connection_speed": 50,
            "torrent_connect_boost": 60,
            "request_queue_time": 5,
            "max_out_request_queue": 1024,
            "file_pool_size": 80,
        })
    elif profile in {"parallel_file", "single_file"}:
        # A selected torrent child runs alone in its own native session. Bound
        # peer requests, disk cache and open-file state for low-memory VMs.
        # Libtorrent still chooses pieces peer-aware across the entire selected
        # file; this is a memory bound, not sequential piece selection.
        settings.update({
            "connections_limit": 24,
            "connection_speed": 12,
            "torrent_connect_boost": 12,
            "request_queue_time": 2,
            "max_out_request_queue": 96,
            "file_pool_size": 16,
            "cache_size": 256,
        })
    return settings


def create_torrent_session(engine, *, metadata_only=False, profile=None):
    settings = torrent_performance_settings(metadata_only=metadata_only, profile=profile)
    session = engine.session(settings)
    if "max_out_request_queue" not in settings:
        return session
    # Bound libtorrent's queued disk I/O on memory-constrained VMs. This
    # controls pending native disk work, not the application's staging capacity.
    try:
        current = session.get_settings()
        changes = {}
        if "max_queued_disk_bytes" in current:
            current_limit = int(current["max_queued_disk_bytes"])
            if current_limit <= 0 or current_limit > DISK_QUEUE_LIMIT:
                changes["max_queued_disk_bytes"] = DISK_QUEUE_LIMIT
        # Retain the default alert categories and opt into performance warnings.
        category = getattr(getattr(getattr(engine, "alert", None), "category_t", None), "performance_warning", None)
        if category is not None and "alert_mask" in current:
            changes["alert_mask"] = int(current["alert_mask"]) | int(category)
        if changes:
            session.apply_settings(changes)
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
        # Optional diagnostics and version-dependent disk tuning must not stop
        # a download on a binding that does not expose these APIs.
        pass
    return session


def _nonnegative(value):
    try:
        number = float(value or 0)
        return max(0.0, number) if math.isfinite(number) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


class TorrentPerformanceMonitor:
    """Log actual engine payload rate separately from selected-file and CDN rates."""

    def __init__(self, clock=monotonic):
        self.clock = clock
        self.last = clock()
        self.warnings = set()

    def sample(self, session, status, selected_rate, cdn_rate):
        now = self.clock()
        if now - self.last < DIAGNOSTIC_INTERVAL:
            return None
        self.last = now
        # Drain native alerts periodically; report only known performance codes
        # and do not log tracker URLs, magnet tokens or peer addresses.
        try:
            for alert in session.pop_alerts():
                if type(alert).__name__ == "performance_alert":
                    code = getattr(alert, "warning_code", None)
                    code = code() if callable(code) else code
                    try:
                        code = int(code)
                    except (TypeError, ValueError):
                        continue
                    if code == 0:
                        self.warnings.add("disk_queue")
                    elif code == 1:
                        self.warnings.add("peer_request_queue")
        except (AttributeError, RuntimeError, TypeError):
            pass
        raw = getattr(status, "download_payload_rate", None)
        native = "n/a" if raw is None else f"{_nonnegative(raw) / MIB:.2f} MiB/s"
        result = (
            f"Torrent throughput: native={native}; "
            f"selected={_nonnegative(selected_rate) / MIB:.2f} MiB/s; "
            f"Discord={_nonnegative(cdn_rate) / MIB:.2f} MiB/s; "
            f"peer_upload={_nonnegative(getattr(status, 'upload_payload_rate', 0)) / MIB:.2f} MiB/s; "
            f"peers={int(getattr(status, 'num_peers', 0) or 0)}; "
            f"seeds={int(getattr(status, 'num_seeds', 0) or 0)}; "
            f"warnings={','.join(sorted(self.warnings)) or 'none'}"
        )
        self.warnings.clear()
        return result
