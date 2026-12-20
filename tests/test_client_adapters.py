"""The client adapter boundary, and Codex's plugin reads through its documented CLI."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from typing import Any

import pytest

import gardenia
from conftest import (
    CODEX_FLAG_ARGS,
    CODEX_FLAG_LIST_COMMAND,
    CODEX_PLAIN_ARGS,
    CODEX_PLAIN_LIST_COMMAND,
    IDENTIFIER_KEYS,
    IDENTIFIER_PARAMS,
    codex_plugin_entry,
    identifier_entry,
    install_healthy_host_shims,
    make_isolated_env,
    make_python_shim,
    plugin_list_calls,
    set_plugin_list_mode,
)
from gardenia import clients as clients_mod
from gardenia.clients import ADAPTERS
from gardenia.models import BUILTIN_PLUGINS, DEFAULT_TIMEOUT_SECONDS, SUPPORTED_CLIENTS, Finding, PluginSpec

SOURCE_DIR = Path(gardenia.__file__).resolve().parent
ADAPTER_MODULES = frozenset({"clients.py"})

CODEX_SHIM = """
import sys
from pathlib import Path
if sys.argv[1:4] == ["plugin", "list", "--json"]:
    print(Path(__LISTING__).read_text(encoding="utf-8"), end="")
    sys.exit(0)
if "--version" in sys.argv:
    print("codex-cli 0.177.4")
