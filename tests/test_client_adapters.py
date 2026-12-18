"""The client adapter boundary: one adapter per client, and no client-name comparison outside the adapters."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import gardenia
from gardenia.clients import ADAPTERS
from gardenia.models import SUPPORTED_CLIENTS

SOURCE_DIR = Path(gardenia.__file__).resolve().parent
ADAPTER_MODULES = frozenset({"clients.py"})


def _client_names_in(node: ast.AST) -> set[str]:
    return {
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value in SUPPORTED_CLIENTS
    }


def client_name_comparisons(source: str) -> list[int]:
    """Return the line numbers of comparisons in source that name a client."""

    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Compare) and any(_client_names_in(operand) for operand in (node.left, *node.comparators))
    ]


def test_registry_has_one_adapter_per_supported_client() -> None:
    assert set(ADAPTERS) == set(SUPPORTED_CLIENTS)
    assert all(adapter.name == name for name, adapter in ADAPTERS.items())


def test_nothing_outside_the_adapters_compares_a_client_name() -> None:
    offenders = sorted(
        f"{path.name}:{line}"
        for path in SOURCE_DIR.glob("*.py")
        if path.name not in ADAPTER_MODULES
        for line in client_name_comparisons(path.read_text(encoding="utf-8"))
    )
    assert offenders == []


@pytest.mark.parametrize(
    "snippet",
    ['if client == "claude":\n    pass', 'if name in ("codex", "agy"):\n    pass', 'ok = "agy" != value'],
)
def test_the_boundary_check_flags_client_name_comparisons(snippet: str) -> None:
    assert client_name_comparisons(snippet)


@pytest.mark.parametrize(
    "snippet",
    ["client in SUPPORTED_CLIENTS", 'plugins = {"claude": 1}', 'label = "Claude Code"'],
)
def test_the_boundary_check_allows_registry_lookups_and_labels(snippet: str) -> None:
    assert client_name_comparisons(snippet) == []
