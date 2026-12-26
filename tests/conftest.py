"""Shared test bootstrap for the intentionally local-only environment module.

Local developer checkouts keep core/utils/env.py ignored by Git. CI therefore
needs safe placeholders for imports, but a real local module must always win.
No network calls or production credentials are created here.
"""
from __future__ import annotations

import importlib
import sys
from types import ModuleType


def _install_environment_fallback() -> None:
    try:
        # Load the developer's real local configuration before individual test
        # modules can install partial sys.modules placeholders with setdefault().
        importlib.import_module("core.utils.env")
        return
    except ModuleNotFoundError as error:
        if error.name != "core.utils.env":
            raise

    test_environment = ModuleType("core.utils.env")
    test_environment.__doc__ = "Non-secret placeholders used only when local env.py is absent."
    test_environment.DATABASE_URL = ""
    test_environment.SECRET_KEY = "storelimitless-test-only-secret"
    test_environment.GOOGLE_API_KEY = ""
    test_environment.DISCORD_TOKEN = ""
    test_environment.DISCORD_FILE_DUMP_IDS = ()
    sys.modules["core.utils.env"] = test_environment


_install_environment_fallback()
