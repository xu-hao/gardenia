"""The client adapter boundary, and Codex's plugin reads through its documented CLI."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from typing import Any

import pytest

import gardenia
from conftest import codex_plugin_entry, make_isolated_env, make_python_shim
from gardenia.clients import ADAPTERS
from gardenia.models import BUILTIN_PLUGINS, SUPPORTED_CLIENTS, Finding, PluginSpec

SOURCE_DIR = Path(gardenia.__file__).resolve().parent
ADAPTER_MODULES = frozenset({"clients.py"})

CODEX_SHIM = """
import sys
from pathlib import Path
if sys.argv[1:] == ["plugin", "list", "--json"]:
    print(Path(__LISTING__).read_text(encoding="utf-8"), end="")
    sys.exit(0)
if "--version" in sys.argv:
    print("codex-cli 0.177.4")
sys.exit(0)
"""


def _client_names_in(node: ast.AST) -> set[str]:
    return {
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value in SUPPORTED_CLIENTS
    }


def client_name_comparisons(source: str) -> list[int]:
    """Return the line numbers of comparisons in source that name a client."""

    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Compare) and any(_client_names_in(operand) for operand in (node.left, *node.comparators))
    ]


def test_registry_has_one_adapter_per_supported_client() -> None:
    assert set(ADAPTERS) == set(SUPPORTED_CLIENTS)
    assert all(adapter.name == name for name, adapter in ADAPTERS.items())


def test_nothing_outside_the_adapters_compares_a_client_name() -> None:
    offenders = sorted(
        f"{path.name}:{line}"
        for path in SOURCE_DIR.glob("*.py")
        if path.name not in ADAPTER_MODULES
        for line in client_name_comparisons(path.read_text(encoding="utf-8"))
    )
    assert offenders == []


@pytest.mark.parametrize(
    "snippet",
    ['if client == "claude":\n    pass', 'if name in ("codex", "agy"):\n    pass', 'ok = "agy" != value'],
)
def test_the_boundary_check_flags_client_name_comparisons(snippet: str) -> None:
    assert client_name_comparisons(snippet)


@pytest.mark.parametrize(
    "snippet",
    ["client in SUPPORTED_CLIENTS", 'plugins = {"claude": 1}', 'label = "Claude Code"'],
)
def test_the_boundary_check_allows_registry_lookups_and_labels(snippet: str) -> None:
    assert client_name_comparisons(snippet) == []


def _builtin(name: str) -> PluginSpec:
    return next(spec for spec in BUILTIN_PLUGINS if spec.name == name)


def _codex(tmp_path: Path, listing: str) -> tuple[str, dict[str, str], Path]:
    """Install a fake codex whose plugin list --json prints listing; return its path, env and home."""

    env, home, bin_dir = make_isolated_env(tmp_path)
    listing_file = tmp_path / "codex-plugin-list.json"
    listing_file.write_text(listing, encoding="utf-8")
    make_python_shim(bin_dir, "codex", CODEX_SHIM.replace("__LISTING__", repr(str(listing_file))))
    return str(bin_dir / "codex"), env, home


def test_codex_plugin_state_comes_from_the_plugin_list(tmp_path: Path) -> None:
    listing = {
        "installed": [codex_plugin_entry("agrein@agrein", "0.9.0", True)],
        "available": [
            {"pluginId": "howhard@howhard", "name": "howhard", "marketplaceName": "howhard", "installed": False}
        ],
    }
    path, env, home = _codex(tmp_path, json.dumps(listing))

    findings: list[Finding] = []
    plugins, error = ADAPTERS["codex"].inspect_plugins(
        path, env=env, home=home, findings=findings, specs=[_builtin("agrein"), _builtin("howhard")]
    )

    assert (error, findings) == (None, [])
    assert plugins["agrein"] == {
        "installed": True,
        "enabled": True,
        "version": "0.9.0",
        "scope": "user",
        "marketplace_present": True,
        "install_path": None,
    }
    assert plugins["howhard"] == {
        "installed": False,
        "enabled": False,
        "version": None,
        "scope": None,
        "marketplace_present": True,
        "install_path": None,
    }


def test_codex_plugin_state_ignores_its_config_and_cache(tmp_path: Path) -> None:
    path, env, home = _codex(tmp_path, json.dumps({"installed": [], "available": []}))
    codex_dir = home / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(
        '[marketplaces.agrein]\nsource = "x"\n\n[plugins."agrein@agrein"]\nenabled = true\n', encoding="utf-8"
    )
    manifest = codex_dir / "plugins" / "cache" / "agrein" / "agrein" / "0.9.0" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"name": "agrein", "version": "0.9.0"}), encoding="utf-8")

    plugins, error = ADAPTERS["codex"].inspect_plugins(
        path, env=env, home=home, findings=[], specs=[_builtin("agrein")]
    )

    assert error is None
    assert plugins["agrein"]["installed"] is False
    assert plugins["agrein"]["marketplace_present"] is False


def _codex_cache_dir(root: Path) -> Path:
    return root / "plugins" / "cache" / "agrein" / "agrein" / "0.9.0"


def _codex_agrein_listing() -> str:
    return json.dumps({"installed": [codex_plugin_entry("agrein@agrein", "0.9.0", True)], "available": []})


def test_codex_cache_is_read_under_codex_home(tmp_path: Path) -> None:
    path, env, home = _codex(tmp_path, _codex_agrein_listing())
    codex_home = tmp_path / "custom-codex"
    _codex_cache_dir(codex_home).mkdir(parents=True)
    _codex_cache_dir(home / ".codex").mkdir(parents=True)
    env["CODEX_HOME"] = str(codex_home)

    plugins, error = ADAPTERS["codex"].inspect_plugins(path, env=env, home=home, findings=[], specs=[_builtin("agrein")])

    assert error is None
    assert plugins["agrein"]["install_path"] == str(_codex_cache_dir(codex_home))


@pytest.mark.parametrize("codex_home", [None, ""])
def test_codex_cache_is_read_under_dot_codex_without_codex_home(tmp_path: Path, codex_home: str | None) -> None:
    path, env, home = _codex(tmp_path, _codex_agrein_listing())
    _codex_cache_dir(home / ".codex").mkdir(parents=True)
    if codex_home is not None:
        env["CODEX_HOME"] = codex_home

    plugins, error = ADAPTERS["codex"].inspect_plugins(path, env=env, home=home, findings=[], specs=[_builtin("agrein")])

    assert error is None
    assert plugins["agrein"]["install_path"] == str(_codex_cache_dir(home / ".codex"))


def test_codex_home_from_the_shell_never_reaches_a_test() -> None:
    assert "CODEX_HOME" not in os.environ


def test_codex_unreadable_plugin_list_is_an_error_with_a_finding(tmp_path: Path) -> None:
    path, env, home = _codex(tmp_path, "this is not json")

    findings: list[Finding] = []
    plugins, error = ADAPTERS["codex"].inspect_plugins(
        path, env=env, home=home, findings=findings, specs=[_builtin("agrein")]
    )

    assert plugins == {}
    assert error
    assert [finding.message.split(":")[0] for finding in findings] == [
        "Invalid JSON returned by 'codex plugin list --json'"
    ]


def test_codex_copies_list_every_installed_copy_of_the_plugin(tmp_path: Path) -> None:
    listing = {
        "installed": [
            codex_plugin_entry("agrein@agrein", "0.9.0", True),
            codex_plugin_entry("agrein@fork", "0.8.0", False),
            codex_plugin_entry("howhard@howhard", "6.0.0", True),
        ],
        "available": [],
    }
    path, env, home = _codex(tmp_path, json.dumps(listing))

    copies, error = ADAPTERS["codex"].copies_of(path, env=env, home=home, spec=_builtin("agrein"))

    assert error is None
    assert copies == [
        {"id": "agrein@agrein", "scope": "user", "version": "0.9.0", "enabled": True, "project_path": None},
        {"id": "agrein@fork", "scope": "user", "version": "0.8.0", "enabled": False, "project_path": None},
    ]


def test_codex_reports_its_own_version_from_the_cli(tmp_path: Path) -> None:
    path, env, _ = _codex(tmp_path, json.dumps({"installed": [], "available": []}))
    assert ADAPTERS["codex"].version(path, env) == "0.177.4"


def _claude_commands(pinfo: dict[str, Any], *, needs_refresh: bool) -> list[list[str]]:
    actions, _ = ADAPTERS["claude"].plan_plugin(_builtin("agrein"), pinfo, needs_refresh=needs_refresh)
    return [action.command for action in actions if action.kind == "command"]


def test_claude_fresh_install_registers_the_marketplace_and_installs_the_user_copy() -> None:
    source = _builtin("agrein").source.removeprefix("git+")
    assert _claude_commands({"installed": False}, needs_refresh=False) == [
        ["claude", "plugin", "marketplace", "add", source],
        ["claude", "plugin", "install", "agrein@agrein", "--scope", "user"],
    ]


def test_claude_refresh_updates_then_enables_the_user_copy() -> None:
    pinfo = {"installed": True, "enabled": False, "scope": "user", "version": "0.8.0"}
    assert _claude_commands(pinfo, needs_refresh=True) == [
        ["claude", "plugin", "marketplace", "update", "agrein"],
        ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
        ["claude", "plugin", "enable", "agrein@agrein", "--scope", "user"],
    ]


def test_claude_enable_names_the_user_scope() -> None:
    pinfo = {"installed": True, "enabled": False, "scope": "user", "version": "0.9.0"}
    assert _claude_commands(pinfo, needs_refresh=False) == [
        ["claude", "plugin", "enable", "agrein@agrein", "--scope", "user"]
    ]
    assert ADAPTERS["claude"].enable_remediation("agrein") == "claude plugin enable agrein@agrein --scope user"


@pytest.mark.parametrize("scope", ["project", "local", "managed", None])
def test_claude_upgrade_leaves_a_copy_outside_the_user_scope_alone(scope: str | None) -> None:
    pinfo = {"installed": True, "enabled": True, "scope": scope, "version": "0.8.0"}
    actions, _ = ADAPTERS["claude"].plan_plugin(_builtin("agrein"), pinfo, needs_refresh=True)
    assert [action.kind for action in actions] == ["skip"]
    assert "setup updates only the user scope" in actions[0].description


@pytest.mark.parametrize("scope", ["project", "local"])
def test_claude_leaves_a_disabled_copy_outside_the_user_scope_disabled(scope: str) -> None:
    pinfo = {"installed": True, "enabled": False, "scope": scope, "version": "0.9.0"}
    assert _claude_commands(pinfo, needs_refresh=False) == []
