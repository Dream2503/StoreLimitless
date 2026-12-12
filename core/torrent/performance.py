"""Shared libtorrent download tuning and low-overhead throughput diagnostics.

The C++ engine still verifies every piece and owns the existing staging files.
These settings do not replace the storage backend, bypass trackers' rules, or
change Discord upload concurrency. The `parallel_file` profile is sized for
many isolated selected-file sessions sharing a modest-memory host.
"""
from __future__ import annotations

import math
import os
import unittest
from time import monotonic


MIB = 1024 * 1024
DISK_QUEUE_FLOOR = 32 * MIB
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
    elif profile == "parallel_file":
        # A session is created per selected file to preserve same-info-hash
        # isolation. Keep its native footprint deliberately small because
        # dozens of these sessions may coexist on modest-memory hosts.
        settings.update({
            "connections_limit": 12,
            "connection_speed": 4,
            "torrent_connect_boost": 4,
            "request_queue_time": 2,
            "max_out_request_queue": 32,
            "file_pool_size": 4,
            # libtorrent otherwise creates a separate disk-I/O pool per
            # isolated file session. Keep each pool minimal; hashing during
            # download uses the regular I/O workers in libtorrent 2.x.
            "aio_threads": 1,
            "hashing_threads": 1,
        })
    return settings


class TorrentPerformanceSettingsTests(unittest.TestCase):
    def test_parallel_file_profile_uses_low_native_resource_limits(self):
        settings = torrent_performance_settings(profile="parallel_file")
        self.assertEqual(settings["connections_limit"], 12)
        self.assertEqual(settings["connection_speed"], 4)
        self.assertEqual(settings["torrent_connect_boost"], 4)
        self.assertEqual(settings["request_queue_time"], 2)
        self.assertEqual(settings["max_out_request_queue"], 32)
        self.assertEqual(settings["file_pool_size"], 4)
        self.assertEqual(settings["aio_threads"], 1)
        self.assertEqual(settings["hashing_threads"], 1)
        self.assertNotIn("max_queued_disk_bytes", settings)

    def test_fast_profile_retains_high_throughput_request_budget(self):
        settings = torrent_performance_settings(profile="fast")
        self.assertEqual(settings["connections_limit"], 320)
        self.assertEqual(settings["max_out_request_queue"], 1024)

    def test_parallel_session_caps_only_exposed_alert_queue_setting(self):
        from unittest.mock import patch

        class FakeSession:
            def __init__(self):
                self.values = {
                    "alert_mask": 0,
                    "alert_queue_size": 4096,
                    "max_queued_disk_bytes": 1024,
                }

            def get_settings(self):
                return dict(self.values)

            def apply_settings(self, values):
                self.values.update(values)

        class FakeEngine:
            alert = type("Alert", (), {
                "category_t": type("Category", (), {"performance_warning": 16}),
            })()

            def __init__(self):
                self.created = FakeSession()

            def session(self, settings):
                self.initial_settings = settings
                return self.created

        engine = FakeEngine()
        with patch.dict(os.environ, {"STORELIMITLESS_TORRENT_ALERT_QUEUE_SIZE": "512"}):
            session = create_torrent_session(engine, profile="parallel_file")
        self.assertEqual(session.get_settings()["alert_queue_size"], 512)
        self.assertEqual(session.get_settings()["max_queued_disk_bytes"], 1024)
        self.assertTrue(session.get_settings()["alert_mask"] & 16)
        self.assertEqual(engine.initial_settings["max_out_request_queue"], 32)





def enable_torrent_alert_categories(session, engine) -> tuple[str, ...]:
    """Enable required alert categories across libtorrent 1.2, 2.0 and 2.1 bindings.

    Python bindings historically exposed notification-suffixed names while
    newer bindings also expose the C++ category names. Cache flush and read-piece
    alerts are storage alerts; if that category is not enabled, progressive
    torrent uploads wait for an alert the session is configured to discard.
    """
    alert_type = getattr(engine, "alert", None)
    categories = getattr(alert_type, "category_t", None)
    if categories is None:
        raise RuntimeError("Installed python-libtorrent binding does not expose alert categories")

    current = session.get_settings()
    mask = int(current.get("alert_mask", 0) or 0)
    enabled_names: list[str] = []
    storage_mask = 0

    for aliases in (
        ("storage_notification", "storage"),
        ("error_notification", "error"),
        ("status_notification", "status"),
    ):
        for name in aliases:
            category = getattr(categories, name, None)
            if category is None:
                continue
            value = int(category)
            mask |= value
            enabled_names.append(name)
            if aliases[0] == "storage_notification":
                storage_mask |= value

    if not storage_mask:
        raise RuntimeError(
            "Installed python-libtorrent binding exposes no storage alert category; "
            "progressive piece reads require cache_flushed_alert and read_piece_alert"
        )

    session.apply_settings({"alert_mask": mask})
    applied = session.get_settings()
    applied_mask = int(applied.get("alert_mask", mask) or 0)
    if applied_mask & storage_mask != storage_mask:
        raise RuntimeError("Could not enable libtorrent storage alerts required for progressive torrent uploads")

    return tuple(enabled_names)


def create_torrent_session(engine, *, metadata_only=False, profile=None):
    settings = torrent_performance_settings(metadata_only=metadata_only, profile=profile)
    session = engine.session(settings)
    # Enable storage alerts at the single session initialization boundary,
    # before any handle can generate flush/read alerts. Preserve existing
    # categories while adding storage, error and status notifications.
    enable_torrent_alert_categories(session, engine)
    if "max_out_request_queue" not in settings:
        return session
    # Older 1.2 builds can have a much smaller disk queue than current 2.x.
    # Increase only when below the floor; never shrink a newer engine's queue.
    # Use the actual installed binding's values, not a hard-coded version.
    try:
        current = session.get_settings()
        changes = {}
        # The 32 MiB floor is useful for one high-throughput session, but is
        # multiplied by every selected-file session in parallel_file mode.
        # Keep libtorrent's own default for these small isolated sessions.
        if (
            profile != "parallel_file"
            and "max_queued_disk_bytes" in current
            and current["max_queued_disk_bytes"] < DISK_QUEUE_FLOOR
        ):
            changes["max_queued_disk_bytes"] = DISK_QUEUE_FLOOR
        # Keep memory diagnostics enabled without consuming an unbounded
        # alert queue. Progressive uploads require storage alerts, while the
        # monitor also consumes periodic performance warnings.
        category = getattr(getattr(getattr(engine, "alert", None), "category_t", None), "performance_warning", None)
        if category is not None and "alert_mask" in current:
            changes["alert_mask"] = int(current["alert_mask"]) | int(category)

        # Explicit alert retention bounds are supported by current libtorrent
        # 2.x builds. Apply them only when exposed by the installed binding;
        # older 1.2 builds keep their own defaults. Do not change disk-cache,
        # outstanding-operation, or expiry values without target-host
        # throughput/disk measurements.
        if profile == "parallel_file":
            try:
                alert_queue_limit = int(os.environ.get("STORELIMITLESS_TORRENT_ALERT_QUEUE_SIZE", "1000"))
            except (TypeError, ValueError):
                alert_queue_limit = 1000
            alert_queue_limit = max(64, min(alert_queue_limit, 10_000))
            for key in ("alert_queue_size", "alert_maximum_queue_size"):
                if key in current:
                    current_limit = int(current[key] or 0)
                    changes[key] = (
                        min(current_limit, alert_queue_limit)
                        if current_limit > 0 else alert_queue_limit
                    )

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
