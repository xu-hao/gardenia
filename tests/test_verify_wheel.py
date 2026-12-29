"""`scripts/verify-wheel.py` judges the archives in `dist/` against the checkout that it runs in."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from types import ModuleType
import zipfile

import pytest

from conftest import make_isolated_env
import gardenia

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify-wheel.py"
# The files whose presence the script checks in the sdist, besides src/gardenia/__init__.py.
SDIST_FILES = (
    "README.md",
    "LICENSE",
    "CHANGELOG.md",
    "AGENTS.md",
    "gardenia.toml",
    "pyproject.toml",
    "docs/assets/gardenia.svg",
    "tests/conftest.py",
)


def _record_hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def make_checkout(
    tmp_path: Path, version: str, *, private: str | None = None, env_dump: Path | None = None
) -> Path:
    """Write a checkout of gardenia at `version`, with the sdist and wheel that a build of it makes in `dist/`.

    Everyone can read every member of both archives, except where `private` says: `"wheel"` and `"sdist"` give the
    files of that archive mode 0600, and `"sdist directory"` gives the sdist's top directory mode 0700. When
    `env_dump` is set, the built wheel's `repo render` command writes its observed `os.environ` there as JSON.
    """

    checkout = tmp_path / "checkout"
    package = checkout / "src" / "gardenia"
    package.mkdir(parents=True)
    modules: dict[str, bytes] = {}
    for source in sorted((ROOT / "src" / "gardenia").glob("*.py")):
        text = source.read_text(encoding="utf-8")
        if source.name == "__init__.py":
            text, count = re.subn(r'^__version__ = ".*"$', f'__version__ = "{version}"', text, flags=re.MULTILINE)
            assert count == 1
        if env_dump is not None and source.name == "cli.py":
            text += (
                "\n_orig_main = main\n"
                "def main(argv=None):\n"
                "    import json as _json, os as _os, sys as _sys\n"
                "    args = _sys.argv[1:] if argv is None else list(argv)\n"
                "    if args[:2] == ['repo', 'render']:\n"
                f"        with open({str(env_dump)!r}, 'w', encoding='utf-8') as _fh:\n"
                "            _json.dump(dict(_os.environ), _fh)\n"
                "    return _orig_main(argv)\n"
            )
        (package / source.name).write_text(text, encoding="utf-8")
        modules[f"gardenia/{source.name}"] = text.encode("utf-8")

    dist = checkout / "dist"
    dist.mkdir()
    dist_info = f"gardenia-{version}.dist-info"
    files = dict(modules)
    files[f"{dist_info}/METADATA"] = f"Metadata-Version: 2.4\nName: gardenia\nVersion: {version}\n".encode("utf-8")
    files[f"{dist_info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[f"{dist_info}/entry_points.txt"] = b"[console_scripts]\ngardenia=gardenia.cli:main\n"
    record = "".join(f"{name},{_record_hash(data)},{len(data)}\n" for name, data in files.items())
    files[f"{dist_info}/RECORD"] = f"{record}{dist_info}/RECORD,,\n".encode("utf-8")
    wheel_mode = 0o600 if private == "wheel" else 0o644
    with zipfile.ZipFile(dist / f"gardenia-{version}-py3-none-any.whl", "w") as wheel:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o100000 | wheel_mode) << 16
            wheel.writestr(info, data)

    top = f"gardenia-{version}"
    sdist_mode = 0o600 if private == "sdist" else 0o644
    with tarfile.open(dist / f"{top}.tar.gz", "w:gz") as sdist:
        directory = tarfile.TarInfo(top)
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o700 if private == "sdist directory" else 0o755
        sdist.addfile(directory)
        members = {name: (ROOT / name).read_bytes() for name in SDIST_FILES}
        members["src/gardenia/__init__.py"] = modules["gardenia/__init__.py"]
        for name, data in members.items():
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size = len(data)
            info.mode = sdist_mode
            sdist.addfile(info, io.BytesIO(data))
    return checkout


def run_check(checkout: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env, _home, _bin_dir = make_isolated_env(tmp_path)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INDEX"] = "1"
    return subprocess.run([sys.executable, str(SCRIPT)], cwd=checkout, env=env, capture_output=True, text=True)


def test_expects_the_version_of_the_checkout_that_it_runs_in(tmp_path: Path) -> None:
    """The version comes from the checkout, not from the gardenia installed in the Python that runs the check."""

    checkout = make_checkout(tmp_path, "9.9.9")

    result = run_check(checkout, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[-1] == "Verified gardenia 9.9.9 sdist and clean installed wheel"


@pytest.mark.parametrize(
    ("private", "archive", "member"),
    [
        ("wheel", "gardenia-{v}-py3-none-any.whl", "gardenia/cli.py (0600)"),
        ("sdist", "gardenia-{v}.tar.gz", "gardenia-{v}/README.md (0600)"),
        ("sdist directory", "gardenia-{v}.tar.gz", "gardenia-{v} (0700)"),
    ],
    ids=["wheel", "sdist", "sdist directory"],
)
def test_refuses_an_archive_with_files_that_others_cannot_read(
    tmp_path: Path, private: str, archive: str, member: str
) -> None:
    version = gardenia.__version__
    checkout = make_checkout(tmp_path, version, private=private)

    result = run_check(checkout, tmp_path)

    assert result.returncode != 0, result.stdout
    refusal = f"Files in {Path('dist') / archive.format(v=version)} that others cannot read: "
    lines = [line for line in result.stderr.splitlines() if refusal in line]
    assert len(lines) == 1, result.stderr
    assert member.format(v=version) in lines[0].split(refusal, 1)[1].split(", ")


def _load_verify_wheel_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gardenia_verify_wheel", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_venv_executables_resolve_portably(tmp_path: Path) -> None:
    mod = _load_verify_wheel_module()
    venv_dir = tmp_path / "venv"

    assert mod.venv_executables(venv_dir, platform="linux") == (
        venv_dir / "bin" / "python",
        venv_dir / "bin" / "gardenia",
    )
    assert mod.venv_executables(venv_dir, platform="win32") == (
        venv_dir / "Scripts" / "python.exe",
        venv_dir / "Scripts" / "gardenia.exe",
    )


def test_isolated_render_env_is_hermetic_on_posix_and_windows(tmp_path: Path) -> None:
    mod = _load_verify_wheel_module()
    posix_home = tmp_path / "posix-home"
    assert mod.isolated_render_env(posix_home, platform="linux") == {
        "HOME": str(posix_home),
        "PATH": str(posix_home),
    }

    win_home = tmp_path / "win-home"
    full_base_env = {
        "SYSTEMROOT": r"C:\Windows",
        "WINDIR": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "HOMEDRIVE": "C:",
        "HOMEPATH": r"\Users\real",
        "USERPROFILE": r"C:\Users\real",
        "APPDATA": r"C:\Users\real\AppData\Roaming",
        "LOCALAPPDATA": r"C:\Users\real\AppData\Local",
        "TEMP": r"C:\Users\real\AppData\Local\Temp",
        "TMP": r"C:\Users\real\AppData\Local\Temp",
    }
    env = mod.isolated_render_env(win_home, platform="win32", base_env=full_base_env)

    assert env == {
        "HOME": str(win_home),
        "PATH": str(win_home),
        "USERPROFILE": str(win_home),
        "APPDATA": str(win_home / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(win_home / "AppData" / "Local"),
        "TEMP": str(win_home / "Temp"),
        "TMP": str(win_home / "Temp"),
        "SYSTEMROOT": r"C:\Windows",
        "WINDIR": r"C:\Windows",
        "COMSPEC": r"C:\Windows\System32\cmd.exe",
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    }
    assert "HOMEDRIVE" not in env and "HOMEPATH" not in env
    assert (win_home / "AppData" / "Roaming").is_dir()
    assert (win_home / "AppData" / "Local").is_dir()
    assert (win_home / "Temp").is_dir()

    # Runtime keys absent from the parent env (such as WINDIR) are omitted rather than synthesized.
    win_home_minimal = tmp_path / "win-home-minimal"
    minimal_base_env = {k: v for k, v in full_base_env.items() if k != "WINDIR"}
    minimal_env = mod.isolated_render_env(win_home_minimal, platform="win32", base_env=minimal_base_env)
    assert "WINDIR" not in minimal_env
    assert minimal_env["SYSTEMROOT"] == r"C:\Windows"
    assert minimal_env["COMSPEC"] == r"C:\Windows\System32\cmd.exe"
    assert minimal_env["PATHEXT"] == ".COM;.EXE;.BAT;.CMD"


def test_installed_wheel_render_receives_isolated_env(tmp_path: Path) -> None:
    """The installed wheel's `gardenia repo render` smoke check runs with the isolated environment, not the caller's."""

    env_dump = tmp_path / "render-env.json"
    checkout = make_checkout(tmp_path, "9.9.9", env_dump=env_dump)
    env, outer_home, _bin_dir = make_isolated_env(tmp_path)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INDEX"] = "1"
    env["HOMEDRIVE"] = "Z:"
    env["HOMEPATH"] = r"\Users\leaked"
    env["PYTHONPATH"] = str(tmp_path / "leaked-pythonpath")
    env["GARDENIA_LEAKED_TEST_VAR"] = "must-not-leak"

    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=checkout, env=env, capture_output=True, text=True)

    assert result.returncode == 0, result.stdout + result.stderr
    assert env_dump.is_file(), "installed wheel render did not execute"
    raw_child = json.loads(env_dump.read_text(encoding="utf-8"))
    child = {k.upper(): v for k, v in raw_child.items()} if sys.platform == "win32" else raw_child

    child_home = Path(child["HOME"])
    assert child_home != outer_home
    assert child_home.name == "home"
    assert child["PATH"] == child["HOME"]
    assert "GARDENIA_LEAKED_TEST_VAR" not in child
    assert "HOMEDRIVE" not in child
    assert "HOMEPATH" not in child
    assert "PYTHONPATH" not in child

    if sys.platform == "win32":
        assert child["USERPROFILE"] == child["HOME"]
        assert Path(child["APPDATA"]) == child_home / "AppData" / "Roaming"
        assert Path(child["LOCALAPPDATA"]) == child_home / "AppData" / "Local"
        assert Path(child["TEMP"]) == child_home / "Temp"
        assert Path(child["TMP"]) == child_home / "Temp"
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
            if key in env:
                assert child[key] == env[key]