sys.exit(0)
"""


DEFINITION_MODULE = "models.py"


def client_name_literals(source: str, module: str = "snippet.py") -> list[int]:
    """Return the line numbers of string literals in source that spell a client name.

    The SUPPORTED_CLIENTS definition in models.py is the one allowed spelling, so its literals are left out there.
    """

    tree = ast.parse(source)
    exempt: set[int] = set()
    if module == DEFINITION_MODULE:
        for statement in tree.body:
            if isinstance(statement, ast.AnnAssign) and getattr(statement.target, "id", None) == "SUPPORTED_CLIENTS":
                exempt.update(id(node) for node in ast.walk(statement))
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in SUPPORTED_CLIENTS
        and id(node) not in exempt
    )


def test_registry_has_one_adapter_per_supported_client() -> None:
    assert set(ADAPTERS) == set(SUPPORTED_CLIENTS)
    assert all(adapter.name == name for name, adapter in ADAPTERS.items())


def test_nothing_outside_the_adapters_spells_a_client_name() -> None:
    offenders = []
    for path in sorted(SOURCE_DIR.rglob("*.py")):
        relative = path.relative_to(SOURCE_DIR).as_posix()
        if relative in ADAPTER_MODULES:
            continue
        offenders.extend(f"{relative}:{line}" for line in client_name_literals(path.read_text(encoding="utf-8"), relative))
    assert offenders == []


@pytest.mark.parametrize(
    "snippet",
    [
        'if client == "claude":\n    pass',
        'match client:\n    case "agy":\n        pass',
        'for name in ("codex", "agy"):\n    pass',
        'plugins.get("claude")',
        'ADAPTERS_BY_LABEL["agy"]',
        'CLIENT = "codex"',
        'ok = "agy" != value',
    ],
)
def test_the_boundary_check_flags_every_spelling_of_a_client_name(snippet: str) -> None:
    assert client_name_literals(snippet)


@pytest.mark.parametrize(
    "snippet",
    ["client in SUPPORTED_CLIENTS", "ADAPTERS[client]", 'label = "Claude Code"', 'names = ["claudette", "codex-cli"]'],
)
def test_the_boundary_check_allows_registry_lookups_and_labels(snippet: str) -> None:
    assert client_name_literals(snippet) == []


def test_the_models_definition_of_supported_clients_is_the_only_allowed_spelling() -> None:
    definition = 'SUPPORTED_CLIENTS: tuple[str, ...] = ("codex", "claude", "agy")'
    assert client_name_literals(definition, DEFINITION_MODULE) == []
    assert client_name_literals(definition, "host.py") == [1, 1, 1]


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
        f"Invalid JSON returned by '{CODEX_FLAG_LIST_COMMAND}'"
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
    pinfo = {"installed": True, "id": "agrein@agrein", "enabled": False, "scope": "user", "version": "0.8.0"}
    assert _claude_commands(pinfo, needs_refresh=True) == [
        ["claude", "plugin", "marketplace", "update", "agrein"],
        ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
        ["claude", "plugin", "enable", "agrein@agrein", "--scope", "user"],
    ]


def test_claude_enable_names_the_user_scope() -> None:
    pinfo = {"installed": True, "id": "agrein@agrein", "enabled": False, "scope": "user", "version": "0.9.0"}
    assert _claude_commands(pinfo, needs_refresh=False) == [
        ["claude", "plugin", "enable", "agrein@agrein", "--scope", "user"]
    ]
    assert ADAPTERS["claude"].enable_remediation("agrein") == "claude plugin enable agrein@agrein --scope user"
    # Any other copy is named by the id Claude Code lists it with, so the remediation names the copy it reports.
    project = {"id": "agrein@agrein", "scope": "project", "version": "0.9.0", "enabled": False}
    assert ADAPTERS["claude"].enable_remediation("agrein", project) == "claude plugin enable agrein@agrein"
    fork = {"id": "agrein@fork", "scope": "user", "version": "0.8.0", "enabled": False}
    assert ADAPTERS["claude"].enable_remediation("agrein", fork) == "claude plugin enable agrein@fork"


def _claude_plan(listing: list[dict[str, Any]], *, needs_refresh: bool) -> tuple[list[list[str]], list[str]]:
    # Plan from the state that the listing produces, as setup does.
    pinfo = ADAPTERS["claude"].plugin_state(listing, "agrein")
    actions, _ = ADAPTERS["claude"].plan_plugin(_builtin("agrein"), pinfo, needs_refresh=needs_refresh)
    commands = [action.command for action in actions if action.kind == "command"]
    return commands, [action.description for action in actions if action.kind == "skip"]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("needs_refresh", [False, True])
@pytest.mark.parametrize(
    ("scope", "where"),
    [
        pytest.param("project", "project scope", id="project"),
        pytest.param("local", "local scope", id="local"),
        pytest.param("managed", "managed scope", id="managed"),
        pytest.param(None, "no scope reported", id="unscoped"),
    ],
)
def test_claude_copy_outside_the_user_scope_is_the_only_copy_so_setup_only_skips_it(
    enabled: bool, needs_refresh: bool, scope: str | None, where: str
) -> None:
    listing = [{"id": "agrein@agrein", "scope": scope, "version": "0.8.0", "enabled": enabled, "projectPath": "/app"}]

    commands, notes = _claude_plan(listing, needs_refresh=needs_refresh)

    # Setup installs nothing beside this copy, and enables and updates nothing: it names the copy and leaves it.
    assert commands == []
    state = "enabled" if enabled else "disabled"
    assert notes == [
        f"Claude Code copy 'agrein@agrein' (version 0.8.0, {state}, {where}) is left as it is: "
        "setup manages only 'agrein@agrein' in the user scope."
    ]


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("needs_refresh", [False, True])
@pytest.mark.parametrize(
    ("scope", "where"),
    [
        pytest.param("user", "user scope", id="user"),
        pytest.param("project", "project scope", id="project"),
        pytest.param(None, "no scope reported", id="unscoped"),
    ],
)
def test_claude_fork_copy_alone_is_noted_by_its_own_id_and_gets_no_enable_or_update(
    enabled: bool, needs_refresh: bool, scope: str | None, where: str
) -> None:
    listing = [{"id": "agrein@fork", "scope": scope, "version": "0.8.0", "enabled": enabled, "projectPath": "/app"}]

    commands, notes = _claude_plan(listing, needs_refresh=needs_refresh)

    assert commands == []
    state = "enabled" if enabled else "disabled"
    assert notes == [
        f"Claude Code copy 'agrein@fork' (version 0.8.0, {state}, {where}) is left as it is: "
        "setup manages only 'agrein@agrein' in the user scope."
    ]


PLUGIN_LIST_SHIM = """
import sys
from pathlib import Path
if sys.argv[1:4] == ["plugin", "list", "--json"]:
    print(Path(__LISTING__).read_text(encoding="utf-8"), end="")
sys.exit(0)
"""


def _listing_cli(tmp_path: Path, client: str, listing: str) -> tuple[str, dict[str, str], Path]:
    """Install a fake client CLI whose plugin list --json prints listing; return its path, env and home."""

    env, home, bin_dir = make_isolated_env(tmp_path)
    listing_file = tmp_path / f"{client}-plugin-list.json"
    listing_file.write_text(listing, encoding="utf-8")
    make_python_shim(bin_dir, client, PLUGIN_LIST_SHIM.replace("__LISTING__", repr(str(listing_file))))
    return str(bin_dir / client), env, home


def _listing(client: str, entries: list[Any]) -> Any:
    """A plugin list as the client prints it: Codex's installed and available arrays, or one flat list."""

    return {"installed": entries, "available": []} if client == "codex" else entries


