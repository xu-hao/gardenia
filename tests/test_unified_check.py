"""Hermetic behavioral tests for unified ``gardenia check``, CLI metadata, and artwork/dogfood contracts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from conftest import (
    init_git_repo,
    install_healthy_host_shims,
    install_installer_shim,
    make_isolated_env,
    run_cli,
)
from gardenia import __version__
from gardenia.host import HostInventory, verify_builtin_blocks
from gardenia.repo import check_repo


def test_cli_version(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    proc = run_cli(["--version"], cwd=tmp_path, env=env)
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"gardenia {__version__}"


def test_unified_check_tags_host_and_repo_scopes_explicitly(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(
        bin_dir,
        home,
        agy_plugins=[
            {"name": "agrein", "enabled": True, "version": "0.9.0"},
            {"name": "agcoord", "enabled": True, "version": "0.9.1"},  # drift warning
            {"name": "howhard", "enabled": True, "version": "7.3.3"},
            {"name": "agroute", "enabled": True, "version": "0.18.1"},
            {"name": "portula", "enabled": True, "version": "0.4.0"},
        ],
    )
    repo = init_git_repo(tmp_path / "repo", env)  # missing AGENTS.md -> repo error

    extra = ["--with-agcoord"] if sys.platform == "win32" else []
    proc = run_cli(["check", "--repo", str(repo), *extra, "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["format"] == "gardenia-check-v1"
    assert data["ok"] is False
    assert data["host"] is not None
    assert data["host"]["clis"]["portula"]["status"] == "ok"
    assert "agrein" not in data["host"]["clis"]
    assert data["repo"] is not None
    assert "agrein_toml" not in data["repo"]["tracked"]
    assert "agrein_store" not in data["repo"]["local_state"]

    host_findings = [f for f in data["findings"] if f["scope"] == "host"]
    repo_findings = [f for f in data["findings"] if f["scope"] == "repo"]
    assert any(f["component"] == "agy:agcoord" and f["severity"] == "warning" for f in host_findings)
    assert any(f["component"] == "agents-md" and f["severity"] == "error" for f in repo_findings)
    for finding in data["findings"]:
        assert set(finding.keys()) == {"scope", "severity", "component", "message", "remediation"}


def test_unified_check_reports_agrein_leftovers_of_both_scopes_without_removing_any(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_installer_shim(bin_dir, "uv", tools={"agrein": "0.8.0"})
    install_healthy_host_shims(bin_dir, home, agrein_ver="0.8.0", agrein_cli_ver="0.8.0")
    repo = init_git_repo(tmp_path / "repo", env)
    init = run_cli(["repo", "init", "--repo", str(repo), "--save-config", "--no-register"], cwd=tmp_path, env=env)
    assert init.returncode == 0, init.stdout + init.stderr
    (repo / "agrein.toml").write_text("[policy]\n", encoding="utf-8")
    store_dir = repo / ".git" / "agrein"
    store_dir.mkdir()
    (store_dir / "topology.sqlite3").write_bytes(b"SQLite format 3\x00")

    proc = run_cli(["check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)

    # Leftovers are warnings, so the check passes; --strict is the switch that fails on them.
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert sorted((f["scope"], f["severity"], f["component"]) for f in data["findings"]) == [
        ("host", "warning", "agrein"),
        ("repo", "warning", "agrein-store"),
        ("repo", "warning", "agrein-toml"),
    ]
    assert run_cli(["check", "--repo", str(repo), "--strict", "--json"], cwd=tmp_path, env=env).returncode == 1
    assert shutil.which("agrein", path=env["PATH"]) is not None
    assert (repo / "agrein.toml").is_file()
    assert (store_dir / "topology.sqlite3").is_file()


def test_unified_check_outside_git_repo_skips_repo_cleanly(tmp_path: Path) -> None:
    env, home, bin_dir = make_isolated_env(tmp_path)
    install_healthy_host_shims(bin_dir, home)

    non_git = tmp_path / "not-a-repo"
    non_git.mkdir()
    proc = run_cli(["check", "--strict", "--json"], cwd=non_git, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["repo"] is None
    assert data["findings"] == []

    # Explicitly passing a non-Git --repo refuses with exit 2.
    bad = run_cli(["check", "--repo", str(non_git), "--json"], cwd=non_git, env=env)
    assert bad.returncode == 2


def test_gardenia_svg_monochrome_and_provenance_checksum() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    svg_path = repo_root / "docs" / "assets" / "gardenia.svg"
    readme_path = repo_root / "docs" / "assets" / "README.md"
    svg_text = svg_path.read_text(encoding="utf-8")

    assert 'viewBox="0 0 512 512"' in svg_text
    assert "<text" not in svg_text
    assert "gradient" not in svg_text.lower()
    colors = set(re.findall(r"#[0-9a-fA-F]{3,8}", svg_text))
    assert colors == {"#000000", "#ffffff"}

    svg_bytes = svg_path.read_bytes()
    if sys.platform == "win32":
        svg_bytes = svg_bytes.replace(b"\r\n", b"\n")
    digest = hashlib.sha256(svg_bytes).hexdigest()
    assert digest in readme_path.read_text(encoding="utf-8")


_NON_GIT_IGNORED_DIRS = frozenset({".git", "__pycache__", ".eggs", "build", "dist", ".pytest_cache"})


def _copy_working_tree(source: Path, destination: Path, env: dict[str, str]) -> None:
    """Copy what a fresh checkout of the working tree holds: tracked and untracked but not ignored files."""

    in_git = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=source,
        env=env,
        capture_output=True,
        text=True,
    )
    git_symlinks: set[str] = set()
    if in_git.returncode == 0 and in_git.stdout.strip() == "true":
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=source,
            env=env,
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8")
        rel_paths = sorted(set(filter(None, listed.split("\0"))))
        staged = subprocess.run(
            ["git", "ls-files", "-s", "-z", "--cached"],
            cwd=source,
            env=env,
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8")
        for record in filter(None, staged.split("\0")):
            meta, _, rel_name = record.partition("\t")
            if meta.startswith("120000 ") and rel_name:
                git_symlinks.add(rel_name)
    else:
        # Overflow containers and unpacked images omit .git and already exclude ignored files,
        # while pytest adds caches inside the checkout as it runs.
        rel_paths = []
        for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
            rel_dir = Path(dirpath).relative_to(source)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in _NON_GIT_IGNORED_DIRS
                and not d.endswith(".egg-info")
                and not d.startswith(".venv")
                and not (rel_dir == Path("docs") and d == "_build")
            )
            for name in sorted(filenames):
                if name.endswith((".pyc", ".pyo", ".pyd")):
                    continue
                rel_paths.append(str(rel_dir / name) if rel_dir != Path(".") else name)
    for name in rel_paths:
        origin = source / name
        if origin.is_dir() and not origin.is_symlink():
            continue  # a submodule
        if not (origin.is_symlink() or origin.exists()):
            continue  # deleted in the working tree but still in the index
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        if origin.is_symlink():
            target.symlink_to(os.readlink(origin))
        elif name in git_symlinks:
            link_target = origin.read_text(encoding="utf-8").strip()
            try:
                target.symlink_to(link_target)
            except OSError:
                shutil.copy2(origin, target)
        else:
            shutil.copy2(origin, target)


def test_repository_dogfoods_gardenia_cleanly(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    source_root = Path(__file__).resolve().parents[1]
    # Check a copy in a fresh repository. A linked worktree shares its git directory with the primary checkout, which
    # can hold machine-local leftovers (such as the store of a retired agrein coordinator) that are not repository
    # content, so checking the checkout itself would depend on the machine running the test.
    repo_root = init_git_repo(tmp_path / "dogfood", env)
    _copy_working_tree(source_root, repo_root, env)
    subprocess.run(["git", "add", "--all"], cwd=repo_root, env=env, check=True)
    subprocess.run(["git", "commit", "-m", "Copy of the working tree"], cwd=repo_root, env=env, check=True, capture_output=True)

    result = check_repo(repo_root, strict=True, env=env)

    assert result["ok"] is True, result["findings"]
    assert result["repo"]["tracked"]["config"]["source"] == "gardenia.toml"
    assert result["repo"]["tracked"]["agents_md"]["in_sync"] is True
    assert result["repo"]["tracked"]["claude_md"]["status"] == "symlink_to_agents"
    assert [f for f in result["findings"] if f["severity"] != "info"] == []
    assert verify_builtin_blocks(
        result["repo"]["tracked"]["config"]["values"]["tools"],
        HostInventory(env),
        repo_root=repo_root,
    ) == []


def test_copy_working_tree_handles_checkout_without_git_dir(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    source = tmp_path / "no-git-src"
    (source / "docs" / "_build").mkdir(parents=True)
    (source / "docs" / "index.md").write_text("# Index\n", encoding="utf-8")
    (source / "docs" / "_build" / "out.html").write_text("ignored\n", encoding="utf-8")
    (source / ".pytest_cache").mkdir()
    (source / ".pytest_cache" / "README.md").write_text("ignored\n", encoding="utf-8")
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"ignored")
    (source / "demo.egg-info").mkdir()
    (source / "demo.egg-info" / "PKG-INFO").write_text("ignored\n", encoding="utf-8")
    (source / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    (source / "CLAUDE.md").symlink_to("AGENTS.md")
    (source / "stray.pyc").write_bytes(b"ignored")

    destination = tmp_path / "dest"
    destination.mkdir()
    _copy_working_tree(source, destination, env)

    assert (destination / "AGENTS.md").read_text(encoding="utf-8") == "rules\n"
    assert (destination / "CLAUDE.md").is_symlink()
    assert os.readlink(destination / "CLAUDE.md") == "AGENTS.md"
    assert (destination / "docs" / "index.md").is_file()
    assert not (destination / "docs" / "_build").exists()
    assert not (destination / ".pytest_cache").exists()
    assert not (destination / "__pycache__").exists()
    assert not (destination / "demo.egg-info").exists()
    assert not (destination / "stray.pyc").exists()
