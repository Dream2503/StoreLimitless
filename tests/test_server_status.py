"""Regression coverage for authenticated server-status metric helpers."""

from backend.server.routers.server_status import _health


def test_server_status_health_is_healthy_under_normal_load() -> None:
    process = {"state": "running"}
    assert _health(42.0, 55.0, 60.0, 0.0, process) == "healthy"


def test_server_status_warns_at_high_cpu_memory_disk_or_swap() -> None:
    process = {"state": "S"}
    assert _health(86.0, 40.0, 20.0, 0.0, process) == "warning"
    assert _health(30.0, 86.0, 20.0, 0.0, process) == "warning"
    assert _health(30.0, 40.0, 86.0, 0.0, process) == "warning"
    assert _health(30.0, 40.0, 20.0, 76.0, process) == "warning"


def test_server_status_marks_critical_resource_pressure() -> None:
    process = {"state": "S"}
    assert _health(96.0, 40.0, 20.0, 0.0, process) == "critical"
    assert _health(30.0, 96.0, 20.0, 0.0, process) == "critical"
    assert _health(30.0, 40.0, 96.0, 0.0, process) == "critical"


def test_server_status_degrades_when_process_state_is_unavailable() -> None:
    assert _health(20.0, 30.0, 30.0, 0.0, {"state": "UNKNOWN"}) == "degraded"


def test_server_status_unknown_disk_does_not_degrade_health() -> None:
    process = {"state": "running"}
    assert _health(10.0, 40.0, None, 10.0, process) == "healthy"


def test_server_status_android_proc_state_values_are_running() -> None:
    for state in ("S", "R", "D", "I"):
        assert _health(10.0, 40.0, None, 10.0, {"state": state}) == "healthy"
