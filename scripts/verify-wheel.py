"""Verify the gardenia distributions in dist/ against the checkout in the current directory."""

from __future__ import annotations

import ast
import configparser
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from typing import Mapping
import zipfile


def checkout_version() -> str:
    """Return `__version__` from src/gardenia/__init__.py, the version that a build of this checkout stamps."""

    init = Path("src/gardenia/__init__.py")
    for node in ast.parse(init.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and [getattr(target, "id", None) for target in node.targets] == ["__version__"]:
            value = ast.literal_eval(node.value)
            assert isinstance(value, str), f"__version__ in {init} is not a string"
            return value
    raise AssertionError(f"No __version__ in {init}")


def unreadable(members: list[tuple[str, int, bool]]) -> list[str]:
    """Name, with its mode, each archive member that others cannot read; a directory also needs search permission."""

    named = []
    for name, mode, is_dir in members:
        needed = 0o005 if is_dir else 0o004
        if mode & needed != needed:
            named.append(f"{name} ({mode & 0o7777:04o})")
    return named


_WINDOWS_RUNTIME_ENV_KEYS = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")


def venv_executables(venv_dir: Path, *, platform: str = sys.platform) -> tuple[Path, Path]:
    """Return the ``(python, gardenia)`` executable paths inside ``venv_dir`` for ``platform``."""

    if platform == "win32":
        scripts = venv_dir / "Scripts"
        return scripts / "python.exe", scripts / "gardenia.exe"
    bin_dir = venv_dir / "bin"
    return bin_dir / "python", bin_dir / "gardenia"


def isolated_render_env(
    home: Path,
    *,
    platform: str = sys.platform,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a hermetic environment for the installed wheel's ``gardenia repo render`` smoke check."""

    home.mkdir(parents=True, exist_ok=True)
    render_env = {"HOME": str(home), "PATH": str(home)}
    if platform == "win32":
        appdata = home / "AppData" / "Roaming"
        localappdata = home / "AppData" / "Local"
        temp_dir = home / "Temp"
        for directory in (appdata, localappdata, temp_dir):
            directory.mkdir(parents=True, exist_ok=True)
        render_env.update(
            {
                "USERPROFILE": str(home),
                "APPDATA": str(appdata),
                "LOCALAPPDATA": str(localappdata),
                "TEMP": str(temp_dir),
                "TMP": str(temp_dir),
            }
        )
        source = os.environ if base_env is None else base_env
        for key in _WINDOWS_RUNTIME_ENV_KEYS:
            value = source.get(key)
            if value is not None:
                render_env[key] = value
    return render_env


def main() -> None:
    expected = checkout_version()
    wheel = Path("dist") / f"gardenia-{expected}-py3-none-any.whl"
    sdist = Path("dist") / f"gardenia-{expected}.tar.gz"

    assert wheel.is_file(), f"Missing wheel: {wheel}"
    assert sdist.is_file(), f"Missing sdist: {sdist}"

    with zipfile.ZipFile(wheel) as archive:
        private = unreadable([(info.filename, info.external_attr >> 16, info.is_dir()) for info in archive.infolist()])
        assert not private, f"Files in {wheel} that others cannot read: {', '.join(private)}"
        names = archive.namelist()
        for mod in (
            "__init__.py",
            "__main__.py",
            "cli.py",
            "clients.py",
            "host.py",
            "host_snippets.py",
            "models.py",
            "params.py",
            "releases.py",
            "repo.py",
            "repos.py",
            "snippets.py",
        ):
            assert f"gardenia/{mod}" in names, f"Missing module in wheel: {mod}"
        assert not any(name.startswith("tests/") for name in names), "tests/ must not be inside wheel"
        assert not any(name.startswith("scripts/") for name in names), "scripts/ must not be inside wheel"
        assert not any(name.startswith("docs/") for name in names), "docs/ must not be inside wheel"

        metadata = archive.read(f"gardenia-{expected}.dist-info/METADATA").decode("utf-8")
        assert f"Name: gardenia\n" in metadata
        assert f"Version: {expected}\n" in metadata
        runtime_deps = [
            line
            for line in metadata.splitlines()
            if line.startswith("Requires-Dist:") and "; extra ==" not in line
        ]
        assert runtime_deps == [], f"gardenia must have zero runtime dependencies: {runtime_deps}"

        # The entry points specification reads entry_points.txt as configparser does, with "=" as the only delimiter.
        entry_points = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        entry_points.optionxform = str
        entry_points.read_string(archive.read(f"gardenia-{expected}.dist-info/entry_points.txt").decode("utf-8"))
        groups = {group: dict(entry_points[group]) for group in entry_points.sections()}
        assert groups == {"console_scripts": {"gardenia": "gardenia.cli:main"}}, f"Unexpected entry points: {groups}"

    with tarfile.open(sdist) as archive:
        private = unreadable([(member.name, member.mode, member.isdir()) for member in archive.getmembers()])
        assert not private, f"Files in {sdist} that others cannot read: {', '.join(private)}"
        sdist_names = set(archive.getnames())
        for required in (
            f"gardenia-{expected}/README.md",
            f"gardenia-{expected}/LICENSE",
            f"gardenia-{expected}/CHANGELOG.md",
            f"gardenia-{expected}/AGENTS.md",
            f"gardenia-{expected}/gardenia.toml",
            f"gardenia-{expected}/pyproject.toml",
            f"gardenia-{expected}/docs/assets/gardenia.svg",
            f"gardenia-{expected}/tests/conftest.py",
            f"gardenia-{expected}/src/gardenia/__init__.py",
        ):
            assert required in sdist_names, f"Missing from sdist: {required}"

    # Install the built wheel into a clean temporary virtual environment outside the checkout.
    with tempfile.TemporaryDirectory(prefix="gardenia-wheel-") as tmpdir:
        root = Path(tmpdir)
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        venv_dir = root / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], env=env, check=True)
        venv_python, gardenia_bin = venv_executables(venv_dir)
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--quiet", "--no-deps", str(wheel.resolve())],
            cwd=root,
            env=env,
            check=True,
        )
        installed_ver = subprocess.check_output(
            [str(venv_python), "-c", "import gardenia; print(gardenia.__version__)"],
            cwd=root,
            env=env,
            text=True,
        ).strip()
        assert installed_ver == expected

        cli_version = subprocess.check_output(
            [str(gardenia_bin), "--version"],
            cwd=root,
            env=env,
            text=True,
        ).strip()
        assert cli_version == f"gardenia {expected}"

        # An isolated home and PATH keep the render from inspecting this machine's agent clients.
        render_env = isolated_render_env(root / "home")
        rendered = subprocess.check_output(
            [str(gardenia_bin), "repo", "render", "--gate", "pytest -q", "--no-tools", "--param", "gardenia.changelog=false"],
            cwd=root,
            env=render_env,
            text=True,
        )
        assert "<!-- gardenia:begin -->" in rendered
        assert "<!-- gardenia:end -->" in rendered
        assert "Run `pytest -q` before every merge, and merge via the forge only after it passes." in rendered
        assert "CHANGELOG.md" not in rendered

    print(f"Verified gardenia {expected} sdist and clean installed wheel")


if __name__ == "__main__":
    main()
