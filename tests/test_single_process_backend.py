"""Regression tests for single-process backend startup validation."""

from types import SimpleNamespace

import pytest

import backend.server.app as server_app


class ConcurrentImportRegistry:
    """Stand-in for sys.modules that rejects direct iteration."""

    def __init__(self, names=()):
        self.names = tuple(names)

    def copy(self):
        # The validator must iterate over this stable snapshot, not this object.
        return {name: object() for name in self.names}

    def __iter__(self):
        raise RuntimeError("sys.modules changed size during iteration")


def _run_with_registry(monkeypatch, names=()):
    registry = ConcurrentImportRegistry(names)
    monkeypatch.setattr(server_app, "sys", SimpleNamespace(modules=registry))
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    return server_app.validate_single_process_backend()


def test_validator_uses_a_snapshot_of_loaded_modules(monkeypatch):
    _run_with_registry(monkeypatch)


def test_validator_still_rejects_gunicorn_submodules(monkeypatch):
    with pytest.raises(RuntimeError, match="Gunicorn"):
        _run_with_registry(monkeypatch, ("gunicorn.worker",))