_GOOD_ENTRY: dict[str, Any] = {
    "codex": codex_plugin_entry("agrein@agrein", "0.9.0", True),
    "claude": {"id": "agrein@agrein", "scope": "user", "version": "0.9.0", "enabled": True},
    "agy": {"name": "agrein", "version": "0.9.0", "enabled": True},
}


@pytest.mark.parametrize("client", ["codex", "claude", "agy"])
def test_a_listing_whose_installed_entries_all_name_their_plugin_is_read(tmp_path: Path, client: str) -> None:
    path, env, home = _listing_cli(tmp_path, client, json.dumps(_listing(client, [_GOOD_ENTRY[client]])))

    copies, error = ADAPTERS[client].copies_of(path, env=env, home=home, spec=_builtin("agrein"))

    assert error is None
    assert [copy["version"] for copy in copies] == ["0.9.0"]


def test_codex_copies_are_matched_by_plugin_id_so_a_fork_copy_without_a_name_is_still_a_copy(tmp_path: Path) -> None:
    listing = {
        "installed": [
            {"pluginId": "agrein@fork", "marketplaceName": "fork", "version": "0.8.0", "installed": True, "enabled": True},
            {"pluginId": "agrein@agrein", "marketplaceName": "agrein", "version": "0.9.0", "installed": True, "enabled": True},
            codex_plugin_entry("agreinx@agrein", "0.9.0", True),
        ],
        "available": [],
    }
    path, env, home = _listing_cli(tmp_path, "codex", json.dumps(listing))

    copies, error = ADAPTERS["codex"].copies_of(path, env=env, home=home, spec=_builtin("agrein"))

    assert error is None
    assert [(copy["id"], copy["version"]) for copy in copies] == [("agrein@fork", "0.8.0"), ("agrein@agrein", "0.9.0")]


def test_codex_available_entry_that_is_not_an_object_makes_the_listing_unreadable(tmp_path: Path) -> None:
    # Marketplace presence is read from the available entries, so one that is not an object cannot be skipped.
    listing = {"installed": [codex_plugin_entry("agrein@agrein", "0.9.0", True)], "available": ["howhard@howhard"]}
    path, env, home = _listing_cli(tmp_path, "codex", json.dumps(listing))
    findings: list[Finding] = []

    plugins, error = ADAPTERS["codex"].inspect_plugins(
        path, env=env, home=home, findings=findings, specs=[_builtin("agrein")]
    )

    message = f"Unexpected JSON structure from '{CODEX_FLAG_LIST_COMMAND}' (expected installed and available lists of objects)."
    assert (plugins, error) == ({}, message)
    assert [finding.message for finding in findings] == [message]


_SHAPE_TEXT = {
    "codex": "name@marketplace with no whitespace",
    "claude": "name@marketplace with no whitespace",
    "agy": "a name with no whitespace or @",
}


@pytest.mark.parametrize(("client", "case", "value", "readable"), IDENTIFIER_PARAMS)
def test_an_installed_identifier_is_read_only_when_it_has_the_documented_shape(
    tmp_path: Path, client: str, case: str, value: Any, readable: bool
) -> None:
    # The stack's own entry is listed first, so the verdict rests on the second entry alone.
    listing = _listing(client, [_GOOD_ENTRY[client], identifier_entry(client, value)])
    path, env, home = _listing_cli(tmp_path, client, json.dumps(listing))
    findings: list[Finding] = []

    plugins, error = ADAPTERS[client].inspect_plugins(
        path, env=env, home=home, findings=findings, specs=[_builtin("agrein")]
    )

    if readable:
        assert (error, findings) == (None, [])
        assert plugins["agrein"]["installed"] is True
        return
    problem = (
        "installed entry 2 is not an object"
        if case == "not-an-object"
        else f"installed entry 2 has no usable '{IDENTIFIER_KEYS[client]}' (expected {_SHAPE_TEXT[client]})"
    )
    command = CODEX_FLAG_LIST_COMMAND if client == "codex" else f"{client} plugin list --json"
    message = f"Could not read {ADAPTERS[client].label} plugins via '{command}': {problem}."
    assert (plugins, error) == ({}, message)
    assert [finding.message for finding in findings] == [message]


