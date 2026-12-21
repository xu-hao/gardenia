"""`docs/conf.py` gives Sphinx the version of the checkout that it builds."""

from __future__ import annotations

from pathlib import Path
import runpy
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_docs_show_the_version_of_the_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The version comes from src/gardenia/__init__.py, not from the gardenia installed in the Python that runs Sphinx."""

    conf = tmp_path / "docs" / "conf.py"
    conf.parent.mkdir()
    shutil.copy(ROOT / "docs" / "conf.py", conf)
    init = tmp_path / "src" / "gardenia" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text('"""Gardenia."""\n\n__version__ = "9.9.9"\n', encoding="utf-8")
    # Sphinx runs conf.py as a script in the configuration directory.
    monkeypatch.chdir(conf.parent)

    settings = runpy.run_path(str(conf))

    assert (settings["release"], settings["version"]) == ("9.9.9", "9.9.9")
