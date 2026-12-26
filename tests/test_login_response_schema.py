"""Regression coverage for the login response's nested account statistics."""

import ast
from pathlib import Path

from pydantic import TypeAdapter


def test_login_profile_response_accepts_nested_account_statistics():
    source_path = (
        Path(__file__).resolve().parents[1]
        / "backend"
        / "server"
        / "routers"
        / "accounts.py"
    )
    module = ast.parse(source_path.read_text(encoding="utf-8"))

    aliases = {}
    login_function = None
    for node in module.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "LoginStatistics",
                    "LoginProfile",
                }:
                    aliases[target.id] = ast.unparse(node.value)
        elif isinstance(node, ast.AsyncFunctionDef) and node.name == "login":
            login_function = node

    assert aliases == {
        "LoginStatistics": "dict[str, dict[str, int]]",
        "LoginProfile": "dict[str, str | int | LoginStatistics]",
    }
    assert login_function is not None
    assert ast.unparse(login_function.returns) == "tuple[dict[str, str], LoginProfile]"

    profile = {
        "username": "test-user",
        "first_name": "Test",
        "last_name": "User",
        "home_directory_id": 42,
        "statistics": {
            "home": {"file_count": 0, "directory_count": 3},
            "favorites": {"file_count": 0, "directory_count": 0},
        },
    }
    profile_type = dict[str, str | int | dict[str, dict[str, int]]]

    assert TypeAdapter(profile_type).validate_python(profile) == profile