@pytest.mark.parametrize("client", ["codex", "claude", "agy"])
def test_a_case_variant_of_the_plugin_name_is_a_copy_that_no_refresh_replaces(tmp_path: Path, client: str) -> None:
    # The removal guard counts the copy, so the CLI stays. The stack's state and its refresh still match exactly.
    variant = "Agrein" if client == "agy" else "Agrein@agrein"
    path, env, home = _listing_cli(tmp_path, client, json.dumps(_listing(client, [identifier_entry(client, variant)])))

    copies, error = ADAPTERS[client].copies_of(path, env=env, home=home, spec=_builtin("agrein"))
    plugins, _ = ADAPTERS[client].inspect_plugins(path, env=env, home=home, findings=[], specs=[_builtin("agrein")])

    assert error is None
    assert [copy["id"] for copy in copies] == [variant]
    assert plugins["agrein"]["installed"] is False
    assert ADAPTERS[client].refreshes(copies[0], "agrein") is False


def test_claude_state_reports_the_exact_id_then_the_user_scope_then_an_enabled_copy() -> None:
    listing = [
        {"id": "agrein@fork", "scope": "user", "version": "0.8.0", "enabled": True},
        {"id": "agrein@agrein", "scope": "project", "version": "0.7.0", "enabled": True, "projectPath": "/app"},
        {"id": "agrein@agrein", "scope": "user", "version": "0.9.0", "enabled": False, "installPath": "/cache/agrein"},
    ]

    state = ADAPTERS["claude"].plugin_state(listing, "agrein")

    # The exact id beats another marketplace, and among copies with the exact id the user scope wins.
    assert state == {
        "installed": True,
        "id": "agrein@agrein",
        "enabled": False,
        "version": "0.9.0",
        "scope": "user",
        "install_path": "/cache/agrein",
    }


def test_claude_fork_copy_alone_is_the_copy_the_state_reports_as_main_did() -> None:
    listing = [{"id": "agrein@fork", "scope": "user", "version": "0.8.0", "enabled": True, "installPath": "/cache/fork"}]

    assert ADAPTERS["claude"].plugin_state(listing, "agrein") == {
        "installed": True,
        "id": "agrein@fork",
        "enabled": True,
        "version": "0.8.0",
        "scope": "user",
        "install_path": "/cache/fork",
    }


def test_claude_project_only_copy_is_the_copy_the_state_reports_as_main_did() -> None:
    listing = [
        {"id": "agrein@agrein", "scope": "project", "version": "0.9.0", "enabled": True, "installPath": "/cache/project"}
    ]

    assert ADAPTERS["claude"].plugin_state(listing, "agrein") == {
        "installed": True,
        "id": "agrein@agrein",
        "enabled": True,
        "version": "0.9.0",
        "scope": "project",
        "install_path": "/cache/project",
    }
    assert ADAPTERS["claude"].plugin_state([], "agrein") == {
        "installed": False,
        "enabled": False,
        "version": None,
        "scope": None,
    }


@pytest.mark.parametrize("managed_enabled", [True, False])
@pytest.mark.parametrize("needs_refresh", [False, True])
def test_claude_with_both_copies_listed_manages_the_user_copy_and_ignores_the_fork(
    managed_enabled: bool, needs_refresh: bool
) -> None:
    listing = [
        {"id": "agrein@fork", "scope": "user", "version": "0.8.0", "enabled": True},
        {"id": "agrein@agrein", "scope": "user", "version": "0.9.0", "enabled": managed_enabled},
    ]

    commands, notes = _claude_plan(listing, needs_refresh=needs_refresh)

    expected: list[list[str]] = []
    if needs_refresh:
        expected += [
            ["claude", "plugin", "marketplace", "update", "agrein"],
            ["claude", "plugin", "update", "agrein@agrein", "--scope", "user"],
        ]
    if not managed_enabled:
        expected.append(["claude", "plugin", "enable", "agrein@agrein", "--scope", "user"])
    assert commands == expected
    # The managed copy is planned as usual, and the fork gets neither an action nor a note.
    up_to_date = (
        [] if needs_refresh or not managed_enabled else ["Claude Code plugin 'agrein@agrein' (0.9.0) is up to date."]
    )
    assert notes == up_to_date


