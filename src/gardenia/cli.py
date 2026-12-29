"""Command-line interface for gardenia."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shlex
import sys
from typing import Any, Sequence

from gardenia import __version__
from gardenia.host import (
    HostInventory,
    check_host,
    effective_agroute_config_path,
    leftover_plugin_labels,
    parse_clients_arg,
    setup_host,
    verify_builtin_blocks,
    verify_repo_tools,
)
from gardenia.models import (
    CHECK_FORMAT,
    RELEASE_CHANNEL,
    Finding,
    GardeniaError,
    compute_ok,
    format_shell_command,
    is_windows,
)
from gardenia.repo import (
    BUILTIN_SIBLING_TOOLS,
    check_repo,
    detect_default_gate,
    load_repo_config,
    resolve_git_repo,
    init_repo,
    render_repo,
    try_resolve_git_repo,
)
from gardenia.repos import (
    GATE_TIMEOUT_SECONDS,
    add_repos,
    check_repos,
    list_repos,
    prune_repos,
    remove_repos,
    scan_repos,
    upgrade_repos,
)


def _add_profile_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=None, help="Target Git repository path (default: current Git top-level).")
    parser.add_argument("--gate", default=None, help="Repository validation command.")
    claude_sym = parser.add_mutually_exclusive_group()
    claude_sym.add_argument(
        "--claude-symlink",
        dest="claude_symlink",
        action="store_true",
        default=None,
        help="Manage CLAUDE.md -> AGENTS.md symlink (default).",
    )
    claude_sym.add_argument(
        "--no-claude-symlink",
        dest="claude_symlink",
        action="store_false",
        default=None,
        help="Do not create or require CLAUDE.md -> AGENTS.md symlink.",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--tools", action="append", default=None, metavar="NAMES",
        help="Replace the plugin list (comma-separated or repeatable; order is preserved).",
    )
    selection.add_argument(
        "--no-tools", action="store_true",
        help="Select no plugins; cannot be combined with --tool or --tools.",
    )
    parser.add_argument(
        "--tool", dest="add_tools", action="append", default=[], metavar="NAME",
        help="Add a plugin to the existing or --tools list (repeatable).",
    )
    parser.add_argument(
        "--param",
        dest="params",
        action="append",
        default=None,
        metavar="PLUGIN.KEY=VALUE",
        help=(
            "Set one plugin parameter, parsed by its declared type (repeatable; merged over the profile's "
            "[params] tables)."
        ),
    )


def _selected_tools(args: argparse.Namespace) -> list[str] | None:
    if args.no_tools:
        if args.add_tools:
            raise GardeniaError("--no-tools cannot be combined with --tool.", exit_code=2)
        return []
    if args.tools is None:
        return None
    names = [name.strip() for value in args.tools for name in value.split(",")]
    if any(not name for name in names):
        raise GardeniaError("--tools requires non-empty names; use --no-tools for an empty list.", exit_code=2)
    return names


def _add_host_setup_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--clients", default=None, help="Comma-separated agent clients (codex,claude,agy).")
    parser.add_argument(
        "--installer",
        choices=("auto", "uv", "pipx"),
        default="auto",
        help="Python CLI installer backend (default: auto).",
    )
    parser.add_argument(
        "--broker",
        choices=("auto", "user", "enforced", "skip"),
        default="auto",
        help="AGCoord host broker strategy on Linux (default: auto).",
    )
    parser.add_argument(
        "--force-broker",
        action="store_true",
        default=False,
        help="Allow --broker user over an active cgroup-v2 broker or override broker probe timeout refusal.",
    )
    parser.add_argument("--upgrade", action="store_true", default=False, help="Upgrade installed CLIs and plugins.")
    parser.add_argument("--reserve-pct", type=float, default=None, help="Write host_reserve_pct to ~/.config/agroute/config.toml.")
    parser.add_argument(
        "--host-reserve-credit",
        type=float,
        default=None,
        help="Write host_reserve_credit_usd to ~/.config/agroute/config.toml.",
    )
    parser.add_argument(
        "--min-remaining-credit",
        type=float,
        default=None,
        help="Write min_remaining_credit_usd to ~/.config/agroute/config.toml.",
    )
    parser.add_argument(
        "--overwrite-config",
        action="store_true",
        default=False,
        help="Allow overwriting an existing ~/.config/agroute/config.toml.",
    )
    parser.add_argument(
        "--with-agcoord",
        action="store_true",
        default=False,
        help="Include agcoord even on non-Linux platforms.",
    )


def _add_repo_init_flags(parser: argparse.ArgumentParser) -> None:
    _add_profile_flags(parser)
    parser.add_argument(
        "--force-claude-symlink",
        action="store_true",
        default=False,
        help="Replace an existing non-matching CLAUDE.md with a symlink to AGENTS.md.",
    )
    parser.add_argument(
        "--stealth",
        action="store_true",
        default=False,
        help="Store an untracked profile under <git-common-dir>/gardenia/ without modifying tracked files.",
    )
    parser.add_argument(
        "--allow-worktree",
        action="store_true",
        default=False,
        help="Allow running repo init inside a linked Git worktree.",
    )
    reg_group = parser.add_mutually_exclusive_group()
    reg_group.add_argument(
        "--register",
        dest="register",
        action="store_true",
        default=None,
        help="Register the repository in the host repos registry (default for primary checkouts; refused on linked worktrees).",
    )
    reg_group.add_argument(
        "--no-register",
        dest="register",
        action="store_false",
        default=None,
        help="Do not register the repository in the host repos registry.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gardenia",
        description=(
            "Bootstrap, initialize, and verify the coding-agent stack (agrein, agcoord, howhard, agroute, portula) "
            "with explicit per-host vs. per-repository separation."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"gardenia {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    onboarding = subparsers.add_parser("init", help="Set up this workstation and initialize the current repository.")
    _add_host_setup_flags(onboarding)
    _add_repo_init_flags(onboarding)
    onboarding.add_argument("--skip-host", action="store_true", help="Skip workstation setup.")
    onboarding.add_argument("--no-default-reserves", action="store_true", help="Skip automatic first-run quota reserves.")
    onboarding.add_argument("--save-config", action=argparse.BooleanOptionalAction,
                            help="Save gardenia.toml (default for tracked profiles outside pyproject.toml).")
    onboarding.add_argument("--dry-run", action="store_true", help="Preview host and repository actions.")
    onboarding.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")

    # Top-level unified check
    check_parser = subparsers.add_parser(
        "check",
        help="Run host check (and repo check when inside a Git repository or --repo is supplied).",
    )
    check_parser.add_argument("--repo", default=None, help="Target Git repository path.")
    check_parser.add_argument("--clients", default=None, help="Comma-separated agent clients (codex,claude,agy).")
    check_parser.add_argument(
        "--with-agcoord",
        action="store_true",
        default=False,
        help="Check agcoord even on non-Linux platforms.",
    )
    check_parser.add_argument("--strict", action="store_true", default=False, help="Treat warnings as failures.")
    check_parser.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    # Per-host subcommands
    host_parser = subparsers.add_parser(
        "host",
        help="Inspect or configure per-host workstation tools, broker, plugins, and reserve config.",
    )
    host_sub = host_parser.add_subparsers(dest="host_command", required=True)

    host_check = host_sub.add_parser("check", help="Read-only inspection of per-host tools, broker, plugins, and reserves.")
    host_check.add_argument("--clients", default=None, help="Comma-separated agent clients (codex,claude,agy).")
    host_check.add_argument(
        "--with-agcoord",
        action="store_true",
        default=False,
        help="Check agcoord even on non-Linux platforms.",
    )
    host_check.add_argument("--strict", action="store_true", default=False, help="Treat warnings as failures.")
    host_check.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    host_setup = host_sub.add_parser("setup", help="Install or upgrade host CLIs, broker, user plugins, and reserve config.")
    _add_host_setup_flags(host_setup)
    host_setup.add_argument("--dry-run", action="store_true", default=False, help="Plan actions without mutating the host.")
    host_setup.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    # Per-repo subcommands
    repo_parser = subparsers.add_parser(
        "repo",
        help="Inspect, render, or initialize per-repository policy and inspect local .git/ state.",
    )
    repo_sub = repo_parser.add_subparsers(dest="repo_command", required=True)

    repo_check = repo_sub.add_parser("check", help="Read-only inspection of tracked repo settings and local .git/ state.")
    repo_check.add_argument("--repo", default=None, help="Target Git repository path (default: current Git top-level).")
    repo_check.add_argument("--strict", action="store_true", default=False, help="Treat warnings as failures.")
    repo_check.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    repo_init = repo_sub.add_parser("init", help="Insert/update managed AGENTS.md block, CLAUDE.md symlink, and optional gardenia.toml.")
    _add_repo_init_flags(repo_init)
    repo_init.add_argument(
        "--save-config",
        action="store_true",
        default=False,
        help="Persist resolved profile settings to gardenia.toml.",
    )
    repo_init.add_argument("--dry-run", action="store_true", default=False, help="Plan edits without writing files.")
    repo_init.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    repo_render = repo_sub.add_parser("render", help="Print the rendered managed AGENTS.md block without modifying files.")
    _add_profile_flags(repo_render)
    repo_render.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    # Multi-repository fleet subcommands
    repos_parser = subparsers.add_parser(
        "repos",
        help="Manage the host repository registry and run fleet checks or isolated-worktree upgrade sweeps.",
    )
    repos_sub = repos_parser.add_subparsers(dest="repos_command", required=True)

    repos_list = repos_sub.add_parser("list", help="List registered (and optionally discovered) managed repositories.")
    repos_list.add_argument("--root", default=None, help="Optional workspace root to scan read-only for additional managed repos.")
    repos_list.add_argument("--max-depth", type=int, default=2, help="Maximum directory depth when scanning --root (default: 2).")
    repos_list.add_argument("--strict", action="store_true", default=False, help="Exit 1 if any listed repo is missing, non-primary, unmanaged, or out of sync.")
    repos_list.add_argument("--json", action="store_true", default=False, help="Emit gardenia-repos-list-v1 JSON.")

    repos_add = repos_sub.add_parser("add", help="Register one or more primary Git repositories in repos.toml.")
    repos_add.add_argument("paths", nargs="*", metavar="PATH", help="Repository path(s) to register (default: current directory).")
    repos_add.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    repos_remove = repos_sub.add_parser("remove", help="Remove repository path(s) from repos.toml idempotently.")
    repos_remove.add_argument("paths", nargs="+", metavar="PATH", help="Repository path(s) to remove.")
    repos_remove.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    repos_scan = repos_sub.add_parser("scan", help="Discover primary gardenia-managed Git repositories under --root and register them.")
    repos_scan.add_argument("--root", required=True, help="Root directory to walk for managed Git repositories.")
    repos_scan.add_argument("--max-depth", type=int, default=2, help="Maximum directory depth under --root (default: 2).")
    repos_scan.add_argument("--dry-run", action="store_true", default=False, help="Discover repositories without modifying repos.toml.")
    repos_scan.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    repos_prune = repos_sub.add_parser("prune", help="Remove stale, non-Git, or linked-worktree entries from repos.toml.")
    repos_prune.add_argument("--dry-run", action="store_true", default=False, help="Report entries that would be removed without modifying repos.toml.")
    repos_prune.add_argument("--json", action="store_true", default=False, help="Emit machine-readable JSON.")

    repos_check = repos_sub.add_parser("check", help="Run read-only gardenia repo check across all target repositories.")
    repos_check.add_argument("--root", default=None, help="Optional workspace root to include in discovery.")
    repos_check.add_argument("--repo", dest="repos", action="append", default=None, help="Explicit target repository path (repeatable; overrides registry).")
    repos_check.add_argument("--max-depth", type=int, default=2, help="Maximum directory depth when scanning --root (default: 2).")
    repos_check.add_argument("--strict", action="store_true", default=False, help="Treat warnings as failures.")
    repos_check.add_argument("--json", action="store_true", default=False, help="Emit gardenia-repos-check-v1 JSON.")

    repos_upgrade = repos_sub.add_parser(
        "upgrade",
        help="Run isolated-worktree policy sync, lock/dependency upgrades, and validation gates across target repositories.",
    )
    repos_upgrade.add_argument("--root", default=None, help="Optional workspace root to include in discovery.")
    repos_upgrade.add_argument("--repo", dest="repos", action="append", default=None, help="Explicit target repository path (repeatable; overrides registry).")
    repos_upgrade.add_argument("--max-depth", type=int, default=2, help="Maximum directory depth when scanning --root (default: 2).")
    repos_upgrade.add_argument("--package", dest="packages", action="append", default=None, help="Specific dependency package name to upgrade (repeatable).")

    sync_group = repos_upgrade.add_mutually_exclusive_group()
    sync_group.add_argument(
        "--sync-policy",
        dest="sync_policy",
        action="store_true",
        default=True,
        help="Refresh AGENTS.md/CLAUDE.md via gardenia repo init inside the isolated worktree (default).",
    )
    sync_group.add_argument(
        "--no-sync-policy",
        dest="sync_policy",
        action="store_false",
        help="Skip AGENTS.md/CLAUDE.md synchronization.",
    )

    locks_group = repos_upgrade.add_mutually_exclusive_group()
    locks_group.add_argument(
        "--upgrade-locks",
        dest="upgrade_locks",
        action="store_true",
        default=True,
        help="Refresh uv.lock/Cargo.lock and upgrade test-venv dependencies for pyproject.toml repos (default).",
    )
    locks_group.add_argument(
        "--no-upgrade-locks",
        dest="upgrade_locks",
        action="store_false",
        help=(
            "Skip lockfile and dependency upgrades (test venvs are still provisioned when the gate runs). "
            "With policy sync, also skip the gate when nothing changed or only managed policy or docs-exempt files changed."
        ),
    )

    repos_upgrade.add_argument(
        "--land",
        action="store_true",
        default=False,
        help=(
            "Commit verified updates on an upgrade branch, open tracking issue + PR, and land via agc land "
            "(or gh pr merge for pure policy syncs, docs-exempt changes, or repositories without agc)."
        ),
    )
    repos_upgrade.add_argument(
        "--file-issues",
        action="store_true",
        default=False,
        help="Open (or reuse an existing open) GitHub issue when a repository gate fails.",
    )
    repos_upgrade.add_argument(
        "--gate-timeout",
        type=float,
        default=GATE_TIMEOUT_SECONDS,
        help=(
            "Timeout in seconds for each repository gate or agc land command "
            f"(default: {int(GATE_TIMEOUT_SECONDS)})."
        ),
    )
    repos_upgrade.add_argument("--worktree-root", default=None, help="Base directory for temporary isolated worktrees (default: /var/tmp or system temp dir).")
    repos_upgrade.add_argument("--log-dir", default=None, help="Directory for persisted failure logs (default: $GARDENIA_LOG_DIR or ~/.local/state/gardenia/logs).")
    repos_upgrade.add_argument("--dry-run", action="store_true", default=False, help="Inspect targets and print planned steps without creating worktrees or running gates.")
    repos_upgrade.add_argument("--json", action="store_true", default=False, help="Emit gardenia-repos-upgrade-v1 JSON.")

    return parser


def _format_findings_human(findings: list[dict[str, Any]]) -> list[str]:
    if not findings:
        return ["Findings: none"]
    lines = ["Findings:"]
    for item in findings:
        lines.append(f"  [{item['scope']}][{item['severity']}] {item['component']}: {item['message']}")
        if item.get("remediation"):
            lines.append(f"    remediation: {item['remediation']}")
    return lines


def _format_host_human(host: dict[str, Any]) -> list[str]:
    lines = [f"Host (workstation: {host['platform']}):"]
    for pkg, info in host["clis"].items():
        ver = info["version"] or "-"
        lines.append(f"  CLI {info['binary']} ({pkg}): {info['status']} ({ver})")
    for pkg, info in host["leftover_clis"].items():
        owner = f"managed by {' and '.join(info['installers'])}" if info["installers"] else "not managed by uv or pipx"
        lines.append(f"  Leftover CLI {info['binary']} ({pkg}): {info['version'] or '-'} at {info['path']} ({owner})")
        calling = leftover_plugin_labels(pkg, info["plugins"])
        if calling:
            lines.append(f"    {pkg} plugin still runs it on: {', '.join(calling)}")
    broker = host["broker"]
    broker_detail = broker.get("reason") or broker["mode"] or broker["status"]
    lines.append(f"  AGCoord broker: {broker['status']} ({broker_detail})")
    mux = host.get("multiplexer")
    if isinstance(mux, dict):
        if mux["status"] == "skipped":
            mux_detail = mux.get("reason") or "skipped"
            lines.append(f"  Multiplexer: {mux['status']} ({mux_detail})")
        else:
            mux_detail = mux.get("version") or mux.get("reason") or "-"
            lines.append(f"  Multiplexer {mux['binary']}: {mux['status']} ({mux_detail})")
    channels = [
        f"{pkg}={info['channel']}" + (f" ({info['wanted_tag'] or 'unknown'})" if info["channel"] == RELEASE_CHANNEL else "")
        for pkg, info in host["plugins"].items()
    ]
    lines.append(f"  Plugin channels: {', '.join(channels)}")
    if host["clients"]:
        for client, cinfo in host["clients"].items():
            if not cinfo["installed"]:
                lines.append(f"  Client {client}: not installed")
                continue
            parts = []
            for pkg, pinfo in cinfo.get("plugins", {}).items():
                if pinfo.get("status") == "skipped":
                    parts.append(f"{pkg}=skipped")
                elif not pinfo.get("installed"):
                    parts.append(f"{pkg}=missing")
                elif not pinfo.get("enabled"):
                    parts.append(f"{pkg}=disabled")
                else:
                    parts.append(f"{pkg}={pinfo.get('version') or 'ok'}")
            lines.append(f"  Client {client}: {', '.join(parts) if parts else 'error'}")
    else:
        lines.append("  Clients: none detected")
    if host["config"]["exists"]:
        config = host["config"]
        lines.append(
            f"  Host gardenia config: {config['path']} "
            f"(tools: {', '.join(config['user_tools']) or 'none'}; plugins: {', '.join(config['user_plugins']) or 'none'})"
        )
    cfg = host["agroute_config"]
    if not cfg["exists"]:
        lines.append(f"  Host agroute config: not present ({cfg['path']})")
    elif cfg["valid"]:
        agents_str = ", ".join(sorted(cfg["agents"].keys())) or "none"
        lines.append(f"  Host agroute config: valid ({cfg['path']}; agents: {agents_str})")
    else:
        lines.append(f"  Host agroute config: invalid ({cfg['path']})")
    return lines


def _format_repo_human(repo: dict[str, Any]) -> list[str]:
    tracked = repo["tracked"]
    local = repo["local_state"]
    lines = [f"Repository ({tracked['root']}):"]
    wt_label = "linked worktree" if tracked["is_linked_worktree"] else "primary checkout"
    if tracked["stealth"]:
        wt_label += ", stealth profile"
    lines.append(f"  Tracked settings ({wt_label}):")
    cfg = tracked["config"]
    lines.append(f"    config: {cfg['source']} ({'valid' if cfg['valid'] else 'invalid'})")
    amd = tracked["agents_md"]
    if tracked["stealth"]:
        amd_status = "not managed (stealth)"
    elif not amd["exists"]:
        amd_status = "missing"
    elif amd["block_malformed"]:
        amd_status = "malformed markers"
    elif not amd["has_managed_block"]:
        amd_status = "present (no managed block)"
    elif amd["in_sync"]:
        amd_status = "in sync"
    else:
        amd_status = "out of sync"
    lines.append(f"    AGENTS.md: {amd_status}")
    for name, state in tracked["sibling_blocks"].items():
        if tracked["stealth"]:
            block_status = "not managed (stealth)"
        elif state["malformed"]:
            block_status = "malformed markers"
        else:
            block_status = "present" if state["present"] else "missing"
        lines.append(f"    AGENTS.md {name} block: {block_status}")
    lines.append(f"    CLAUDE.md: {tracked['claude_md']['status']}")
    lines.append(f"  Local per-clone .git/ state ({local['git_common_dir']}):")
    hh = local["howhard_store"]
    hh_note = "present" if hh["exists"] else "not initialized"
    if hh["has_legacy_loose_json"]:
        hh_note += f" (legacy loose JSON: {hh['legacy_requests_json_count']} requests, {hh['legacy_decisions_json_count']} decisions)"
    lines.append(f"    howhard store: {hh_note}")
    ar = local["agroute_store"]
    ar_note = "present" if ar["exists"] else "not initialized"
    if ar["prices_pending_checked"]:
        ar_note += f" (pending prices: {ar['pending_price_count']})"
    lines.append(f"    agroute store: {ar_note}")
    return lines


def _split_windows_command(command: str) -> list[str]:
    """Tokenize a PowerShell/Windows command string without treating backslashes as escapes."""

    tokens: list[str] = []
    current: list[str] = []
    in_token = False
    quote: str | None = None
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and command[i + 1] == "'":
                    current.append("'")
                    i += 2
                    continue
                quote = None
            else:
                current.append(ch)
        elif quote == '"':
            if ch == '"':
                quote = None
            else:
                current.append(ch)
        elif ch.isspace():
            if in_token:
                tokens.append("".join(current))
                current.clear()
                in_token = False
        elif ch in ("'", '"'):
            quote = ch
            in_token = True
        else:
            current.append(ch)
            in_token = True
        i += 1
    if in_token:
        tokens.append("".join(current))
    return tokens


def _is_plugin_disable_command(command: str, *, platform: str | None = None) -> bool:
    if is_windows(platform):
        tokens = _split_windows_command(command)
        if tokens and tokens[0] == "&":
            tokens = tokens[1:]
        elif tokens and tokens[0].startswith("&"):
            tokens = [tokens[0][1:], *tokens[1:]]
        return tokens[1:3] == ["plugin", "disable"]
    try:
        return shlex.split(command)[1:3] == ["plugin", "disable"]
    except ValueError:
        return False


def _format_actions_human(
    title: str, actions: list[dict[str, Any]], *, dry_run: bool, platform: str | None = None
) -> list[str]:
    prefix = "[dry-run] " if dry_run else ""
    lines = [f"{prefix}{title}:"]
    for action in actions:
        status = action["status"]
        line = f"  [{status}] {action['component']}: {action['description']}"
        if action.get("command"):
            line += f"\n    $ {format_shell_command(action['command'], platform=platform)}"
        elif action.get("path"):
            line += f" ({action['path']})"
        lines.append(line)
        if action.get("recovery"):
            instruction = "Run 'gardenia host setup' again, or run what is left:"
            if any(_is_plugin_disable_command(command, platform=platform) for command in action["recovery"]):
                instruction = "Run what is left; another setup run would leave the plugin enabled:"
            lines.append(f"    This step failed. {instruction}")
            lines.extend(f"    $ {command}" for command in action["recovery"])
    return lines


def _format_repos_list_human(res: dict[str, Any]) -> list[str]:
    lines = [f"Host repository registry ({res['registry_path']}):"]
    if not res["repos"]:
        lines.append("  (no repositories)")
        return lines
    for item in res["repos"]:
        tags: list[str] = []
        tags.append("registered" if item["registered"] else "discovered")
        if not item["exists"]:
            tags.append("missing")
        elif not item["is_git_repo"]:
            tags.append("not-git")
        else:
            if item["is_linked_worktree"]:
                tags.append("linked-worktree")
            tags.append(f"branch={item['branch']}")
            tags.append("clean" if item["clean"] else "dirty")
            tags.append("managed" if item["managed"] else "unmanaged")
            if item["agents_md_in_sync"] is True:
                tags.append("agents=in-sync")
            elif item["agents_md_in_sync"] is False:
                tags.append("agents=out-of-sync")
        lines.append(f"  {item['name']} ({item['path']}): {', '.join(tags)}")
    summary = res["summary"]
    lines.append(
        f"Summary: total={summary['total']}, registered={summary['registered']}, "
        f"managed={summary['managed']}, in_sync={summary['in_sync']}, issues={summary['issues']}"
    )
    return lines


def _format_repos_check_human(res: dict[str, Any]) -> list[str]:
    lines = [f"Fleet check ({res['summary']['total']} repositories):"]
    for item in res["repos"]:
        status = "ok" if item["ok"] else "fail"
        counts = item["counts"]
        lines.append(
            f"  [{status}] {item['name']} ({item['path']}): "
            f"{counts['errors']} error(s), {counts['warnings']} warning(s)"
        )
        for finding in item["findings"]:
            if finding["severity"] in ("error", "warning"):
                lines.append(f"    [{finding['severity']}] {finding['component']}: {finding['message']}")
    summary = res["summary"]
    lines.append(
        f"Summary: ok={summary['ok']}/{summary['total']}, failed={summary['failed']}, "
        f"errors={summary['errors']}, warnings={summary['warnings']}"
    )
    return lines


def _format_repos_upgrade_human(res: dict[str, Any]) -> list[str]:
    prefix = "[dry-run] " if res["dry_run"] else ""
    lines = [f"{prefix}Fleet upgrade ({res['summary']['total']} repositories):"]
    for item in res["repos"]:
        detail_parts: list[str] = []
        if item.get("changed_files"):
            detail_parts.append(f"changed={len(item['changed_files'])}")
        if item.get("pr_url"):
            detail_parts.append(f"pr={item['pr_url']}")
        if item.get("issue_url"):
            detail_parts.append(f"issue={item['issue_url']}")
        if item.get("log_path"):
            detail_parts.append(f"log={item['log_path']}")
        if item.get("planned_steps"):
            detail_parts.append(f"steps={','.join(item['planned_steps'])}")
        if item.get("error"):
            detail_parts.append(f"error={item['error']}")
        suffix = f" ({'; '.join(detail_parts)})" if detail_parts else ""
        lines.append(f"  [{item['status']}] {item['name']} ({item['path']}){suffix}")
    s = res["summary"]
    lines.append(
        f"Summary: total={s['total']}, up_to_date={s['up_to_date']}, "
        f"changes_verified={s['changes_verified']}, landed={s['landed']}, "
        f"gate_failed={s['gate_failed']}, error={s['error']}"
    )
    return lines


def _emit_json(payload: dict[str, Any]) -> None:
    clean = {k: v for k, v in payload.items() if not k.startswith("_")}
    print(json.dumps(clean, indent=2))


def _host_options(args: argparse.Namespace) -> dict[str, Any]:
    return dict(
        clients=parse_clients_arg(args.clients),
        installer=args.installer,
        broker=args.broker,
        force_broker=args.force_broker,
        upgrade=args.upgrade,
        reserve_pct=args.reserve_pct,
        host_reserve_credit=args.host_reserve_credit,
        min_remaining_credit=args.min_remaining_credit,
        overwrite_config=args.overwrite_config,
        with_agcoord=args.with_agcoord,
    )


def _repo_options(args: argparse.Namespace) -> dict[str, Any]:
    return dict(
        repo_path=args.repo,
        gate=args.gate,
        claude_symlink=args.claude_symlink,
        tools=_selected_tools(args),
        add_tools=args.add_tools,
        param_args=args.params,
        stealth=args.stealth,
        force_claude_symlink=args.force_claude_symlink,
        save_config=args.save_config,
        allow_worktree=args.allow_worktree,
        register=args.register,
    )


def _onboard(args: argparse.Namespace) -> dict[str, Any]:
    info = resolve_git_repo(args.repo) if args.repo is not None else try_resolve_git_repo(None)
    options = _repo_options(args)
    repo = None
    if info is not None:
        cfg = load_repo_config(info.root, info.git_common_dir)
        options["repo_path"] = info.root
        options["validate_existing_markers"] = True
        if args.save_config is None:
            options["save_config"] = not (args.stealth or cfg["stealth"] or cfg["source"] == "pyproject.toml")
        if cfg["source"] == "defaults":
            if args.gate is None:
                options["gate"] = detect_default_gate(info.root)
            if options["tools"] is None and not args.add_tools and not (sys.platform.startswith("linux") or args.with_agcoord):
                options["tools"] = ["agrein", "agroute"]
            params = args.params or []
            if not (info.root / "CHANGELOG.md").is_file() and not any(p.startswith("gardenia.changelog=") for p in params):
                options["param_args"] = [*params, "gardenia.changelog=false"]
        # Validate repo edits before host installation. Re-resolve plugins after installation.
        repo = init_repo(**options, dry_run=args.dry_run or not args.skip_host)

    host = None
    if not args.skip_host:
        host_options = _host_options(args)
        reserves = (args.reserve_pct, args.host_reserve_credit, args.min_remaining_credit)
        if not args.no_default_reserves and reserves == (None, None, None) and not effective_agroute_config_path().exists():
            host_options.update(reserve_pct=5.0, host_reserve_credit=20.0, min_remaining_credit=5.0)
        # setup_host builds and validates its entire plan before executing its first action.
        host = setup_host(**host_options, dry_run=args.dry_run, validate_existing_config=True)

    ok = host is None or host["ok"]
    if repo is not None and host is not None and not args.dry_run:
        repo = init_repo(**options) if ok else None
    return {
        "format": "gardenia-init-v1", "version": __version__, "ok": ok, "dry_run": args.dry_run,
        "host": host, "repo": repo,
        "warnings": [warning for phase in (host, repo) if phase for warning in phase.get("warnings", [])],
    }


def _format_init_human(result: dict[str, Any]) -> list[str]:
    host, repo = result["host"], result["repo"]
    dry_run = result["dry_run"]
    lines = _format_actions_human("Host setup", host["actions"], dry_run=dry_run) if host else ["Host setup skipped."]
    if repo:
        lines.extend(_format_actions_human(f"Repository init ({repo['root']})", repo["actions"], dry_run=dry_run))
        tools = ["agroute (includes howhard)" if name == "agroute" else name for name in repo["profile"]["tools"]]
        lines.append("Repository tools: " + (", ".join(tools) or "none"))
    elif result["ok"]:
        lines.append("Run gardenia init inside a Git repository to set it up.")
        if host:
            lines.append("Host routing: agroute (includes howhard)")
    else:
        lines.append("Repository setup skipped because host setup failed.")
    lines.extend(f"Warning: {warning}" for warning in result["warnings"])
    if result["ok"] and not dry_run:
        lines.append("Next steps: Open claude, codex, or agy in your initialized repository. "
                     "Run gardenia check to verify setup.")
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    want_json = bool(getattr(args, "json", False))

    try:
        if args.command is None:
            print("Set up your coding agents and their repository workflow.\n"
                  "  gardenia init      Set up this workstation and repository\n"
                  "  gardenia check     Verify setup\n"
                  "  agr tui / agc tui  Watch routing and jobs\n"
                  "  gardenia host      Manage this workstation\n"
                  "  gardenia repo      Manage one repository\n"
                  "  gardenia repos     Manage registered repositories\n"
                  "  gardenia --help    Explore commands and options")
            return 0

        if args.command == "init":
            res = _onboard(args)
            if want_json:
                _emit_json(res)
            else:
                print("\n".join(_format_init_human(res)))
            return 0 if res["ok"] else 1

        if args.command == "check":
            clients = parse_clients_arg(args.clients)
            host_res = check_host(
                clients=clients,
                with_agcoord=args.with_agcoord,
                strict=args.strict,
            )
            all_findings: list[Finding] = list(host_res["_findings"])
            repo_payload: dict[str, Any] | None = None
            if args.repo is not None or try_resolve_git_repo(None) is not None:
                repo_res = check_repo(args.repo, strict=args.strict)
                repo_payload = repo_res["repo"]
                all_findings.extend(repo_res["_findings"])
                tracked = repo_payload["tracked"]
                config = tracked["config"]
                if config["valid"]:
                    tools = config["values"]["tools"]
                    builtin = [name for name in tools if name in BUILTIN_SIBLING_TOOLS]
                    tools = [name for name in tools if name not in BUILTIN_SIBLING_TOOLS]
                    params = config["values"]["params"]
                    inventory = HostInventory()
                    tool_findings: list[Finding] = []
                    if tools:
                        tool_findings = verify_repo_tools(
                            tools,
                            inventory,
                            repo_root=Path(tracked["root"]),
                            stealth=tracked["stealth"],
                            clients=clients,
                            with_agcoord=args.with_agcoord,
                            params=params,
                        )
                    tool_findings += verify_builtin_blocks(
                        builtin,
                        inventory,
                        repo_root=Path(tracked["root"]),
                        stealth=tracked["stealth"],
                        params=params,
                    )
                    all_findings.extend(f for f in tool_findings if f not in all_findings)

            ok = compute_ok(all_findings, strict=args.strict)
            payload = {
                "format": CHECK_FORMAT,
                "version": __version__,
                "ok": ok,
                "strict": args.strict,
                "host": host_res["host"],
                "repo": repo_payload,
                "findings": [f.to_dict() for f in all_findings],
            }
            if want_json:
                _emit_json(payload)
            else:
                lines = _format_host_human(payload["host"])
                if repo_payload is not None:
                    lines.append("")
                    lines.extend(_format_repo_human(repo_payload))
                else:
                    lines.append("")
                    lines.append("Repository: skipped (current directory is not inside a Git repository)")
                lines.append("")
                lines.extend(_format_findings_human(payload["findings"]))
                print("\n".join(lines))
            return 0 if ok else 1

        if args.command == "host":
            if args.host_command == "check":
                res = check_host(
                    clients=parse_clients_arg(args.clients),
                    with_agcoord=args.with_agcoord,
                    strict=args.strict,
                )
                if want_json:
                    _emit_json(res)
                else:
                    lines = _format_host_human(res["host"])
                    lines.append("")
                    lines.extend(_format_findings_human(res["findings"]))
                    print("\n".join(lines))
                return 0 if res["ok"] else 1

            if args.host_command == "setup":
                res = setup_host(**_host_options(args), dry_run=args.dry_run)
                if want_json:
                    _emit_json(res)
                else:
                    lines = _format_actions_human("Host setup", res["actions"], dry_run=args.dry_run)
                    print("\n".join(lines))
                return 0 if res["ok"] else 1

        if args.command == "repo":
            if args.repo_command == "check":
                res = check_repo(args.repo, strict=args.strict)
                if want_json:
                    _emit_json(res)
                else:
                    lines = _format_repo_human(res["repo"])
                    lines.append("")
                    lines.extend(_format_findings_human(res["findings"]))
                    print("\n".join(lines))
                return 0 if res["ok"] else 1

            if args.repo_command == "render":
                res = render_repo(
                    repo_path=args.repo,
                    gate=args.gate,
                    claude_symlink=args.claude_symlink,
                    tools=_selected_tools(args),
                    add_tools=args.add_tools,
                    param_args=args.params,
                )
                if want_json:
                    _emit_json(res)
                else:
                    for warning in res["warnings"]:
                        print(f"warning: {warning}", file=sys.stderr)
                    print(res["managed_block"])
                return 0

            if args.repo_command == "init":
                res = init_repo(**_repo_options(args), dry_run=args.dry_run)
                if want_json:
                    _emit_json(res)
                else:
                    lines = _format_actions_human(f"Repository init ({res['root']})", res["actions"], dry_run=args.dry_run)
                    print("\n".join(lines))
                return 0 if res["ok"] else 1

        if args.command == "repos":
            if args.repos_command == "list":
                res = list_repos(root=args.root, max_depth=args.max_depth, strict=args.strict)
                if want_json:
                    _emit_json(res)
                else:
                    print("\n".join(_format_repos_list_human(res)))
                return 0 if res["ok"] else 1

            if args.repos_command == "add":
                res = add_repos(args.paths)
                if want_json:
                    _emit_json(res)
                else:
                    print(
                        f"Registry ({res['registry_path']}): added {len(res['added'])}, "
                        f"already registered {len(res['already_registered'])}, total {len(res['repos'])}."
                    )
                return 0

            if args.repos_command == "remove":
                res = remove_repos(args.paths)
                if want_json:
                    _emit_json(res)
                else:
                    print(
                        f"Registry ({res['registry_path']}): removed {len(res['removed'])}, "
                        f"not found {len(res['not_found'])}, total {len(res['repos'])}."
                    )
                return 0

            if args.repos_command == "scan":
                res = scan_repos(root=args.root, max_depth=args.max_depth, dry_run=args.dry_run)
                if want_json:
                    _emit_json(res)
                else:
                    prefix = "[dry-run] " if args.dry_run else ""
                    print(
                        f"{prefix}Scan ({res['root']}): discovered {len(res['discovered'])}, "
                        f"added {len(res['added'])}, already registered {len(res['already_registered'])}, "
                        f"total {len(res['repos'])}."
                    )
                return 0

            if args.repos_command == "prune":
                res = prune_repos(dry_run=args.dry_run)
                if want_json:
                    _emit_json(res)
                else:
                    prefix = "[dry-run] " if args.dry_run else ""
                    print(
                        f"{prefix}Prune ({res['registry_path']}): removed {len(res['removed'])}, "
                        f"kept {len(res['kept'])}."
                    )
                return 0

            if args.repos_command == "check":
                res = check_repos(
                    repos=args.repos,
                    root=args.root,
                    max_depth=args.max_depth,
                    strict=args.strict,
                )
                if want_json:
                    _emit_json(res)
                else:
                    print("\n".join(_format_repos_check_human(res)))
                return 0 if res["ok"] else 1

            if args.repos_command == "upgrade":
                res = upgrade_repos(
                    repos=args.repos,
                    root=args.root,
                    max_depth=args.max_depth,
                    packages=args.packages,
                    sync_policy=args.sync_policy,
                    upgrade_locks=args.upgrade_locks,
                    land=args.land,
                    file_issues=args.file_issues,
                    gate_timeout=args.gate_timeout,
                    worktree_root=args.worktree_root,
                    log_dir=args.log_dir,
                    dry_run=args.dry_run,
                )
                if want_json:
                    _emit_json(res)
                else:
                    print("\n".join(_format_repos_upgrade_human(res)))
                return 0 if res["ok"] else 1

    except GardeniaError as exc:
        if want_json:
            print(json.dumps({"ok": False, "error": exc.message, "exit_code": exc.exit_code}, indent=2))
        else:
            print(f"error: {exc.message}", file=sys.stderr)
        return exc.exit_code

    return 2
