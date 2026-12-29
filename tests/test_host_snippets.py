"""Hermetic tests for host-scoped standing rule snippets in each client's user-level instruction file."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import stat
import sys

from conftest import make_python_shim, remove_shim
import pytest
from test_custom_tools import (
    BEGIN,
    END,
    HOTGATE_CONFIG,
    SNIPPET,
    HotgateHost,
    _cli_json,
    _hotgate_host,
    _tool_repo,
    _write_config,
)

from gardenia.host import check_host, load_host_config, setup_host
from gardenia.models import GardeniaError
from gardenia.repo import check_repo, init_repo

CONFIG = HOTGATE_CONFIG + "host_snippet = true\n"
BLOCK = f"{BEGIN}\n{SNIPPET}\n{END}\n"
MANIFEST = '[params.profile]\ntype = "str"\ndefault = "standard"\nchoices = ["standard", "strict"]\n'


def _only(client: str) -> str:
    """The config with one client, so that setup has nothing to install on the others."""

    return CONFIG.replace('["codex", "claude", "agy"]', f'["{client}"]')


def _files(host: HotgateHost) -> dict[str, Path]:
    return {
        "codex": host.home / ".codex" / "AGENTS.md",
        "claude": host.home / ".claude" / "CLAUDE.md",
        "agy": host.roots["agy"] / "rules" / "AGENTS.md",
    }


def _host(tmp_path: Path, config: str = CONFIG, **kwargs) -> HotgateHost:
    return _hotgate_host(tmp_path, config=config, **kwargs)


def _setup(host: HotgateHost, **kwargs) -> dict:
    return setup_host(env=host.env, platform="linux", **kwargs)


def _snippet_actions(result: dict) -> list[dict]:
    return [action for action in result["actions"] if action["component"].startswith("host-snippet")]


def _snippet_findings(host: HotgateHost, **kwargs) -> dict[str, dict]:
    result = check_host(env=host.env, platform="linux", **kwargs)
    return {
        item["component"].split(":")[1]: item
        for item in result["findings"]
        if item["component"].startswith("host-snippet:")
    }


def _files_claude(host: HotgateHost) -> Path:
    return host.home / ".claude" / "CLAUDE.md"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_config_defaults_and_values(tmp_path: Path) -> None:
    host = _host(tmp_path, config=HOTGATE_CONFIG)
    plugin = load_host_config(host.env).plugin("hotgate")
    assert plugin is not None and (plugin.host_snippet, dict(plugin.params)) == (False, {})

    _write_config(host.env, CONFIG + '[plugins.params]\nprofile = "strict"\n')
    plugin = load_host_config(host.env).plugin("hotgate")
    assert plugin is not None and (plugin.host_snippet, dict(plugin.params)) == (True, {"profile": "strict"})


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('host_snippet = "yes"\n', "'host_snippet' for plugin 'hotgate' must be a boolean"),
        ("host_snippet = 1\n", "must be a boolean"),
        ("params = 3\n", "[params.hotgate] must be a table"),
        ("params = { p = { nested = 1 } }\n", "must be a bool, int, finite float, str, or list of str"),
        ('params = { "a.b" = 1 }\n', "invalid parameter name"),
        ("host_snippets = true\n", "unknown key(s)"),
    ],
)
def test_config_rejects_bad_values_with_exit_2(tmp_path: Path, extra: str, message: str) -> None:
    host = _host(tmp_path, config=HOTGATE_CONFIG + extra)
    with pytest.raises(GardeniaError) as error:
        load_host_config(host.env)
    assert error.value.exit_code == 2 and message in error.value.message
    for command in ("check", "setup"):
        assert message in _cli_json(["host", command], cwd=tmp_path, env=host.env, expect_exit=2)["error"]


# ---------------------------------------------------------------------------
# Setup and check
# ---------------------------------------------------------------------------


def test_setup_creates_files_check_passes_and_rerun_changes_nothing(tmp_path: Path) -> None:
    host = _host(tmp_path)
    assert {name: item["severity"] for name, item in _snippet_findings(host).items()} == dict.fromkeys(
        ("codex", "claude", "agy"), "error"
    )

    preview = _setup(host, dry_run=True)
    assert [action["status"] for action in _snippet_actions(preview)] == ["planned"] * 3
    assert not any(path.exists() for path in _files(host).values())

    result = _setup(host)
    assert result["ok"]
    assert [action["status"] for action in _snippet_actions(result)] == ["executed"] * 3
    for path in _files(host).values():
        assert path.read_text(encoding="utf-8") == BLOCK

    checked = check_host(env=host.env, platform="linux")
    assert not _snippet_findings(host)
    assert {(item["client"], item["status"]) for item in checked["host"]["host_snippets"]} == {
        ("codex", "ok"), ("claude", "ok"), ("agy", "ok")
    }

    before = {path: path.stat().st_mtime_ns for path in _files(host).values()}
    again = _setup(host)
    assert [action["status"] for action in _snippet_actions(again)] == ["skipped"] * 3
    assert {path: path.stat().st_mtime_ns for path in before} == before


def test_setup_preserves_prose_line_ends_mode_and_symlinks(tmp_path: Path) -> None:
    host = _host(tmp_path)
    files = _files(host)
    files["codex"].parent.mkdir(parents=True, exist_ok=True)
    files["codex"].write_bytes(b"# Mine\r\n\r\nKeep this.\r\n")
    files["codex"].chmod(0o600)
    dotfile = tmp_path / "dotfiles" / "claude.md"
    dotfile.parent.mkdir()
    dotfile.write_text("No trailing newline", encoding="utf-8")
    files["claude"].parent.mkdir(parents=True)
    files["claude"].symlink_to(dotfile)

    assert _setup(host)["ok"]

    assert files["codex"].read_bytes() == b"# Mine\r\n\r\nKeep this.\r\n\r\n" + BLOCK.replace("\n", "\r\n").encode()
    if sys.platform != "win32":
        assert stat.S_IMODE(files["codex"].stat().st_mode) == 0o600
    assert files["claude"].is_symlink()
    assert dotfile.read_text(encoding="utf-8") == f"No trailing newline\n\n{BLOCK}"


def test_setup_follows_client_home_variables(tmp_path: Path) -> None:
    host = _host(tmp_path, config=_only("claude"), installed=("claude",))
    host.env["CLAUDE_CONFIG_DIR"] = str(tmp_path / "claude-home")
    assert _setup(host)["ok"]
    assert (tmp_path / "claude-home" / "CLAUDE.md").read_text(encoding="utf-8") == BLOCK
    assert not (host.home / ".claude" / "CLAUDE.md").exists()


def test_setup_follows_codex_home(tmp_path: Path) -> None:
    host = _host(tmp_path, config=_only("codex"), installed=("codex",))
    codex_home = tmp_path / "codex-home"
    shutil.copytree(host.home / ".codex", codex_home)
    host.env["CODEX_HOME"] = str(codex_home)
    assert _setup(host)["ok"]
    assert (codex_home / "AGENTS.md").read_text(encoding="utf-8") == BLOCK
    assert not (host.home / ".codex" / "AGENTS.md").exists()


def test_drift_is_reported_and_only_the_block_is_refreshed(tmp_path: Path) -> None:
    host = _host(tmp_path)
    assert _setup(host)["ok"]
    path = _files(host)["claude"]
    path.write_text(f"before\n\n{BEGIN}\n- old\n{END}\n\nafter\n", encoding="utf-8")

    finding = _snippet_findings(host)["claude"]
    assert (finding["scope"], finding["severity"], finding["remediation"]) == ("host", "warning", "gardenia host setup")
    assert "drifted" in finding["message"]

    assert _setup(host)["ok"]
    assert path.read_text(encoding="utf-8") == f"before\n\n{BLOCK}\nafter\n"


@pytest.mark.parametrize("text", [f"{BEGIN}\nunclosed\n", f"{END}\n{BEGIN}\n", f"{BLOCK}{BLOCK}"])
def test_malformed_markers_are_reported_and_left_alone(tmp_path: Path, text: str) -> None:
    host = _host(tmp_path, config=_only("claude"), installed=("claude",))
    path = _files_claude(host)
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")

    finding = _snippet_findings(host)["claude"]
    assert finding["severity"] == "error" and "malformed" in finding["message"]

    result = _setup(host)
    assert not result["ok"]
    assert [action["status"] for action in _snippet_actions(result)] == ["failed"]
    assert path.read_text(encoding="utf-8") == text


def test_params_are_substituted(tmp_path: Path) -> None:
    host = _host(tmp_path, snippet="- Profile {{profile}}; keep {{other}}.\n")
    for root in host.roots.values():
        (root / "gardenia.plugin.toml").write_text(MANIFEST, encoding="utf-8")

    assert _setup(host)["ok"]
    assert "- Profile standard; keep {{other}}." in _files(host)["codex"].read_text(encoding="utf-8")

    _write_config(host.env, CONFIG + '[plugins.params]\nprofile = "strict"\n')
    assert "drifted" in _snippet_findings(host)["codex"]["message"]
    assert _setup(host)["ok"]
    for path in _files(host).values():
        assert "- Profile strict; keep {{other}}." in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("params", "manifest", "message"),
    [
        ('profile = "loose"', MANIFEST, "must be one of"),
        ("profile = 1", MANIFEST, "must be of type str"),
        ('nope = "x"', MANIFEST, "Unknown parameter 'hotgate.nope'"),
        ('nope = "x"', None, "Unknown parameter 'hotgate.nope'"),
    ],
)
def test_params_the_installed_plugin_rejects(tmp_path: Path, params: str, manifest: str | None, message: str) -> None:
    host = _host(tmp_path, config=CONFIG + f"[plugins.params]\n{params}\n")
    if manifest is not None:
        for root in host.roots.values():
            (root / "gardenia.plugin.toml").write_text(manifest, encoding="utf-8")

    finding = _snippet_findings(host)["claude"]
    assert finding["severity"] == "error" and message in finding["message"]

    for dry_run in (True, False):
        with pytest.raises(GardeniaError) as error:
            _setup(host, dry_run=dry_run)
        assert error.value.exit_code == 2 and message in error.value.message
    assert not any(path.exists() for path in _files(host).values())


def test_a_plugin_without_a_snippet_fails_setup(tmp_path: Path) -> None:
    host = _host(tmp_path, snippet=None)
    assert "ships no AGENTS.snippet.md" in _snippet_findings(host)["codex"]["message"]
    result = _setup(host)
    assert not result["ok"]
    assert not any(path.exists() for path in _files(host).values())


def test_only_listed_clients_get_the_block(tmp_path: Path) -> None:
    host = _host(tmp_path, config=_only("claude"))
    assert _setup(host)["ok"]
    assert [name for name, path in _files(host).items() if path.exists()] == ["claude"]


# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------


def test_disabling_removes_only_that_block(tmp_path: Path) -> None:
    host = _host(tmp_path)
    files = _files(host)
    other = "<!-- unknown:begin -->\n- theirs\n<!-- unknown:end -->\n<!-- agcoord:begin -->\n- mine\n<!-- agcoord:end -->\n"
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# Mine\n\n{other}", encoding="utf-8")
    assert _setup(host)["ok"]

    _write_config(host.env, HOTGATE_CONFIG + "host_snippet = false\n")
    findings = _snippet_findings(host)
    assert set(findings) == {"codex", "claude", "agy"}
    assert all(item["severity"] == "warning" for item in findings.values())

    assert _setup(host)["ok"]
    for path in files.values():
        assert path.read_text(encoding="utf-8") == f"# Mine\n\n{other}"
    assert not _snippet_findings(host)


def test_dropping_a_client_removes_its_block(tmp_path: Path) -> None:
    host = _host(tmp_path)
    assert _setup(host)["ok"]
    _write_config(host.env, _only("claude"))
    assert set(_snippet_findings(host)) == {"codex", "agy"}
    assert _setup(host)["ok"]
    assert {name: BEGIN in path.read_text(encoding="utf-8") for name, path in _files(host).items()} == {
        "codex": False, "claude": True, "agy": False
    }


def test_a_file_two_clients_share_keeps_the_block_one_of_them_wants(tmp_path: Path) -> None:
    host = _host(tmp_path, config=_only("codex"))
    files = _files(host)
    files["claude"].parent.mkdir(parents=True)
    files["claude"].symlink_to(files["codex"])

    for clients in (None, ["claude"]):
        assert _setup(host)["ok"]
        assert _setup(host, clients=clients)["ok"]
        assert files["codex"].read_text(encoding="utf-8") == BLOCK
    assert not _snippet_findings(host)


# ---------------------------------------------------------------------------
# Antigravity reinstall
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ships_rules", [False, True])
def test_block_is_written_after_an_antigravity_reinstall(tmp_path: Path, ships_rules: bool) -> None:
    config = CONFIG.replace("git@github.com:example-owner/hotgate.git", "example-owner/hotgate")
    # A CLI newer than the plugin makes setup reinstall the plugin.
    host = _host(tmp_path, config=config, installed=("agy",), cli_version="0.3.0")
    root, path = host.roots["agy"], _files(host)["agy"]
    path.parent.mkdir()
    path.write_text(f"- added by hand\n\n{BEGIN}\n- old\n{END}\n", encoding="utf-8")

    # As agy does, the fake replaces the whole plugin directory.
    real_agy_script = host.bin_dir / ("agy.py" if (host.bin_dir / "agy.py").exists() else "agy")
    saved_agy = host.bin_dir / "agy-list.py"
    real_agy_script.rename(saved_agy)
    remove_shim(host.bin_dir, "agy")
    shipped = "- shipped rule\n" if ships_rules else ""
    make_python_shim(
        host.bin_dir,
        "agy",
        f"""
        import shutil, subprocess, sys
        from pathlib import Path
        root = Path({str(root)!r})
        if sys.argv[1:3] == ["plugin", "uninstall"]:
            shutil.rmtree(root)
        elif sys.argv[1:3] == ["plugin", "install"]:
            root.mkdir()
            (root / "AGENTS.snippet.md").write_text({SNIPPET!r})
            if {ships_rules}:
                (root / "rules").mkdir()
                (root / "rules" / "AGENTS.md").write_text({shipped!r})
        else:
            sys.exit(subprocess.call([sys.executable, {str(saved_agy)!r}, *sys.argv[1:]]))
        """,
    )

    result = _setup(host)

    assert result["ok"], result["actions"]
    kept = shipped if ships_rules else "- added by hand\n"
    assert path.read_text(encoding="utf-8") == f"{kept}\n{BLOCK}"


# ---------------------------------------------------------------------------
# Repository boundary
# ---------------------------------------------------------------------------


def test_repository_files_are_never_stamped(tmp_path: Path) -> None:
    host = _host(tmp_path)
    repo = _tool_repo(tmp_path, host.env)
    (repo / "gardenia.toml").write_text("tools = []\n", encoding="utf-8")

    init_repo(repo_path=repo, env=host.env)
    assert _setup(host)["ok"]

    assert "hotgate" not in (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert (repo / "gardenia.toml").read_text(encoding="utf-8") == "tools = []\n"
    assert not [item for item in check_repo(repo, env=host.env)["findings"] if "hotgate" in json.dumps(item)]


def test_a_global_file_that_leads_into_a_repository_is_refused(tmp_path: Path) -> None:
    host = _host(tmp_path, config=_only("claude"), installed=("claude",))
    repo = _tool_repo(tmp_path, host.env)
    tracked = repo / "AGENTS.md"
    tracked.write_text("# Project\n", encoding="utf-8")
    path = _files_claude(host)
    path.parent.mkdir(parents=True)
    path.symlink_to(tracked)

    assert "never changes" in _snippet_findings(host)["claude"]["message"]
    assert not _setup(host)["ok"]
    assert tracked.read_text(encoding="utf-8") == "# Project\n"