def test_codex_cache_under_a_relative_codex_home_is_reported_as_an_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Codex resolves a relative CODEX_HOME against the directory it runs in, so gardenia does the same.
    monkeypatch.chdir(tmp_path)
    path, env, home = _codex(tmp_path, _codex_agrein_listing())
    env["CODEX_HOME"] = "custom-codex"
    _codex_cache_dir(tmp_path / "custom-codex").mkdir(parents=True)

    plugins, error = ADAPTERS["codex"].inspect_plugins(path, env=env, home=home, findings=[], specs=[_builtin("agrein")])

    assert error is None
    install_path = plugins["agrein"]["install_path"]
    assert Path(install_path).is_absolute()
    assert Path(install_path).resolve() == _codex_cache_dir(tmp_path / "custom-codex").resolve()


@pytest.mark.parametrize(
    ("marketplace", "version"),
    [
        pytest.param("..", "0.9.0", id="marketplace-parent"),
        pytest.param("agrein", "..", id="version-parent"),
        pytest.param("agrein", "../0.9.0", id="version-with-separator"),
        pytest.param("a/b", "0.9.0", id="marketplace-with-separator"),
        pytest.param("a\\b", "0.9.0", id="marketplace-with-backslash"),
        pytest.param("", "0.9.0", id="marketplace-empty"),
        pytest.param("agrein", ".", id="version-dot"),
        pytest.param("agrein", "0.9.0/extra", id="version-with-extra-component"),
    ],
)
def test_codex_cache_is_not_read_through_a_marketplace_or_version_that_is_not_one_name(
    tmp_path: Path, marketplace: str, version: str
) -> None:
    # Both names come from the CLI's output. Each planted directory is one that a traversal or an empty name reaches.
    codex_home = tmp_path / "codex-home"
    for planted in (
        "plugins/cache/agrein/agrein/0.9.0",
        "plugins/agrein/0.9.0",
        "plugins/cache/agrein/0.9.0",
        "plugins/cache/a/b/agrein/0.9.0",
        "plugins/cache/a\\b/agrein/0.9.0",
        "plugins/cache/agrein/agrein/0.9.0/extra",
    ):
        (codex_home / planted).mkdir(parents=True)
    entry = {"pluginId": "agrein@agrein", "name": "agrein", "marketplaceName": marketplace, "version": version}
    path, env, home = _codex(tmp_path, json.dumps({"installed": [{**entry, "installed": True, "enabled": True}], "available": []}))
    env["CODEX_HOME"] = str(codex_home)

    plugins, error = ADAPTERS["codex"].inspect_plugins(path, env=env, home=home, findings=[], specs=[_builtin("agrein")])

    assert error is None
    assert plugins["agrein"]["install_path"] is None


def test_claude_up_to_date_skip_for_the_user_copy_keeps_its_text() -> None:
    pinfo = {"installed": True, "id": "agrein@agrein", "enabled": True, "scope": "user", "version": "0.9.0"}

    actions, _staged = ADAPTERS["claude"].plan_plugin(_builtin("agrein"), pinfo, needs_refresh=False)

    assert [action.description for action in actions] == ["Claude Code plugin 'agrein@agrein' (0.9.0) is up to date."]


def _codex_host(tmp_path: Path) -> tuple[str, dict[str, str], Path, Path]:
    """A healthy fake host; return codex's path, the env, the home, and the log of every fake CLI call."""

    env, home, bin_dir = make_isolated_env(tmp_path)
    log_path = tmp_path / "calls.jsonl"
    install_healthy_host_shims(bin_dir, home, log_path=log_path)
    return str(bin_dir / "codex"), env, home, log_path


def _read_codex(path: str, env: dict[str, str], home: Path) -> tuple[dict[str, Any], str | None, list[Finding]]:
    findings: list[Finding] = []
    plugins, error = ADAPTERS["codex"].inspect_plugins(
        path, env=env, home=home, findings=findings, specs=[_builtin("agrein")]
    )
    return plugins, error, findings


def test_codex_reads_its_plugin_list_with_the_remote_catalog_disabled(tmp_path: Path) -> None:
    path, env, home, log_path = _codex_host(tmp_path)

    plugins, error, findings = _read_codex(path, env, home)

    assert (error, findings) == (None, [])
    assert plugins["agrein"]["installed"] is True
    assert plugin_list_calls(log_path, "codex") == [CODEX_FLAG_ARGS]


def test_codex_falls_back_to_the_plain_list_once_when_the_flag_is_rejected(tmp_path: Path) -> None:
    path, env, home, log_path = _codex_host(tmp_path)
    set_plugin_list_mode(home, "codex", flag="reject")

    plugins, error, findings = _read_codex(path, env, home)

    assert (error, findings) == (None, [])
    assert plugins["agrein"]["installed"] is True
    assert plugin_list_calls(log_path, "codex") == [CODEX_FLAG_ARGS, CODEX_PLAIN_ARGS]


