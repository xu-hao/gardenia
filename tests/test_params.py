"""Behavioral tests for generic typed plugin parameters and delegated ``agcoord.toml`` settings."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib

import pytest

from conftest import init_git_repo, make_isolated_env, make_python_shim, run_cli
from test_custom_tools import _hotgate_host

from gardenia.host import resolve_tool_snippets
from gardenia.models import GardeniaError
from gardenia.params import parse_plugin_manifest
from gardenia.repo import RepoProfile, load_repo_config, render_gardenia_toml
from gardenia.repos import is_docs_exempt_path

MANIFEST = """\
[params.command]
type = "str"
required = true

[params.level]
type = "int"
default = 1
choices = [1, 2, 3]

[params.ratio]
type = "float"
default = 1

[params.strict]
type = "bool"
default = false

[params.paths]
type = "list[str]"
default = ["src"]

[params.note]
type = "str"
"""

SNIPPET = """\
- Run `{{command}}` at level {{level}} (ratio {{ratio}}, strict={{strict}}) on {{paths}}.{{note}}
- Keep ${{ matrix.os }}, {{ level }}, and {{undeclared}} verbatim.
"""


def _plugin_env(
    tmp_path: Path,
    *,
    name: str = "hotgate",
    manifest: str | None = MANIFEST,
    snippet: str = SNIPPET,
) -> tuple[dict[str, str], Path]:
    """An isolated host with one local-directory plugin and no agent client."""

    env, home, _ = make_isolated_env(tmp_path)
    root = tmp_path / "plugins" / name
    root.mkdir(parents=True)
    (root / "AGENTS.snippet.md").write_text(snippet, encoding="utf-8")
    if manifest is not None:
        (root / "gardenia.plugin.toml").write_text(manifest, encoding="utf-8")
    config = home / ".config" / "gardenia" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'[[plugins]]\nname = "{name}"\nsource = {json.dumps(str(root))}\n', encoding="utf-8")
    return env, root


def _repo(tmp_path: Path, env: dict[str, str], profile: str | None = None) -> Path:
    repo = init_git_repo(tmp_path / "repo", env)
    if profile is not None:
        (repo / "gardenia.toml").write_text(profile, encoding="utf-8")
    return repo


def _gardenia(
    tmp_path: Path, env: dict[str, str], *args: str, expect_exit: int = 0
) -> dict:
    proc = run_cli([*args, "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == expect_exit, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def _init(tmp_path: Path, env: dict[str, str], repo: Path, *args: str, expect_exit: int = 0) -> dict:
    return _gardenia(
        tmp_path, env, "repo", "init", "--repo", str(repo), "--no-register", *args, expect_exit=expect_exit
    )


def _params(*assignments: str) -> list[str]:
    return [item for assignment in assignments for item in ("--param", assignment)]


def _block(repo: Path, name: str) -> str:
    text = (repo / "AGENTS.md").read_text(encoding="utf-8")
    return text.split(f"<!-- {name}:begin -->\n")[1].split(f"\n<!-- {name}:end -->")[0]


def _param_findings(result: dict) -> list[tuple[str, str, str]]:
    return [
        (f["scope"], f["severity"], f["component"])
        for f in result["findings"]
        if f["component"].startswith("params:")
    ]


def test_params_substitute_defaults_and_cli_values_then_persist_and_detect_drift(tmp_path: Path) -> None:
    env, _ = _plugin_env(tmp_path)
    repo = _repo(tmp_path, env)

    _init(tmp_path, env, repo, "--tool", "hotgate", "--save-config", *_params("hotgate.command=make check"))
    assert _block(repo, "hotgate") == (
        "- Run `make check` at level 1 (ratio 1.0, strict=false) on src.\n"
        "- Keep ${{ matrix.os }}, {{ level }}, and {{undeclared}} verbatim."
    )
    # Only explicit values are persisted; schema defaults stay with the plugin.
    saved = tomllib.loads((repo / "gardenia.toml").read_text(encoding="utf-8"))
    assert saved["params"] == {"hotgate": {"command": "make check"}}

    # --param merges over the profile per key, parses by declared type, and the last repeat wins.
    result = _init(
        tmp_path,
        env,
        repo,
        "--save-config",
        *_params(
            "hotgate.level=2",
            "hotgate.level=3",
            "hotgate.ratio=0.5",
            "hotgate.strict=true",
            'hotgate.paths=["a", "b.c=d"]',
            "hotgate.note= Notify {{command}}.",
        ),
    )
    assert result["warnings"] == []
    assert _block(repo, "hotgate").splitlines()[0] == (
        # Substitution is a single pass, so a value's own braces are never expanded.
        "- Run `make check` at level 3 (ratio 0.5, strict=true) on a, b.c=d. Notify {{command}}."
    )
    saved = tomllib.loads((repo / "gardenia.toml").read_text(encoding="utf-8"))["params"]["hotgate"]
    assert saved == {
        "command": "make check",
        "level": 3,
        "ratio": 0.5,
        "strict": True,
        "paths": ["a", "b.c=d"],
        "note": " Notify {{command}}.",
    }
    rendered = _gardenia(tmp_path, env, "repo", "render", "--repo", str(repo), *_params("hotgate.level=2"))
    assert rendered["profile"]["params"]["hotgate"]["level"] == 2

    check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), "--strict")
    assert check["findings"] == []
    fleet = _gardenia(tmp_path, env, "repos", "check", "--repo", str(repo))
    assert not any(f["component"] == "agents-md:hotgate" for f in fleet["repos"][0]["findings"])

    # Host-aware checks compare against the substituted text, so a params-only edit is drift.
    config = repo / "gardenia.toml"
    config.write_text(config.read_text(encoding="utf-8").replace("level = 3", "level = 2"), encoding="utf-8")
    for command in (["repos", "check"], ["check"]):
        data = json.loads(
            run_cli([*command, "--repo", str(repo), "--json"], cwd=tmp_path, env=env).stdout
        )
        findings = data["repos"][0]["findings"] if command[0] == "repos" else data["findings"]
        assert [f["severity"] for f in findings if f["component"] == "agents-md:hotgate"] == ["warning"]


VALID = '[params.hotgate]\ncommand = "make"\n'


@pytest.mark.parametrize(
    ("tables", "component", "fragment"),
    [
        (VALID + "[params.ghost]\nx = 1\n", "params:ghost", "Unknown plugin 'ghost'"),
        (VALID + "[params.ghost]\n", "params:ghost", "Unknown plugin 'ghost'"),
        # Built-ins are inactive when the explicit tools list selects only hotgate.
        (VALID + "[params.howhard]\nx = 1\n", "params:howhard", "Unknown plugin 'howhard'"),
        (VALID + 'colour = "red"\n', "params:hotgate", "Unknown parameter 'hotgate.colour'"),
        (VALID + "[params.agrein]\nx = 1\n", "params:agrein", "Unknown plugin 'agrein'"),
        ("", "params:hotgate", "Missing required parameter 'hotgate.command'"),
        (VALID + 'level = "2"\n', "params:hotgate", "'hotgate.level' must be of type int"),
        (VALID + "level = true\n", "params:hotgate", "'hotgate.level' must be of type int"),
        (VALID + "ratio = true\n", "params:hotgate", "'hotgate.ratio' must be of type float"),
        (VALID + "strict = 1\n", "params:hotgate", "'hotgate.strict' must be of type bool"),
        (VALID + "paths = [1]\n", "params:hotgate", "must be a bool, int, finite float, str, or list of str"),
        (VALID + 'paths = "src"\n', "params:hotgate", "'hotgate.paths' must be of type list[str]"),
        (VALID + "level = 9\n", "params:hotgate", "'hotgate.level' must be one of: 1, 2, 3"),
        ('[params.gardenia]\nchangelog = "no"\n', "gardenia-config", "'gardenia.changelog' must be of type bool"),
        ("[params.gardenia]\nreadme = true\n", "gardenia-config", "Unknown parameter 'gardenia.readme'"),
        ("[params]\ngardenia = 1\n", "gardenia-config", "[params.gardenia] must be a table"),
    ],
)
def test_invalid_params_are_refused_by_render_and_init_and_reported_by_check(
    tmp_path: Path, tables: str, component: str, fragment: str
) -> None:
    env, _ = _plugin_env(tmp_path)
    repo = _repo(tmp_path, env, f'tools = ["hotgate"]\n{tables}')
    # A value outside the supported types invalidates the whole profile before schemas apply.
    if "paths = [1]" in tables:
        component = "gardenia-config"

    for command in (["repo", "render"], ["repo", "init", "--no-register"]):
        error = _gardenia(tmp_path, env, *command, "--repo", str(repo), expect_exit=2)["error"]
        assert fragment in error
    assert not (repo / "AGENTS.md").exists() and not (repo / "CLAUDE.md").exists()

    check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), expect_exit=1)
    matching = [f for f in check["findings"] if f["component"] == component]
    assert [(f["scope"], f["severity"]) for f in matching] == [("repo", "error")]
    assert fragment in matching[0]["message"]


@pytest.mark.parametrize(
    ("assignment", "fragment"),
    [
        ("hotgate.level", "expected <plugin>.<key>=<value>"),
        ("level=1", "expected <plugin>.<key>=<value>"),
        ("=1", "expected <plugin>.<key>=<value>"),
        ("ghost.level=1", "Unknown plugin 'ghost'"),
        ("hotgate.colour=red", "Unknown parameter 'hotgate.colour'"),
        ("gardenia.readme=true", "Unknown parameter 'gardenia.readme'"),
        ("gardenia.changelog=False", "must be of type bool"),
        ("hotgate.level=true", "must be of type int"),
        ("hotgate.level=1.0", "must be of type int"),
        ("hotgate.level=4", "must be one of: 1, 2, 3"),
        ("hotgate.ratio=false", "must be of type float"),
        ("hotgate.ratio=nan", "must be of type float"),
        ("hotgate.paths=a,b", "must be of type list[str]"),
        ("hotgate.level=1\nratio = 2", "must be of type int"),
    ],
)
def test_invalid_param_arguments_exit_2_without_writing(tmp_path: Path, assignment: str, fragment: str) -> None:
    env, _ = _plugin_env(tmp_path)
    repo = _repo(tmp_path, env, f'tools = ["hotgate"]\n{VALID}')
    for command in (["repo", "render"], ["repo", "init", "--no-register"]):
        error = _gardenia(
            tmp_path, env, *command, "--repo", str(repo), "--param", assignment, expect_exit=2
        )["error"]
        assert fragment in error
    assert not (repo / "AGENTS.md").exists()


def test_params_for_an_unavailable_plugin_never_fail_check_or_render(tmp_path: Path) -> None:
    env, _ = _plugin_env(tmp_path)
    repo = _repo(tmp_path, env, f'tools = ["hotgate"]\n{VALID}')
    _init(tmp_path, env, repo)
    committed = (repo / "AGENTS.md").read_text(encoding="utf-8")

    # A CI-like host that cannot see the private plugin at all.
    bare_env, bare_home, _ = make_isolated_env(tmp_path / "ci")
    for broken_config in (False, True):
        if broken_config:
            (bare_home / "broken.toml").write_text("not toml [", encoding="utf-8")
            bare_env["GARDENIA_HOST_CONFIG"] = str(bare_home / "broken.toml")
        check = _gardenia(tmp_path, bare_env, "repo", "check", "--repo", str(repo), "--strict")
        assert _param_findings(check) == [("repo", "info", "params:hotgate")]
        rendered = _gardenia(tmp_path, bare_env, "repo", "render", "--repo", str(repo))
        assert [w for w in rendered["warnings"] if "[params.hotgate]" in w]

    # Without a schema, --param keeps supported literals typed and everything else as text.
    del bare_env["GARDENIA_HOST_CONFIG"]
    result = _init(
        tmp_path,
        bare_env,
        repo,
        *_params("hotgate.level=3", "hotgate.name=plain text", "hotgate.when=2026-01-01", 'hotgate.tags=["x"]'),
    )
    assert result["profile"]["params"]["hotgate"] == {
        "command": "make",
        "level": 3,
        "name": "plain text",
        "when": "2026-01-01",
        "tags": ["x"],
    }
    assert result["unresolved_tools"] == ["hotgate"]
    assert any("Could not validate [params.hotgate]" in warning for warning in result["warnings"])
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == committed


def test_plugin_without_params_keeps_placeholders_verbatim_and_accepts_none(tmp_path: Path) -> None:
    for index, manifest in enumerate((None, "", "[params]\n")):
        env, _ = _plugin_env(tmp_path / str(index), manifest=manifest)
        repo = _repo(tmp_path / str(index), env, 'tools = ["hotgate"]\n')
        _init(tmp_path, env, repo)
        assert _block(repo, "hotgate") == SNIPPET.strip()
        error = _init(tmp_path, env, repo, *_params("hotgate.level=1"), expect_exit=2)["error"]
        assert "declared parameters for 'hotgate': none" in error


def test_unusable_plugin_manifest_leaves_the_block_and_surfaces_a_host_error(tmp_path: Path) -> None:
    env, root = _plugin_env(tmp_path)
    repo = _repo(tmp_path, env, f'tools = ["hotgate"]\n{VALID}')
    _init(tmp_path, env, repo)
    committed = (repo / "AGENTS.md").read_text(encoding="utf-8")
    (root / "gardenia.plugin.toml").write_text('[params.command]\ntype = "path"\n', encoding="utf-8")

    result = _init(tmp_path, env, repo)
    assert result["unresolved_tools"] == ["hotgate"]
    assert any("needs a 'type' of" in warning for warning in result["warnings"])
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == committed
    check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo))
    assert _param_findings(check) == [("repo", "info", "params:hotgate")]

    fleet = _gardenia(tmp_path, env, "repos", "check", "--repo", str(repo), expect_exit=1)
    errors = [f for f in fleet["repos"][0]["findings"] if f["severity"] == "error"]
    assert [(f["scope"], f["component"]) for f in errors] == [("host", "hotgate")]
    assert "gardenia.plugin.toml" in errors[0]["message"]


@pytest.mark.parametrize(
    ("snippet", "assignment", "fragment"),
    [
        ("{{note}}\n", None, "is empty"),
        ("- {{note}}\n", "hotgate.note=<!-- gardenia:end -->", "stray block markers"),
    ],
)
def test_substitution_that_would_corrupt_a_block_is_refused(
    tmp_path: Path, snippet: str, assignment: str | None, fragment: str
) -> None:
    env, _ = _plugin_env(tmp_path, manifest='[params.note]\ntype = "str"\n', snippet=snippet)
    repo = _repo(tmp_path, env, 'tools = ["hotgate"]\n')
    args = _params(assignment) if assignment else []
    error = _init(tmp_path, env, repo, *args, expect_exit=2)["error"]
    assert "After substituting [params.hotgate]" in error and fragment in error
    assert not (repo / "AGENTS.md").exists()
    if assignment is None:
        check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), expect_exit=1)
        assert _param_findings(check) == [("repo", "error", "params:hotgate")]


def test_installed_builtin_plugin_schema_is_enforced_and_substituted(tmp_path: Path) -> None:
    env, _ = _plugin_env(
        tmp_path,
        name="agrein",
        manifest='[params.queue]\ntype = "str"\nrequired = true\n',
        snippet="- Take work from {{queue}}.\n",
    )
    repo = _repo(tmp_path, env)
    for command in (["repo", "render"], ["repo", "init", "--no-register"]):
        error = _gardenia(tmp_path, env, *command, "--repo", str(repo), expect_exit=2)["error"]
        assert "Missing required parameter 'agrein.queue'" in error
    check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), expect_exit=1)
    assert _param_findings(check) == [("repo", "error", "params:agrein")]

    _init(tmp_path, env, repo, "--save-config", *_params("agrein.queue=triage"))
    assert _block(repo, "agrein") == "- Take work from triage."
    _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), "--strict")


def test_manifest_comes_from_the_same_installed_root_as_the_snippet(tmp_path: Path) -> None:
    host = _hotgate_host(tmp_path, versions={"codex": "0.2.0", "claude": "0.3.0", "agy": "0.2.0"})
    for client, root in host.roots.items():
        (root / "gardenia.plugin.toml").write_text(
            f'[params.from_{client}]\ntype = "bool"\n', encoding="utf-8"
        )
    resolution = resolve_tool_snippets(("hotgate",), env=host.env)["hotgate"]
    assert (resolution.origin, sorted(resolution.params_schema or {})) == ("claude", ["from_claude"])

    # The newest root defines the plugin: without a manifest there, it declares no params.
    (host.roots["claude"] / "gardenia.plugin.toml").unlink()
    assert resolve_tool_snippets(("hotgate",), env=host.env)["hotgate"].params_schema == {}


def test_dotted_plugin_names_round_trip_through_cli_and_toml(tmp_path: Path) -> None:
    env, _ = _plugin_env(
        tmp_path, name="acme.gate", manifest='[params.mode]\ntype = "str"\n', snippet="- Mode {{mode}}.\n"
    )
    repo = _repo(tmp_path, env)
    _init(tmp_path, env, repo, "--tool", "acme.gate", "--save-config", *_params("acme.gate.mode=a.b=c"))
    assert _block(repo, "acme.gate") == "- Mode a.b=c."
    assert load_repo_config(repo)["profile"].params == {"acme.gate": {"mode": "a.b=c"}}


def test_gardenia_toml_serialization_round_trips_every_value_type(tmp_path: Path) -> None:
    profile = RepoProfile(
        gate='make "check" \U0001f331',
        tools=("acme.gate",),
        params={
            "gardenia": {"changelog": False},
            "acme.gate": {
                "text": 'quote " backslash \\ newline \n tab \t delete \x7f \U0001f331',
                "count": -3,
                "ratio": 1e300,
                "flag": True,
                "names": ["a", "é"],
                "empty": [],
            },
        },
    )
    (tmp_path / "gardenia.toml").write_text(render_gardenia_toml(profile), encoding="utf-8")
    loaded = load_repo_config(tmp_path)
    assert loaded["valid"] is True, loaded["error"]
    assert loaded["profile"] == profile


@pytest.mark.parametrize(
    ("manifest", "fragment"),
    [
        ("[params\n", "Invalid x"),
        ("extra = 1\n", "unknown key(s): extra"),
        ("params = 1\n", "'params' must be a table"),
        ("[params]\na = 1\n", "[params.a] must be a table"),
        ('[params."a.b"]\ntype = "str"\n', "parameter name 'a.b'"),
        ("[params.a]\n", "needs a 'type' of"),
        ('[params.a]\ntype = "list[int]"\n', "needs a 'type' of"),
        ('[params.a]\ntype = "str"\nhelp = "x"\n', "unknown key(s): help"),
        ('[params.a]\ntype = "str"\nrequired = 1\n', "'required' must be a bool"),
        ('[params.a]\ntype = "str"\nrequired = true\ndefault = "x"\n', "must not set 'default'"),
        ('[params.a]\ntype = "int"\ndefault = true\n', "'default' must be of type int"),
        ('[params.a]\ntype = "float"\ndefault = false\n', "'default' must be of type float"),
        ('[params.a]\ntype = "str"\nchoices = []\n', "non-empty list"),
        ('[params.a]\ntype = "int"\nchoices = [1, true]\n', "non-empty list of int"),
        ('[params.a]\ntype = "bool"\nchoices = [true]\n', "only supported for types: str, int"),
        ('[params.a]\ntype = "str"\nchoices = ["x"]\ndefault = "y"\n', "must be one of its 'choices'"),
    ],
)
def test_invalid_plugin_manifests_are_rejected(manifest: str, fragment: str) -> None:
    with pytest.raises(GardeniaError) as excinfo:
        parse_plugin_manifest(manifest, "x")
    assert excinfo.value.exit_code == 2
    assert fragment in excinfo.value.message


def test_gardenia_params_shape_the_managed_block_and_docs_exemption(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = _repo(tmp_path, env, '[params.gardenia]\nchangelog = false\n')
    no_changelog = _gardenia(tmp_path, env, "repo", "render", "--repo", str(repo))["managed_block"]
    assert "CHANGELOG.md" not in no_changelog
    assert "add canonical docs for user-facing changes." in no_changelog
    assert "Docs-only changes (every path `README.md`, `AGENTS.md`," in no_changelog

    neither = _gardenia(
        tmp_path, env, "repo", "render", "--repo", str(repo), *_params("gardenia.docs_exemption=false")
    )["managed_block"]
    assert "CHANGELOG.md" not in neither and "Docs-only" not in neither

    restored = _gardenia(
        tmp_path, env, "repo", "render", "--repo", str(repo), *_params("gardenia.changelog=true")
    )["managed_block"]
    assert "plus a `CHANGELOG.md` entry" in restored

    assert is_docs_exempt_path("CHANGELOG.md") is True
    assert is_docs_exempt_path("CHANGELOG.md", changelog=False) is False
    assert is_docs_exempt_path("README.md", changelog=False) is True
    assert is_docs_exempt_path("README.md", docs_exemption=False) is False
    assert is_docs_exempt_path("src/module.py") is False


@pytest.mark.parametrize(
    "line", ["cpu = 4", "memory_gb = 4", "tmpfs_gb = 1", "no_overflow = true", "docs_exemption = false"]
)
def test_removed_profile_keys_are_rejected_with_their_replacements(tmp_path: Path, line: str) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = _repo(tmp_path, env, f"{line}\n")
    error = _gardenia(tmp_path, env, "repo", "render", "--repo", str(repo), expect_exit=2)["error"]
    assert f"Unknown key(s)" in error and line.split()[0] in error
    assert "[params.<plugin>]" in error and "agcoord.toml" in error


@pytest.mark.parametrize(
    "flags",
    [["--cpu", "2"], ["--memory-gb", "2"], ["--tmpfs-gb", "1"], ["--no-overflow"], ["--allow-overflow"],
     ["--no-docs-exemption"], ["--docs-only-exemption"]],
)
def test_removed_cli_flags_are_refused(tmp_path: Path, flags: list[str]) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    proc = run_cli(["repo", "render", *flags], cwd=tmp_path, env=env)
    assert proc.returncode == 2
    assert "unrecognized arguments" in proc.stderr


@pytest.mark.parametrize(
    ("content", "valid"),
    [
        # agc owns this file's keys: only TOML syntax is validated here.
        (b'anything = { goes = [1] }\n[gate.resources]\ncpu = "not checked"\n', True),
        (b"[gate\n", False),
        (b"gate = \"\xff\"\n", False),
    ],
)
def test_repo_check_validates_only_agcoord_toml_syntax(tmp_path: Path, content: bytes, valid: bool) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = _repo(tmp_path, env)
    _init(tmp_path, env, repo)
    (repo / "agcoord.toml").write_bytes(content)

    check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), expect_exit=0 if valid else 1)
    assert check["repo"]["tracked"]["agcoord_toml"]["valid"] is valid
    assert [(f["scope"], f["severity"]) for f in check["findings"] if f["component"] == "agcoord-toml"] == (
        [] if valid else [("repo", "error")]
    )


def test_undecodable_host_plugin_state_never_crashes_check_or_render(tmp_path: Path) -> None:
    env, _ = _plugin_env(tmp_path)
    repo = _repo(tmp_path, env, f'tools = ["hotgate"]\n{VALID}')
    _init(tmp_path, env, repo)
    # Codex's plugin list is not UTF-8 text, so its plugins are unreadable: that must not crash check or render.
    make_python_shim(tmp_path / "bin", "codex", """
        import sys
        sys.stdout.buffer.write(bytes([255, 254]) + b" not utf-8")
    """)

    check = _gardenia(tmp_path, env, "repo", "check", "--repo", str(repo), "--strict")
    # The plugin's local snippet and manifest still validate its params, so no params finding is reported.
    assert _param_findings(check) == []
    _gardenia(tmp_path, env, "repo", "render", "--repo", str(repo))
