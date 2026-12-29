"""Hermetic behavioral tests for ``gardenia repo render|init|check``."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shlex
import subprocess

import pytest

from conftest import (
    init_git_repo,
    make_isolated_env,
    make_python_shim,
    run_cli,
)
from gardenia.models import MANAGED_BEGIN, MANAGED_END, GardeniaError
from gardenia.repo import check_repo, init_repo
from gardenia.snippets import BUILTIN_SNIPPETS


DEFAULT_BLOCK = """\
<!-- gardenia:begin -->
- Add canonical docs plus a `CHANGELOG.md` entry for user-facing changes. Tests stop and remove
  all they create and never touch `~/.codex`, `~/.claude`, `~/.gemini`, `~/.config`, or `~/.local`.
- Docs-only changes (every path `README.md`, `CHANGELOG.md`, `AGENTS.md`, Markdown in `docs/`, or
  a `docs/assets/` `.png`/`.svg` with provenance in `docs/assets/README.md`) skip tests and the
  gate; verify the PR file list and diff, then merge via the forge.
- Never put private project names, machine-local paths, or other repositories' issue links in
  tracked files, commits, or pull requests.
<!-- gardenia:end -->
"""

# Tool usage minutiae belong in each plugin's installed skill, never in the gardenia block.
TOOL_TUTORIAL_FRAGMENTS = (
    "agr candidates",
    "agr plan",
    "price_request",
    "baseline_request",
    "--auto-decide",
    "matched_receipt",
    "needs_review",
    "ticket-delivery",
    "agc tui",
)

# Workflow, gate-coordinator, and release-readiness rules owned by agrein/agcoord stay out of the gardenia block.
DROPPED_WORKFLOW_FRAGMENTS = (
    "File an issue",
    "/var/tmp",
    "primary checkout",
    "check logs complete",
    "Verify behavior",
    "failing one",
    "Gate and land only through",
    "agc run",
    "agc land",
    "PyPI uploads",
    "Start a release",
    "later",
)


def _render(args: list[str], tmp_path: Path, env: dict[str, str]) -> dict:
    proc = run_cli(["repo", "render", *args, "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_repo_render_default_block_is_compact_and_free_of_tool_tutorials(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)

    proc = run_cli(["repo", "render"], cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == DEFAULT_BLOCK
    assert len(DEFAULT_BLOCK.splitlines()) <= 16
    assert not any(fragment in DEFAULT_BLOCK for fragment in TOOL_TUTORIAL_FRAGMENTS)
    assert not any(fragment in DEFAULT_BLOCK for fragment in DROPPED_WORKFLOW_FRAGMENTS)

    data = _render([], tmp_path, env)
    assert data["managed_block"] + "\n" == DEFAULT_BLOCK
    assert data["sibling_blocks"] == ["agrein", "agroute", "agcoord"]


def test_repo_render_follows_profile_parameters_and_tools(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)

    required = _render(
        [
            "--gate",
            "pytest -q",
            "--param",
            "gardenia.docs_exemption=false",
            "--tool",
            "hotgate",
        ],
        tmp_path,
        env,
    )
    block = required["managed_block"]
    assert block.startswith(MANAGED_BEGIN) and block.endswith(MANAGED_END)
    assert "--resource" not in block
    assert "elsewhere" not in block and "pytest -q" not in block
    assert "before every merge" not in block
    assert "Docs-only" not in block
    assert required["sibling_blocks"] == ["agrein", "agroute", "agcoord", "hotgate"]

    howhard = _render(["--tools", "agrein,howhard"], tmp_path, env)
    assert "- Run `bash scripts/check` before every merge, and merge via the forge only after it passes.\n" in (
        howhard["managed_block"]
    )
    assert howhard["sibling_blocks"] == ["agrein", "howhard"]

    bare = _render(["--no-tools"], tmp_path, env)
    assert "- Run `bash scripts/check` before every merge, and merge via the forge only after it passes.\n" in (
        bare["managed_block"]
    )
    assert bare["sibling_blocks"] == []
    for data in (required, howhard, bare):
        assert not any(fragment in data["managed_block"] for fragment in TOOL_TUTORIAL_FRAGMENTS)
        assert not any(fragment in data["managed_block"] for fragment in DROPPED_WORKFLOW_FRAGMENTS)
        for name in data["sibling_blocks"]:
            assert f"<!-- {name}:begin -->" not in data["managed_block"]


@pytest.mark.parametrize("has_agcoord", [True, False])
@pytest.mark.parametrize("changelog", [True, False])
@pytest.mark.parametrize("docs_exemption", [True, False])
def test_repo_render_matrix_covers_agcoord_changelog_and_docs_exemption(
    tmp_path: Path, has_agcoord: bool, changelog: bool, docs_exemption: bool
) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    tools_arg = "agrein,agroute,agcoord" if has_agcoord else "agrein,howhard"
    data = _render(
        [
            "--gate",
            "make check",
            "--tools",
            tools_arg,
            "--param",
            f"gardenia.changelog={'true' if changelog else 'false'}",
            "--param",
            f"gardenia.docs_exemption={'true' if docs_exemption else 'false'}",
        ],
        tmp_path,
        env,
    )
    block = data["managed_block"]

    assert block.startswith(f"{MANAGED_BEGIN}\n") and block.endswith(f"\n{MANAGED_END}")
    assert not any(fragment in block for fragment in TOOL_TUTORIAL_FRAGMENTS)
    assert not any(fragment in block for fragment in DROPPED_WORKFLOW_FRAGMENTS)

    if changelog:
        assert "- Add canonical docs plus a `CHANGELOG.md` entry for user-facing changes." in block
        assert (
            "Tests stop and remove\n  all they create and never touch `~/.codex`, `~/.claude`, `~/.gemini`, "
            "`~/.config`, or `~/.local`."
        ) in block
    else:
        assert "- Add canonical docs for user-facing changes." in block
        assert (
            "Tests stop and remove all they create and never\n  touch `~/.codex`, `~/.claude`, `~/.gemini`, "
            "`~/.config`, or `~/.local`."
        ) in block

    if docs_exemption:
        assert "- Docs-only changes (" in block
        assert ("`CHANGELOG.md`" in block.split("- Docs-only changes")[1]) is changelog
    else:
        assert "Docs-only" not in block

    if has_agcoord:
        assert "make check" not in block
        assert "before every merge" not in block
    else:
        assert "\n- Run `make check` before every merge, and merge via the forge only after it passes.\n" in block

    assert (
        "- Never put private project names, machine-local paths, or other repositories' issue links in\n"
        "  tracked files, commits, or pull requests."
    ) in block


def test_repo_init_preserves_surrounding_prose_and_passes_strict_check(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "myrepo", env)

    custom_agents = (
        "# My custom repo header\n\n"
        "Project-specific rule above.\n\n"
        f"{MANAGED_BEGIN}\n"
        "stale placeholder content\n"
        f"{MANAGED_END}\n\n"
        "## Custom footer\n\n"
        "Keep this footer intact byte-for-byte.\n"
    )
    (repo / "AGENTS.md").write_text(custom_agents, encoding="utf-8")

    init_proc = run_cli(
        ["repo", "init", "--repo", str(repo), "--gate", "bash scripts/check", "--save-config", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert init_proc.returncode == 0, init_proc.stderr
    updated = (repo / "AGENTS.md").read_text(encoding="utf-8")
    assert updated.startswith("# My custom repo header\n\nProject-specific rule above.\n\n<!-- gardenia:begin -->")
    # Built-in blocks are grouped right after the managed block, ahead of the untouched footer.
    assert updated.endswith("<!-- agcoord:end -->\n\n## Custom footer\n\nKeep this footer intact byte-for-byte.\n")
    markers = [MANAGED_END, "<!-- agrein:begin -->", "<!-- agroute:begin -->", "<!-- agcoord:begin -->", "## Custom"]
    assert [updated.index(marker) for marker in markers] == sorted(updated.index(marker) for marker in markers)
    assert "stale placeholder content" not in updated
    assert (repo / "CLAUDE.md").is_symlink()
    assert os.readlink(repo / "CLAUDE.md") == "AGENTS.md"
    assert (repo / "gardenia.toml").is_file()

    # Check passes strictly with zero findings.
    chk = run_cli(["repo", "check", "--repo", str(repo), "--strict", "--json"], cwd=tmp_path, env=env, platform="linux")
    assert chk.returncode == 0, chk.stdout + chk.stderr
    data = json.loads(chk.stdout)
    assert data["ok"] is True
    assert data["findings"] == []
    assert data["repo"]["tracked"]["agents_md"]["in_sync"] is True
    assert data["repo"]["tracked"]["claude_md"]["status"] == "symlink_to_agents"
    assert data["repo"]["tracked"]["config"]["source"] == "gardenia.toml"


def test_repo_init_refuses_linked_worktree_unless_allowed_and_non_git(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    # Non-git refusal
    non_git = tmp_path / "plain"
    non_git.mkdir()
    assert run_cli(["repo", "check", "--repo", str(non_git)], cwd=tmp_path, env=env).returncode == 2
    assert run_cli(["repo", "init", "--repo", str(non_git)], cwd=tmp_path, env=env).returncode == 2

    repo = init_git_repo(tmp_path / "primary", env)
    wt = tmp_path / "linked-wt"
    subprocess.run(["git", "worktree", "add", "-b", "feat-1", str(wt), "main"], cwd=repo, env=env, check=True, capture_output=True)

    refused = run_cli(["repo", "init", "--repo", str(wt), "--json"], cwd=tmp_path, env=env)
    assert refused.returncode == 2
    assert not (wt / "AGENTS.md").exists()

    allowed = run_cli(["repo", "init", "--repo", str(wt), "--allow-worktree", "--save-config", "--json"], cwd=tmp_path, env=env)
    assert allowed.returncode == 0, allowed.stderr
    assert (wt / "AGENTS.md").is_file()

    # repo check inside linked worktree flags is_linked_worktree and shares common .git dir.
    chk = run_cli(["repo", "check", "--repo", str(wt), "--json"], cwd=tmp_path, env=env)
    assert chk.returncode == 0
    data = json.loads(chk.stdout)
    assert data["repo"]["tracked"]["is_linked_worktree"] is True
    assert Path(data["repo"]["local_state"]["git_common_dir"]) == (repo / ".git").resolve()
    assert any(f["component"] == "worktree" and f["severity"] == "info" for f in data["findings"])


def test_repo_claude_md_regular_file_protection_and_force_override(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    (repo / "CLAUDE.md").write_text("custom claude instructions\n", encoding="utf-8")

    proc = run_cli(["repo", "init", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["warnings"]
    assert not (repo / "CLAUDE.md").is_symlink()
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == "custom claude instructions\n"

    forced = run_cli(["repo", "init", "--repo", str(repo), "--force-claude-symlink", "--json"], cwd=tmp_path, env=env)
    assert forced.returncode == 0
    assert (repo / "CLAUDE.md").is_symlink()
    assert os.readlink(repo / "CLAUDE.md") == "AGENTS.md"


def test_repo_check_warns_non_destructively_on_legacy_howhard_json_and_pending_agr_prices(tmp_path: Path) -> None:
    env, _, bin_dir = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    run_cli(["repo", "init", "--repo", str(repo), "--save-config"], cwd=tmp_path, env=env)

    # Create pre-4.0 loose howhard JSON files inside .git/howhard.
    req_file = repo / ".git" / "howhard" / "requests" / "req-001.json"
    dec_file = repo / ".git" / "howhard" / "decisions" / "dec-001.json"
    req_file.parent.mkdir(parents=True, exist_ok=True)
    dec_file.parent.mkdir(parents=True, exist_ok=True)
    req_file.write_text('{"id": "req-001"}', encoding="utf-8")
    dec_file.write_text('{"id": "dec-001"}', encoding="utf-8")

    # Fake agr returning pending unpriced models.
    make_python_shim(
        bin_dir,
        "agr",
        """
        import json, sys
        if sys.argv[1:4] == ["prices", "pending", "--json"]:
            print(json.dumps({
                "format": "agroute-price-pending-v1",
                "pending_count": 2,
                "price_request": {
                    "models": [{"catalog_key": "openai/new-model-x"}, {"catalog_key": "google/new-model-y"}]
                },
            }))
            sys.exit(0)
        """,
    )

    chk = run_cli(["repo", "check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert chk.returncode == 0
    data = json.loads(chk.stdout)
    findings = data["findings"]
    assert all(f["scope"] == "repo" for f in findings)
    hh_warnings = [f for f in findings if f["component"] == "howhard-store"]
    assert len(hh_warnings) == 1
    assert "migrate-payloads.py" in hh_warnings[0]["remediation"]

    # Crucial: loose JSON files must NOT be deleted or modified!
    assert req_file.read_text(encoding="utf-8") == '{"id": "req-001"}'
    assert dec_file.read_text(encoding="utf-8") == '{"id": "dec-001"}'

    price_warnings = [f for f in findings if f["component"] == "agroute-prices"]
    assert len(price_warnings) == 1
    assert "openai/new-model-x" in price_warnings[0]["message"]
    assert data["repo"]["local_state"]["agroute_store"]["pending_price_count"] == 2

    # Strict mode fails on these warnings.
    strict = run_cli(["repo", "check", "--repo", str(repo), "--strict", "--json"], cwd=tmp_path, env=env)
    assert strict.returncode == 1


def test_repo_check_reads_pyproject_tool_gardenia_and_validates_optional_tomls(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    (repo / "pyproject.toml").write_text(
        '[tool.gardenia]\ngate = "pytest -q"\ntools = ["agrein", "howhard"]\n',
        encoding="utf-8",
    )
    (repo / "howhard.toml").write_text("[invalid\n", encoding="utf-8")

    init_proc = run_cli(["repo", "init", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert init_proc.returncode == 0
    assert "pytest -q" in (repo / "AGENTS.md").read_text(encoding="utf-8")

    chk = run_cli(["repo", "check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert chk.returncode == 1
    data = json.loads(chk.stdout)
    assert data["repo"]["tracked"]["config"]["source"] == "pyproject.toml"
    assert data["repo"]["tracked"]["howhard_toml"]["valid"] is False
    assert any(f["component"] == "howhard-toml" and f["severity"] == "error" for f in data["findings"])


def test_repo_init_refuses_malformed_markers(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    original = f"# Header\n\n{MANAGED_BEGIN}\nmissing end marker\n"
    (repo / "AGENTS.md").write_text(original, encoding="utf-8")

    proc = run_cli(["repo", "init", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 2
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == original


def _block(name: str) -> str:
    return f"<!-- {name}:begin -->\n{BUILTIN_SNIPPETS[name].strip()}\n<!-- {name}:end -->"


def _findings(result: dict) -> list[tuple[str, str]]:
    return sorted((f["severity"], f["component"]) for f in result["findings"] if f["severity"] != "info")


def test_repo_init_stamps_builtin_blocks_offline_and_follows_profile_changes(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)  # no agent client and no plugin cache on this host
    repo = init_git_repo(tmp_path / "repo", env)
    agents = repo / "AGENTS.md"
    agents.write_text("# Rules\n\nKeep me.\n", encoding="utf-8")

    first = run_cli(
        ["repo", "init", "--repo", str(repo), "--save-config", "--no-register", "--json"],
        cwd=tmp_path,
        env=env,
        platform="linux",
    )
    assert first.returncode == 0, first.stderr
    data = json.loads(first.stdout)
    assert data["sibling_blocks"] == ["agrein", "agroute", "agcoord"]
    assert data["unresolved_tools"] == [] and data["warnings"] == []
    text = agents.read_text(encoding="utf-8")
    assert text == (
        "# Rules\n\nKeep me.\n\n"
        f"{data['managed_block']}\n\n{_block('agrein')}\n\n{_block('agroute')}\n\n{_block('agcoord')}\n"
    )
    assert "project-coordinator" in text
    assert "handoff to wrap up" in text
    assert "howhard:begin" not in text
    chk = run_cli(["repo", "check", "--repo", str(repo), "--strict", "--json"], cwd=tmp_path, env=env)
    assert chk.returncode == 0, chk.stdout
    assert json.loads(chk.stdout)["repo"]["tracked"]["sibling_blocks"] == {
        name: {"present": True, "malformed": False} for name in ("agrein", "agroute", "agcoord")
    }

    again = run_cli(["repo", "init", "--repo", str(repo), "--no-register", "--json"], cwd=tmp_path, env=env)
    assert {a["status"] for a in json.loads(again.stdout)["actions"]} == {"skipped"}
    assert agents.read_text(encoding="utf-8") == text

    # Switching tools is visible offline before re-stamping.
    (repo / "gardenia.toml").write_text('tools = ["agrein", "howhard"]\n', encoding="utf-8")
    drifted = run_cli(["repo", "check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert drifted.returncode == 0, drifted.stdout
    assert _findings(json.loads(drifted.stdout)) == [
        ("warning", "agents-md"),
        ("warning", "agents-md:agcoord"),
        ("warning", "agents-md:agroute"),
        ("warning", "agents-md:howhard"),
    ]

    switched = run_cli(["repo", "init", "--repo", str(repo), "--no-register", "--json"], cwd=tmp_path, env=env)
    assert switched.returncode == 0, switched.stderr
    planned = {a["component"]: a["description"] for a in json.loads(switched.stdout)["actions"] if a["status"] == "executed"}
    assert set(planned) == {"agents-md", "agents-md:howhard", "agents-md:agroute", "agents-md:agcoord"}
    assert planned["agents-md:agroute"].startswith("Remove AGENTS.md 'agroute' block")
    block = json.loads(switched.stdout)["managed_block"]
    assert agents.read_text(encoding="utf-8") == (
        f"# Rules\n\nKeep me.\n\n{block}\n\n{_block('agrein')}\n\n{_block('howhard')}\n"
    )
    strict = run_cli(["repo", "check", "--repo", str(repo), "--strict", "--json"], cwd=tmp_path, env=env)
    assert strict.returncode == 0, strict.stdout

    # A deleted built-in block is a warning that repo init can always repair offline.
    agents.write_text(agents.read_text(encoding="utf-8").replace(f"\n\n{_block('howhard')}", ""), encoding="utf-8")
    missing = run_cli(["repo", "check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert missing.returncode == 0
    assert _findings(json.loads(missing.stdout)) == [("warning", "agents-md:howhard")]
    assert run_cli(["repo", "check", "--repo", str(repo), "--strict"], cwd=tmp_path, env=env).returncode == 1
    run_cli(["repo", "init", "--repo", str(repo), "--no-register"], cwd=tmp_path, env=env)
    assert agents.read_text(encoding="utf-8").endswith(f"{_block('agrein')}\n\n{_block('howhard')}\n")


def test_repo_init_refuses_malformed_builtin_markers_before_writing(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    # agroute is inactive under this profile, yet its broken markers still block the write.
    (repo / "gardenia.toml").write_text('tools = ["agrein", "agcoord"]\n', encoding="utf-8")
    original = "# Rules\n\n<!-- agroute:begin -->\nunterminated\n"
    (repo / "AGENTS.md").write_text(original, encoding="utf-8")

    proc = run_cli(["repo", "init", "--repo", str(repo), "--no-register", "--json"], cwd=tmp_path, env=env)
    assert proc.returncode == 2
    assert "Malformed agroute markers" in json.loads(proc.stdout)["error"]
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == original


def test_repo_tools_selection_round_trips_and_cleans_all_builtins(tmp_path: Path) -> None:
    import tomllib

    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)

    def initialize(*flags: str) -> dict:
        proc = run_cli(
            ["repo", "init", "--repo", str(repo), "--save-config", "--no-register", "--json", *flags],
            cwd=tmp_path, env=env, platform="linux",
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        result = json.loads(proc.stdout)
        stored = tomllib.loads((repo / "gardenia.toml").read_text())
        assert stored["tools"] == result["profile"]["tools"] == result["sibling_blocks"]
        return result

    assert initialize()["profile"]["tools"] == ["agrein", "agroute", "agcoord"]
    assert initialize("--tools", "agcoord,howhard", "--tools", "agrein")["sibling_blocks"] == [
        "agcoord", "howhard", "agrein",
    ]
    assert initialize()["sibling_blocks"] == ["agcoord", "howhard", "agrein"]
    assert initialize("--tools", "howhard")["sibling_blocks"] == ["howhard"]
    assert initialize("--tool", "agrein", "--tool", "agrein")["sibling_blocks"] == ["howhard", "agrein"]

    # Removing every built-in is diagnosed before init and cleaned up by init.
    (repo / "gardenia.toml").write_text('tools = []\n')
    checked = run_cli(["repo", "check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert {f["component"] for f in json.loads(checked.stdout)["findings"] if f["severity"] == "warning"} == {
        "agents-md:agrein", "agents-md:howhard",
    }
    assert initialize()["sibling_blocks"] == []
    text = (repo / "AGENTS.md").read_text()
    assert all(f"<!-- {name}:begin -->" not in text for name in BUILTIN_SNIPPETS)
    assert initialize("--tool", "agcoord")["sibling_blocks"] == ["agcoord"]
    assert initialize("--no-tools")["sibling_blocks"] == []
    assert initialize()["sibling_blocks"] == []
    assert run_cli(["repo", "check", "--repo", str(repo), "--strict"], cwd=tmp_path, env=env).returncode == 0


def test_repo_tool_flags_are_consistent_for_init_and_render(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    cases = [
        ([], ["agrein", "agroute", "agcoord"]),
        (["--tool", "hotgate"], ["agrein", "agroute", "agcoord", "hotgate"]),
        (["--tools", "howhard", "--tool", "agcoord"], ["howhard", "agcoord"]),
        (["--tools", "agcoord, agrein", "--tools", "howhard"], ["agcoord", "agrein", "howhard"]),
        (["--no-tools"], []),
    ]
    for command in ("init", "render"):
        for flags, expected in cases:
            proc = run_cli(["repo", command, "--repo", str(repo), "--json", *flags], cwd=tmp_path, env=env, platform="linux")
            assert proc.returncode == 0, proc.stdout + proc.stderr
            assert json.loads(proc.stdout)["profile"]["tools"] == expected
        for flags in (
            ["--no-tools", "--tool", "agrein"], ["--no-tools", "--tools", "agrein"],
            ["--tools", ""], ["--tools", "agrein,"], ["--tools", "agroute,howhard"],
            ["--routing", "agroute"], ["--agcoord", "auto"],
        ):
            proc = run_cli(["repo", command, "--repo", str(repo), *flags], cwd=tmp_path, env=env, platform="linux")
            assert proc.returncode == 2, (flags, proc.stdout, proc.stderr)


def test_repo_rejects_removed_keys_and_conflicting_routing_plugins(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    for filename, prefix in (("gardenia.toml", ""), ("pyproject.toml", "[tool.gardenia]\n")):
        config = repo / filename
        for invalid, message in (
            ('routing = "agroute"', "now belong in tools = [...]"),
            ('agcoord = "auto"', "now belong in tools = [...]"),
            ('tools = ["agroute", "howhard"]', "agroute already wraps howhard"),
            ('tools = ["agrein", "agrein"]', "duplicate names"),
        ):
            config.write_text(prefix + invalid + "\n")
            for command in ("init", "render"):
                proc = run_cli(["repo", command, "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
                assert proc.returncode == 2
                assert message in json.loads(proc.stdout)["error"]
            assert not (repo / "AGENTS.md").exists()
        config.unlink()


def test_repo_check_reports_agrein_leftovers_as_deletable_without_deleting_them(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    init_proc = run_cli(
        ["repo", "init", "--repo", str(repo), "--save-config", "--no-register", "--json"],
        cwd=tmp_path,
        env=env,
    )
    assert init_proc.returncode == 0, init_proc.stderr

    # 1. Without agrein.toml and .git/agrein, a strict check is clean: agrein is plugin-only, so
    #    none of its files is inspected as live configuration or state.
    chk_absent = run_cli(["repo", "check", "--repo", str(repo), "--strict", "--json"], cwd=tmp_path, env=env)
    assert chk_absent.returncode == 0, chk_absent.stdout + chk_absent.stderr
    absent_data = json.loads(chk_absent.stdout)
    assert absent_data["ok"] is True
    assert absent_data["findings"] == []
    assert "agrein_toml" not in absent_data["repo"]["tracked"]
    assert "agrein_store" not in absent_data["repo"]["local_state"]
    human_absent = run_cli(["repo", "check", "--repo", str(repo)], cwd=tmp_path, env=env)
    assert human_absent.returncode == 0
    assert "agrein store" not in human_absent.stdout

    # 2. A committed agrein.toml (its TOML is no longer even parsed) and a populated .git/agrein store,
    #    which linked worktrees share, are leftovers that can be deleted.
    agrein_toml = repo / "agrein.toml"
    agrein_toml.write_text("[policy\nbroken = true\n", encoding="utf-8")
    subprocess.run(
        ["git", "-c", "core.symlinks=true", "add", "AGENTS.md", "CLAUDE.md", "gardenia.toml", "agrein.toml"],
        cwd=repo,
        env=env,
        check=True,
    )
    subprocess.run(["git", "commit", "-m", "Add gardenia config and an old agrein.toml"], cwd=repo, env=env, check=True, capture_output=True)
    store_dir = repo / ".git" / "agrein"
    store_dir.mkdir(parents=True)
    (store_dir / "store.json").write_text('{"format": "agrein-store-v1"}\n', encoding="utf-8")
    (store_dir / "topology.sqlite3").write_bytes(b"SQLite format 3\x00")
    wt = tmp_path / "repo-wt"
    subprocess.run(
        ["git", "-c", "core.symlinks=true", "worktree", "add", "-b", "feat-agrein", str(wt), "main"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
    )

    for target in (repo, wt):
        root = target.resolve()
        chk = run_cli(["repo", "check", "--repo", str(target), "--json"], cwd=tmp_path, env=env, platform="linux")
        assert chk.returncode == 0, chk.stdout + chk.stderr
        data = json.loads(chk.stdout)
        assert data["ok"] is True
        findings = [f for f in data["findings"] if f["severity"] != "info"]
        assert [(f["scope"], f["severity"], f["component"]) for f in findings] == [
            ("repo", "warning", "agrein-toml"),
            ("repo", "warning", "agrein-store"),
        ]
        toml_finding, store_finding = findings
        assert f"{root / 'agrein.toml'} is a leftover" in toml_finding["message"]
        assert f"git -C {shlex.quote(str(root))} rm agrein.toml" in toml_finding["remediation"]
        assert f"{(repo / '.git' / 'agrein').resolve()} is leftover agrein state" in store_finding["message"]
        assert store_finding["remediation"].startswith(
            f"rm -rf {shlex.quote(str((repo / '.git' / 'agrein').resolve()))}"
        )
        assert all("never deletes" in f["message"] for f in findings)

        # --strict treats the warnings as failures, and the human report shows them.
        strict = run_cli(["repo", "check", "--repo", str(target), "--strict"], cwd=tmp_path, env=env, platform="linux")
        assert strict.returncode == 1
        assert "[repo][warning] agrein-toml:" in strict.stdout
        assert "[repo][warning] agrein-store:" in strict.stdout

    # Nothing was deleted or rewritten, in either checkout.
    assert agrein_toml.read_text(encoding="utf-8") == "[policy\nbroken = true\n"
    assert (wt / "agrein.toml").is_file()
    assert sorted(path.name for path in store_dir.iterdir()) == ["store.json", "topology.sqlite3"]


def test_repo_check_reads_only_the_documented_howhard_store_files(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    run_cli(["repo", "init", "--repo", str(repo), "--save-config"], cwd=tmp_path, env=env)

    # store.json is not a documented howhard file, so gardenia does not read it and does not report it.
    store_dir = repo / ".git" / "howhard"
    store_dir.mkdir(parents=True)
    (store_dir / "store.json").write_text("{}", encoding="utf-8")
    (store_dir / "payloads.sqlite3").write_bytes(b"SQLite format 3\x00")

    chk = run_cli(["repo", "check", "--repo", str(repo), "--json"], cwd=tmp_path, env=env)
    assert chk.returncode == 0
    howhard = json.loads(chk.stdout)["repo"]["local_state"]["howhard_store"]
    assert set(howhard) == {
        "path",
        "exists",
        "payloads_sqlite",
        "legacy_requests_json_count",
        "legacy_decisions_json_count",
        "has_legacy_loose_json",
    }
    assert howhard["exists"] is True
    assert howhard["payloads_sqlite"] is True
    assert howhard["has_legacy_loose_json"] is False


def _make_winerror_1314() -> OSError:
    err = OSError(errno.EPERM, "A required privilege is not held by the client")
    err.winerror = 1314  # type: ignore[attr-defined]
    return err


def test_repo_init_windows_symlink_denial_falls_back_to_at_agents_md_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    claude_path = repo / "CLAUDE.md"

    real_symlink_to = Path.symlink_to

    def deny_claude_symlink(self: Path, target: str | os.PathLike[str], target_is_directory: bool = False) -> None:
        if self == claude_path:
            raise _make_winerror_1314()
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", deny_claude_symlink)

    first = init_repo(repo_path=repo, save_config=True, register=False, env=env, platform="win32")
    assert first["ok"] is True
    assert first["warnings"] == []
    assert not claude_path.is_symlink()
    assert claude_path.read_bytes() == b"@AGENTS.md\n"
    assert not (repo / "CLAUDE.local.md").exists()
    claude_action = next(a for a in first["actions"] if a["component"] == "claude-md")
    assert claude_action["kind"] == "write_file"
    assert claude_action["status"] == "executed"
    assert "@AGENTS.md" in claude_action["description"]
    assert "denied" in claude_action["description"].lower()

    # Re-running without --force-claude-symlink is idempotent and skips cleanly.
    second = init_repo(repo_path=repo, register=False, env=env, platform="win32")
    assert second["warnings"] == []
    second_action = next(a for a in second["actions"] if a["component"] == "claude-md")
    assert second_action["kind"] == "skip"
    assert second_action["status"] == "skipped"
    assert claude_path.read_bytes() == b"@AGENTS.md\n"

    # repo check --strict accepts the @AGENTS.md fallback cleanly.
    chk = check_repo(repo, strict=True, env=env, platform="win32")
    assert chk["ok"] is True
    assert chk["findings"] == []
    assert chk["repo"]["tracked"]["claude_md"]["status"] == "import_file"
    assert chk["repo"]["tracked"]["claude_md"]["target"] == "AGENTS.md"


def test_repo_init_force_claude_symlink_replaces_and_preserves_on_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    claude_path = repo / "CLAUDE.md"
    real_symlink_to = Path.symlink_to

    # 1. Existing @AGENTS.md with --force-claude-symlink on Windows with symlink denial falls back cleanly.
    claude_path.write_bytes(b"@AGENTS.md\r\n")

    def deny_with_winerror(self: Path, target: str | os.PathLike[str], target_is_directory: bool = False) -> None:
        if self == claude_path:
            raise _make_winerror_1314()
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", deny_with_winerror)
    forced_win = init_repo(
        repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="win32"
    )
    assert forced_win["warnings"] == []
    assert not claude_path.is_symlink()
    assert claude_path.read_bytes() == b"@AGENTS.md\n"
    win_action = next(a for a in forced_win["actions"] if a["component"] == "claude-md")
    assert win_action["kind"] == "write_file"
    assert win_action["status"] == "executed"

    # 2. Existing @AGENTS.md with --force-claude-symlink when symlinks are permitted upgrades to symlink.
    monkeypatch.setattr(Path, "symlink_to", real_symlink_to)
    forced_posix = init_repo(
        repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="linux"
    )
    assert claude_path.is_symlink()
    assert os.readlink(claude_path) == "AGENTS.md"
    posix_action = next(a for a in forced_posix["actions"] if a["component"] == "claude-md")
    assert posix_action["kind"] == "symlink"
    assert posix_action["status"] == "executed"

    # 3. Bare Git placeholder "AGENTS.md" is skipped with warning without --force, and replaced with fallback on win32.
    claude_path.unlink()
    claude_path.write_text("AGENTS.md", encoding="utf-8")
    skipped = init_repo(repo_path=repo, register=False, env=env, platform="win32")
    assert skipped["warnings"]
    assert claude_path.read_text(encoding="utf-8") == "AGENTS.md"

    def deny_with_permission_error(
        self: Path, target: str | os.PathLike[str], target_is_directory: bool = False
    ) -> None:
        if self == claude_path:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", deny_with_permission_error)
    replaced = init_repo(
        repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="win32"
    )
    assert replaced["warnings"] == []
    assert claude_path.read_bytes() == b"@AGENTS.md\n"
    rep_action = next(a for a in replaced["actions"] if a["component"] == "claude-md")
    assert rep_action["kind"] == "write_file"
    assert rep_action["status"] == "executed"

    # 4. Unexpected OSError during --force-claude-symlink replacement preserves the original file intact.
    claude_path.write_text("precious custom content\n", encoding="utf-8")

    def fail_unexpectedly(self: Path, target: str | os.PathLike[str], target_is_directory: bool = False) -> None:
        if self == claude_path:
            raise OSError(errno.EIO, "Simulated I/O error")
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", fail_unexpectedly)
    for plat in ("win32", "linux"):
        with pytest.raises(OSError, match="Simulated I/O error"):
            init_repo(repo_path=repo, force_claude_symlink=True, register=False, env=env, platform=plat)
        assert not claude_path.is_symlink()
        assert claude_path.read_text(encoding="utf-8") == "precious custom content\n"
        assert not [p for p in repo.iterdir() if p.name.startswith(".CLAUDE.md.gardenia")]

    # 5. Fallback file write failure after Windows symlink denial restores original CLAUDE.md intact.
    real_write_text = Path.write_text

    def fail_claude_write_text(self: Path, data: str, *args: object, **kwargs: object) -> int:
        if self == claude_path:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "symlink_to", deny_with_winerror)
    monkeypatch.setattr(Path, "write_text", fail_claude_write_text)
    with pytest.raises(OSError, match="No space left on device"):
        init_repo(repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="win32")
    assert not claude_path.is_symlink()
    assert claude_path.read_text(encoding="utf-8") == "precious custom content\n"
    assert not [p for p in repo.iterdir() if p.name.startswith(".CLAUDE.md.gardenia")]
    monkeypatch.setattr(Path, "write_text", real_write_text)

    # 6. Non-matching symlink at CLAUDE.md: skipped without --force, restored on unexpected failure, replaced with --force.
    monkeypatch.setattr(Path, "symlink_to", real_symlink_to)
    claude_path.unlink()
    claude_path.symlink_to("OTHER.md")
    skip_symlink = init_repo(repo_path=repo, register=False, env=env, platform="linux")
    assert skip_symlink["warnings"]
    assert claude_path.is_symlink()
    assert os.readlink(claude_path) == "OTHER.md"

    monkeypatch.setattr(Path, "symlink_to", fail_unexpectedly)
    with pytest.raises(OSError, match="Simulated I/O error"):
        init_repo(repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="linux")
    assert claude_path.is_symlink()
    assert os.readlink(claude_path) == "OTHER.md"
    assert not [p for p in repo.iterdir() if p.name.startswith(".CLAUDE.md.gardenia")]

    monkeypatch.setattr(Path, "symlink_to", real_symlink_to)
    replaced_symlink = init_repo(repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="linux")
    assert replaced_symlink["warnings"] == []
    assert claude_path.is_symlink()
    assert os.readlink(claude_path) == "AGENTS.md"

    # 7. Existing directory at CLAUDE.md is refused cleanly with exit_code=2 before rename/unlink.
    claude_path.unlink()
    claude_path.mkdir()
    (claude_path / "keep.txt").write_text("keep\n", encoding="utf-8")
    with pytest.raises(GardeniaError) as exc_info:
        init_repo(repo_path=repo, force_claude_symlink=True, register=False, env=env, platform="linux")
    assert exc_info.value.exit_code == 2
    assert claude_path.is_dir() and not claude_path.is_symlink()
    assert (claude_path / "keep.txt").read_text(encoding="utf-8") == "keep\n"


def test_repo_check_claude_md_import_file_placeholder_and_unrelated_diagnostics(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "repo", env)
    init_repo(repo_path=repo, save_config=True, register=False, env=env)
    claude_path = repo / "CLAUDE.md"

    # 1. @AGENTS.md with LF or CRLF passes strict check cleanly.
    for payload in (b"@AGENTS.md\n", b"@AGENTS.md\r\n", b"@AGENTS.md"):
        claude_path.unlink()
        claude_path.write_bytes(payload)
        chk = check_repo(repo, strict=True, env=env)
        assert chk["ok"] is True
        assert chk["findings"] == []
        assert chk["repo"]["tracked"]["claude_md"]["status"] == "import_file"
        assert chk["repo"]["tracked"]["claude_md"]["target"] == "AGENTS.md"

    # 2. Multi-line content (including trailing blank lines) is NOT accepted as a valid import file or placeholder.
    for non_single_line in ("@AGENTS.md\nextra custom rule\n", "@AGENTS.md\n\n", "AGENTS.md\n\n"):
        claude_path.write_text(non_single_line, encoding="utf-8")
        multi = check_repo(repo, strict=True, env=env)
        assert multi["ok"] is False
        assert multi["repo"]["tracked"]["claude_md"]["status"] == "regular_file"
        assert [(f["severity"], f["component"]) for f in multi["findings"]] == [("warning", "claude-md")]

    # 3. Bare "AGENTS.md" Git 120000 symlink placeholder emits actionable warning when claude_symlink = true,
    #    and reports status without warning when claude_symlink = false or in stealth mode.
    for raw in (b"AGENTS.md", b"AGENTS.md\n", b"AGENTS.md\r\n"):
        claude_path.write_bytes(raw)
        ph = check_repo(repo, strict=True, env=env)
        assert ph["ok"] is False
        assert ph["repo"]["tracked"]["claude_md"]["status"] == "git_symlink_placeholder"
        claude_findings = [f for f in ph["findings"] if f["component"] == "claude-md"]
        assert len(claude_findings) == 1
        finding = claude_findings[0]
        assert finding["severity"] == "warning"
        assert "core.symlinks" in finding["message"]
        assert "Developer Mode" in finding["remediation"]
        assert "git config core.symlinks true" in finding["remediation"]
        assert "gardenia repo init --force-claude-symlink" in finding["remediation"]

    # claude_symlink = false reports git_symlink_placeholder without warning.
    toml_path = repo / "gardenia.toml"
    toml_text = toml_path.read_text(encoding="utf-8")
    assert "claude_symlink = true" in toml_text
    toml_path.write_text(toml_text.replace("claude_symlink = true", "claude_symlink = false"), encoding="utf-8")
    claude_path.write_text("AGENTS.md", encoding="utf-8")
    disabled_ph = check_repo(repo, strict=True, env=env)
    assert disabled_ph["ok"] is True
    assert disabled_ph["findings"] == []
    assert disabled_ph["repo"]["tracked"]["claude_md"]["status"] == "git_symlink_placeholder"

    # Stealth mode also reports git_symlink_placeholder without warning.
    stealth_repo = init_git_repo(tmp_path / "stealth-repo", env)
    init_repo(repo_path=stealth_repo, stealth=True, register=False, env=env)
    (stealth_repo / "CLAUDE.md").write_text("AGENTS.md", encoding="utf-8")
    stealth_ph = check_repo(stealth_repo, strict=True, env=env)
    assert stealth_ph["ok"] is True
    assert stealth_ph["findings"] == []
    assert stealth_ph["repo"]["tracked"]["claude_md"]["status"] == "git_symlink_placeholder"

    # Restore claude_symlink = true for remaining checks.
    (repo / "gardenia.toml").write_text("claude_symlink = true\n", encoding="utf-8")

    # 4. Unrelated regular file emits warning.
    claude_path.write_text("unrelated instructions\n", encoding="utf-8")
    unrel = check_repo(repo, strict=True, env=env)
    assert unrel["ok"] is False
    assert unrel["repo"]["tracked"]["claude_md"]["status"] == "regular_file"
    assert [(f["severity"], f["component"]) for f in unrel["findings"]] == [("warning", "claude-md")]

    # 5. Missing CLAUDE.md emits warning.
    claude_path.unlink()
    missing = check_repo(repo, strict=True, env=env)
    assert missing["ok"] is False
    assert missing["repo"]["tracked"]["claude_md"]["status"] == "missing"
    assert [(f["severity"], f["component"]) for f in missing["findings"]] == [("warning", "claude-md")]

    # 6. Symlink to another target emits warning.
    claude_path.symlink_to("OTHER.md")
    other = check_repo(repo, strict=True, env=env)
    assert other["ok"] is False
    assert other["repo"]["tracked"]["claude_md"]["status"] == "symlink_other"
    assert other["repo"]["tracked"]["claude_md"]["target"] == "OTHER.md"
    assert [(f["severity"], f["component"]) for f in other["findings"]] == [("warning", "claude-md")]


def test_repo_check_agrein_leftovers_windows_and_posix_remediation(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "proj$x [1] 'o'", env)
    init_repo(repo_path=repo, save_config=True, register=False, env=env)

    agrein_toml = repo / "agrein.toml"
    agrein_toml.write_text("mode = 'old'\n", encoding="utf-8")
    store_dir = repo / ".git" / "agrein"
    store_dir.mkdir(parents=True)
    (store_dir / "store.json").write_text("{}\n", encoding="utf-8")

    root = repo.resolve()
    resolved_toml = (root / "agrein.toml")
    resolved_store = store_dir.resolve()

    def ps_literal(path: Path) -> str:
        return "'" + str(path).replace("'", "''") + "'"

    win_chk = check_repo(repo, env=env, platform="win32")
    win_findings = {f["component"]: f for f in win_chk["findings"]}
    assert f"git -C {ps_literal(root)} rm agrein.toml" in win_findings["agrein-toml"]["remediation"]
    assert f"Remove-Item -LiteralPath {ps_literal(resolved_toml)}" in win_findings["agrein-toml"]["remediation"]
    assert "rm -rf" not in win_findings["agrein-toml"]["remediation"]
    assert win_findings["agrein-store"]["remediation"].startswith(
        f"Remove-Item -Recurse -Force -LiteralPath {ps_literal(resolved_store)}"
    )
    assert "rm -rf" not in win_findings["agrein-store"]["remediation"]

    import shlex

    posix_chk = check_repo(repo, env=env, platform="linux")
    posix_findings = {f["component"]: f for f in posix_chk["findings"]}
    assert f"git -C {shlex.quote(str(root))} rm agrein.toml" in posix_findings["agrein-toml"]["remediation"]
    assert f"rm {shlex.quote(str(resolved_toml))}" in posix_findings["agrein-toml"]["remediation"]
    assert posix_findings["agrein-store"]["remediation"].startswith(f"rm -rf {shlex.quote(str(resolved_store))}")


def test_repo_init_and_check_default_tools_on_windows(tmp_path: Path) -> None:
    env, _, _ = make_isolated_env(tmp_path)
    repo = init_git_repo(tmp_path / "win-fresh", env)

    init_res = init_repo(repo_path=repo, env=env, platform="win32", register=False)
    assert init_res["ok"] is True
    assert init_res["profile"]["tools"] == ["agrein", "agroute"]

    chk_res = check_repo(repo, env=env, platform="win32")
    assert chk_res["ok"] is True
    assert chk_res["repo"]["tracked"]["config"]["values"]["tools"] == ["agrein", "agroute"]
    assert chk_res["repo"]["tracked"]["agents_md"]["in_sync"] is True