def test_codex_plugin_list_is_not_retried_after_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clients_mod, "PLUGIN_LIST_TIMEOUT_SECONDS", 0.5)
    path, env, home, log_path = _codex_host(tmp_path)
    set_plugin_list_mode(home, "codex", flag="hang")

    plugins, error, findings = _read_codex(path, env, home)

    assert (plugins, error) == ({}, "Command timed out after 0.5s")
    assert [(finding.message, finding.remediation) for finding in findings] == [
        (
            f"Could not list Codex plugins via '{CODEX_FLAG_LIST_COMMAND}': Command timed out after 0.5s",
            CODEX_FLAG_LIST_COMMAND,
        )
    ]
    assert plugin_list_calls(log_path, "codex") == [CODEX_FLAG_ARGS]


def test_codex_failing_plain_list_is_reported_with_the_plain_command(tmp_path: Path) -> None:
    path, env, home, log_path = _codex_host(tmp_path)
    set_plugin_list_mode(home, "codex", flag="reject", plain="fail")

    plugins, error, findings = _read_codex(path, env, home)

    assert (plugins, error) == ({}, "error: plugin list failed")
    assert [(finding.message, finding.remediation) for finding in findings] == [
        (
            f"Could not list Codex plugins via '{CODEX_PLAIN_LIST_COMMAND}': error: plugin list failed",
            CODEX_PLAIN_LIST_COMMAND,
        )
    ]
    assert plugin_list_calls(log_path, "codex") == [CODEX_FLAG_ARGS, CODEX_PLAIN_ARGS]


def test_codex_output_that_is_not_json_is_not_retried_with_the_plain_list(tmp_path: Path) -> None:
    path, env, home, log_path = _codex_host(tmp_path)
    set_plugin_list_mode(home, "codex", flag="garbage")

    plugins, _error, findings = _read_codex(path, env, home)

    assert plugins == {}
    assert [finding.remediation for finding in findings] == [CODEX_FLAG_LIST_COMMAND]
    assert findings[0].message.startswith(f"Invalid JSON returned by '{CODEX_FLAG_LIST_COMMAND}': ")
    assert plugin_list_calls(log_path, "codex") == [CODEX_FLAG_ARGS]


def test_codex_names_each_of_gardenias_directories_that_it_cannot_read(tmp_path: Path) -> None:
    codex = ADAPTERS["codex"]
    root, former = tmp_path / "data: one" / "gardenia" / "marketplaces", Path("/srv/old data/gardenia/marketplaces")
    broken = {"demo": root / "demo", "demo.": root / "demo.", "demo_": former / "demo_", "kit-2": root / "kit-2"}
    # Codex can also refuse a file that is as gardenia writes it. Writing it once more would not help.
    intact = codex.plan_repair("intact", root / "intact")
    assert intact.path is not None and intact.text is not None
    Path(intact.path).parent.mkdir(parents=True)
    Path(intact.path).write_text(intact.text, encoding="utf-8")
    directories = {**broken, "intact": root / "intact", "other": Path("/srv/other")}
    error = "\n".join(
        [
            "Error: failed to load configured marketplace snapshot(s):",
            *(f"- `{name}` at {path}: marketplace root does not contain a supported manifest" for name, path in directories.items()),
        ]
    )

    assert codex.broken_releases(error, root) == broken


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_plugin_lists_get_thirty_seconds_and_the_other_probes_keep_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    path = str(bin_dir / client)
    timeouts: list[tuple[list[str], float]] = []
    run_cmd = clients_mod.run_cmd

    def recording_run_cmd(argv: list[str], **kwargs: Any) -> Any:
        timeouts.append((argv[1:], kwargs["timeout"]))
        return run_cmd(argv, **kwargs)

    monkeypatch.setattr(clients_mod, "run_cmd", recording_run_cmd)
    ADAPTERS[client].version(path, env)
    ADAPTERS[client].inspect_plugins(path, env=env, home=home, findings=[], specs=[_builtin("agrein")])

    listed = [timeout for args, timeout in timeouts if args[:2] == ["plugin", "list"]]
    probed = [timeout for args, timeout in timeouts if args == ["--version"]]
    assert listed and set(listed) == {30.0}
    assert probed == [5.0]
    assert (clients_mod.PLUGIN_LIST_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS) == (30.0, 5.0)
