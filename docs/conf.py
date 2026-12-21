import ast
from pathlib import Path

project = "gardenia"
# The version of this checkout, which the gardenia installed in the running Python can lag behind.
_init = Path(__file__).resolve().parents[1] / "src" / "gardenia" / "__init__.py"
release = next(
    ast.literal_eval(node.value)
    for node in ast.parse(_init.read_text(encoding="utf-8")).body
    if isinstance(node, ast.Assign) and [getattr(target, "id", None) for target in node.targets] == ["__version__"]
)
version = release
extensions = ["myst_parser"]
source_suffix = {".md": "markdown"}
master_doc = "index"
html_theme = "furo"
exclude_patterns = ["_build"]
myst_heading_anchors = 4
