"""Exercise onboarding through the CLI with isolated Git and workstation state."""

import json
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest

from conftest import (
    codex_listing_path,
    init_git_repo,
    install_healthy_host_shims,
    make_isolated_env,
    make_python_shim,
    run_cli,
)
from gardenia import __version__


def call(cwd, env, *args):
    proc = run_cli(list(args), cwd=cwd, env=env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    return proc.stdout


def test_bare_overview(tmp_path):
    env, _, _ = make_isolated_env(tmp_path)
    overview = call(tmp_path, env)
    for command in ("init", "check", "host", "repo", "repos", "--help"):
        assert f"gardenia {command}" in overview
    assert "agr tui" in overview and "agc tui" in overview


@pytest.mark.parametrize(("filename", "contents", "gate"), [
    ("scripts/check", "", "bash scripts/check"), ("pyproject.toml", "", "pytest"),
    ("pytest.ini", "", "pytest"), ("setup.py", "", "pytest"),
    ("Cargo.toml", "", "cargo test"), ("package.json", "{}", "npm test"),
    ("go.mod", "", "go test ./..."), ("Makefile", "test:\ncheck:\n", "make check"),
    ("Makefile", "test: build\n", "make test"), ("Makefile", "all:\n", "bash scripts/check"),
])
def test_fresh_repo_ready_for_strict_check(tmp_path, filename, contents, gate):
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    repo = init_git_repo(tmp_path / "repo", env)
    path = repo / filename
    path.parent.mkdir(exist_ok=True)
    path.write_text(contents)

    res = json.loads(call(repo, env, "init", "--json"))
    assert res["format"] == "gardenia-init-v1" and res["version"] == __version__
    assert res["ok"] and not res["dry_run"] and res["warnings"] == []
    assert res["host"]["ok"] and res["repo"]["ok"]
    profile = tomllib.loads((repo / "gardenia.toml").read_text())
    expected_gate = (
        "powershell -NoProfile -File scripts/check.ps1"
        if sys.platform == "win32" and (filename, gate) == ("Makefile", "bash scripts/check")
        else gate
    )
    assert profile["gate"] == expected_gate
    assert profile["params"]["gardenia"]["changelog"] is False
    config = tomllib.loads((home / ".config/agroute/config.toml").read_text())
    for agent in ("codex", "claude", "agy"):
        assert config["agents"][agent] == dict(host_reserve_pct=5, host_reserve_credit_usd=20,
                                               min_remaining_credit_usd=5)
    check = json.loads(call(repo, env, "check", "--strict", "--json"))
    assert check["ok"]
    assert all(f["severity"] == "info" for f in check["findings"])


@pytest.mark.parametrize("with_agcoord", [False, True])
def test_non_linux_default_tools(tmp_path, with_agcoord):
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    # Exercise the public entry point in a child with a simulated non-Linux platform.
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    proc = subprocess.run([sys.executable, "-c",
                           "from gardenia.cli import main; import sys; sys.platform='darwin'; sys.exit(main())",
                           "init", "--skip-host", "--json", *(["--with-agcoord"] if with_agcoord else [])],
                          cwd=repo, env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["repo"]["profile"]["tools"] == [
        "agrein", "agroute", *(["agcoord"] if with_agcoord else [])]


@pytest.mark.parametrize("location", ["AGROUTE_USER_CONFIG", "XDG_CONFIG_HOME", "HOME"])
def test_host_only_preserves_existing_config(tmp_path, location):
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    if location == "AGROUTE_USER_CONFIG":
        path = tmp_path / "custom.toml"
        env[location] = str(path)
    elif location == "XDG_CONFIG_HOME":
        env[location] = str(tmp_path / "xdg")
        path = Path(env[location]) / "agroute/config.toml"
    else:
        del env["XDG_CONFIG_HOME"]
        if sys.platform == "win32":
            env.pop("APPDATA", None)
            path = home / "AppData/Roaming/agroute/config.toml"
        else:
            path = home / ".config/agroute/config.toml"
    path.parent.mkdir(exist_ok=True, parents=True)
    original = "[agents.codex]\nhost_reserve_pct = 42\n"
    path.write_text(original)
    res = json.loads(call(tmp_path, env, "init", "--json"))
    assert res["repo"] is None and res["host"]["ok"]
    assert path.read_text() == original
    assert "inside a Git repository" in call(tmp_path, env, "init")


def test_preview_skip_host_and_save_opt_out(tmp_path):
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    repo = init_git_repo(tmp_path / "repo", env)
    res = json.loads(call(repo, env, "init", "--dry-run", "--json"))
    assert res["dry_run"] and res["host"]["actions"] and res["repo"]["actions"]
    assert not (home / ".config").exists()
    assert not (repo / "AGENTS.md").exists()
    res = json.loads(call(repo, env, "init", "--skip-host", "--no-save-config", "--json"))
    assert res["host"] is None and res["repo"]["ok"]
    assert not (home / ".config/agroute").exists()
    assert (repo / "AGENTS.md").is_file() and not (repo / "gardenia.toml").exists()


def test_existing_profile_and_overrides(tmp_path):
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    profile = '[tool.gardenia]\ngate="custom check"\ntools=["agroute"]\n[tool.gardenia.params.gardenia]\nchangelog=true\n'
    (repo / "pyproject.toml").write_text(profile)
    summary = call(repo, env, "init", "--skip-host")
    assert "agroute (includes howhard)" in summary and "Next steps:" in summary.splitlines()[-1]
    assert not (repo / "gardenia.toml").exists()
    assert (repo / "pyproject.toml").read_text() == profile
    res = json.loads(call(repo, env, "init", "--skip-host", "--save-config", "--gate", "custom test", "--json"))
    assert res["repo"]["profile"]["gate"] == "custom test"
    assert res["repo"]["profile"]["tools"] == ["agroute"]
    assert res["repo"]["profile"]["params"]["gardenia"]["changelog"] is True
    assert (repo / "gardenia.toml").is_file()


@pytest.mark.parametrize("case", ["linked", "non-git", "markers", "param", "config", "broker", "tools", "reserves", "nested", "stealth", "host-config"])
def test_precondition_failure_leaves_both_scopes_untouched(tmp_path, case):
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    repo = init_git_repo(tmp_path / "repo", env)
    args = []
    if case == "linked":
        linked = tmp_path / "linked"
        subprocess.run(["git", "worktree", "add", str(linked)], cwd=repo, env=env, check=True)
        repo = linked
    elif case == "non-git":
        args = ["--repo", str(tmp_path)]
    elif case == "markers":
        (repo / "AGENTS.md").write_text("<!-- agrein:begin -->\n")
    elif case == "nested":
        (repo / "AGENTS.md").write_text("<!-- gardenia:begin -->\n<!-- agrein:begin -->\n"
                                        "rules\n<!-- agrein:end -->\n<!-- gardenia:end -->")
    elif case == "stealth":
        args = ["--stealth"]
        (repo / "AGENTS.md").write_text("<!-- gardenia:end -->")
    elif case == "host-config":
        config = home / ".config/agroute/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("invalid = [")
    elif case == "config":
        (repo / "gardenia.toml").write_text("gate = [")
    elif case == "param":
        args = ["--param", "gardenia.changelog=maybe"]
    elif case == "broker":
        args = ["--broker", "user", "--with-agcoord"]
    elif case == "tools":
        args = ["--tool", "extra", "--no-tools"]
    else:
        args = ["--reserve-pct", "101"]
    def snapshot(root):
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    before = snapshot(repo), snapshot(home)
    proc = run_cli(["init", *args, "--json"], env=env, cwd=repo)
    assert proc.returncode == 2, proc.stderr + proc.stdout
    assert json.loads(proc.stdout)["ok"] is False
    assert before == (snapshot(repo), snapshot(home))


def test_host_install_supplies_custom_snippet_for_repo(tmp_path):
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    repo = init_git_repo(tmp_path / "repo", env)
    config = tmp_path / "plugins.toml"
    config.write_text('[[plugins]]\nname="sample"\nsource="https://github.com/example/sample.git"\nclients=["codex"]\n')
    env["GARDENIA_HOST_CONFIG"] = str(config)
    root = home / ".codex/plugins/cache/sample/sample/1.0.0"
    listing = codex_listing_path(home)
    make_python_shim(bin_dir, "codex", f"""
        import json
        import sys
        from pathlib import Path
        listing = Path({str(listing)!r})
        if sys.argv[1:4] == ["plugin", "list", "--json"]:
            print(listing.read_text(encoding="utf-8"))
            sys.exit(0)
        if sys.argv[1:] == ["plugin", "add", "sample@sample"]:
            root = Path({str(root)!r})
            root.mkdir(parents=True)
            payload = json.loads(listing.read_text(encoding="utf-8"))
            payload["installed"].append(
                {{"pluginId": "sample@sample", "name": "sample", "marketplaceName": "sample", "version": "1.0.0", "installed": True, "enabled": True}}
            )
            listing.write_text(json.dumps(payload), encoding="utf-8")
            (root / "plugin.json").write_text('{{"name":"sample","version":"1.0.0"}}')
            (root / "AGENTS.snippet.md").write_text("Run the sample checker.")
    """)
    args = ["init", "--tool", "sample", "--clients", "codex", "--json"]
    preview = json.loads(call(repo, env, *args, "--dry-run"))
    assert preview["repo"]["unresolved_tools"] == ["sample"]
    res = json.loads(call(repo, env, *args))
    assert not res["repo"]["unresolved_tools"] and not res["warnings"]
    assert "Run the sample checker." in (repo / "AGENTS.md").read_text()


@pytest.mark.parametrize(("flags", "expected"), [
    (["--no-default-reserves"], None),
    (["--reserve-pct", "12"], {"host_reserve_pct": 12}),
])
def test_explicit_reserve_choices(tmp_path, flags, expected):
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)
    call(tmp_path, env, "init", *flags)
    path = home / ".config/agroute/config.toml"
    if expected is None:
        assert not path.exists()
    else:
        assert tomllib.loads(path.read_text())["agents"]["agy"] == expected


def test_stealth_profile_survives_second_init(tmp_path):
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    args = ["init", "--skip-host", "--json"]
    first = json.loads(call(repo, env, *args, "--stealth", "--gate", "custom", "--no-tools",
                            "--param", "gardenia.changelog=true"))
    again = json.loads(call(repo, env, *args))
    assert first["repo"]["profile"] == again["repo"]["profile"]
    assert again["repo"]["profile"]["params"]["gardenia"]["changelog"] is True
    assert not (repo / "gardenia.toml").exists() and not (repo / "AGENTS.md").exists()


def test_failed_host_install_stops_repo_execution(tmp_path):
    env, _, bin_dir = make_isolated_env(tmp_path)
    make_python_shim(bin_dir, "uv", "raise SystemExit(1)")
    repo = init_git_repo(tmp_path / "repo", env)
    proc = run_cli(["init", "--json"], cwd=repo, env=env)
    assert proc.returncode == 1
    result = json.loads(proc.stdout)
    assert not result["ok"] and not result["host"]["ok"] and result["repo"] is None
    assert not (repo / "AGENTS.md").exists() and not (repo / "gardenia.toml").exists()


@pytest.mark.parametrize(
    ("filename", "expected_gate"),
    [
        ("scripts/check.ps1", "powershell -NoProfile -File scripts/check.ps1"),
        ("scripts/check.cmd", r"scripts\check.cmd"),
        ("scripts/check.py", "python scripts/check.py"),
        ("pyproject.toml", "pytest"),
    ],
)
def test_windows_init_defaults_and_gate_detection(
    tmp_path, monkeypatch, capsys, filename, expected_gate
):
    from gardenia import cli as cli_mod
    from gardenia import repo as repo_mod

    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    target = repo / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("", encoding="utf-8")

    real_detect = repo_mod.detect_default_gate
    real_init_repo = repo_mod.init_repo
    monkeypatch.setattr(cli_mod, "detect_default_gate", lambda root: real_detect(root, platform="win32"))
    monkeypatch.setattr(cli_mod, "init_repo", lambda **kw: real_init_repo(**kw, platform="win32"))
    for key, val in env.items():
        monkeypatch.setenv(key, val)

    rc = cli_mod.main(["init", "--repo", str(repo), "--skip-host", "--no-register", "--json"])
    out = capsys.readouterr().out
    assert rc == 0, out
    res = json.loads(out)
    assert res["repo"]["profile"]["gate"] == expected_gate
    assert res["repo"]["profile"]["tools"] == ["agrein", "agroute"]
    saved = tomllib.loads((repo / "gardenia.toml").read_text(encoding="utf-8"))
    assert saved["gate"] == expected_gate
    assert saved["tools"] == ["agrein", "agroute"]

