"""Every page under docs/ is in the zensical.toml nav, and Mermaid is drawn at build time.

A page the nav leaves out still deploys, unreachable from the site. Zensical
0.0.70+ can hold pages back (exclude_docs, not_in_nav); this check does not read
those settings, so working notes belong outside docs/.

A ```mermaid block left to Zensical's browser renderer shows its source until the
library loads, then the page jumps; docs_hooks/mermaid_svg.py, which techne syncs
to a site with such a block, draws it while the site builds instead. Pointing the
fence there means restating Zensical's default extension list, so the restated
list is held to the installed Zensical's defaults.

Shared by every sister docs site; the canonical copy is in techne
(plugins/techne/skills/docs-site/templates/shared/).
"""

import re
import tomllib
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve()
ROOT = next(p for p in HERE.parents if (p / "zensical.toml").is_file())
UNLISTED = "published but not in the nav; list it or move it out of docs/"
MISSING = "in the nav but missing from docs/"
FORMAT = "docs_hooks.mermaid_svg.fence"
FENCE_CODE = "pymdownx.superfences.fence_code_format"  # superfences' default formatter
SAME_FORMAT = {FORMAT, FENCE_CODE}
MERMAID = re.compile(r"^\s*(```|~~~)\s*mermaid\b", re.MULTILINE)


def nav_pages(entries: object) -> set[str]:
    if isinstance(entries, list):
        return {page for entry in entries for page in nav_pages(entry)}
    if isinstance(entries, dict):
        return {page for v in entries.values() for page in nav_pages(v)}
    # External links, and static pages the build generates, are not sources.
    if isinstance(entries, str) and entries.endswith(".md"):
        return {entries}
    return set()


def test_every_docs_page_is_in_the_nav() -> None:
    config = tomllib.loads((ROOT / "zensical.toml").read_text())
    listed = nav_pages(config["project"]["nav"])
    docs = ROOT / "docs"
    sources = {p.relative_to(docs).as_posix() for p in docs.rglob("*.md")}
    assert sources - listed == set(), UNLISTED
    assert listed - sources == set(), MISSING


def test_mermaid_is_drawn_at_build() -> None:
    docs = ROOT / "docs"
    if not any(MERMAID.search(p.read_text(errors="replace")) for p in docs.rglob("*.md")):
        return
    project = tomllib.loads((ROOT / "zensical.toml").read_text())["project"]
    _, superfences = _lookup(
        _extensions(project.get("markdown_extensions")), "pymdownx.superfences"
    )
    fences = superfences.get("custom_fences", []) if isinstance(superfences, dict) else []
    assert any(f.get("name") == "mermaid" and f.get("format") == FORMAT for f in fences), (
        f"docs/ has a mermaid block, but zensical.toml does not draw it with {FORMAT}"
    )
    assert (ROOT / "docs_hooks" / "mermaid_svg.py").is_file(), "docs_hooks/ is not synced"


def _dotted(value: object) -> object:
    """A function in Zensical's defaults is written in zensical.toml as its dotted path."""
    if isinstance(value, types.FunctionType):
        return f"{value.__module__}.{value.__name__}"
    return value


def _formatter(fence: dict[str, Any]) -> object:
    """A fence's formatter as a dotted path; missing means superfences' default. Zensical
    reads { object, kwds } as a factory it calls to build the formatter, so that form is
    never the same formatter as a dotted path."""
    value = fence.get("format", FENCE_CODE)
    if isinstance(value, dict):
        return ("factory", str(value.get("object", FENCE_CODE)), repr(value.get("kwds", {})))
    return _dotted(value)


def _extensions(restated: object) -> dict[str, Any]:
    """zensical.toml's extensions, from its table or its list form."""
    if isinstance(restated, list):
        table: dict[str, Any] = {}
        for entry in restated:
            table |= {entry: {}} if isinstance(entry, str) else entry
        return table
    return restated if isinstance(restated, dict) else {}


def _lookup(table: dict[str, Any], name: str) -> tuple[bool, object]:
    """An extension by dotted name, written flat ("pymdownx.caret") or nested."""
    if name in table:
        return True, table[name]
    node: object = table
    for part in name.split("."):
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _same_fence(default: dict[str, Any], fence: dict[str, Any]) -> bool:
    """Same fence, and a formatter superfences treats as the default's."""
    if (fence.get("name"), fence.get("class")) != (default.get("name"), default.get("class")):
        return False
    theirs, mine = _formatter(default), _formatter(fence)
    return mine == theirs or {mine, theirs} <= SAME_FORMAT


def _default_extensions() -> Mapping[str, Mapping[str, Any]]:
    """Zensical's default extensions and their settings; skips when zensical is absent."""
    return pytest.importorskip("zensical.config").DEFAULT_MARKDOWN_EXTENSIONS


def test_restated_extensions_keep_zensicals_defaults() -> None:
    """Every default extension, setting and fence is still there; a site may set its own
    values and add its own extensions and fences, so a deliberate choice stays allowed."""
    project = tomllib.loads((ROOT / "zensical.toml").read_text())["project"]
    if "markdown_extensions" not in project:
        return  # Zensical's own defaults apply
    defaults = _default_extensions()
    table = _extensions(project["markdown_extensions"])
    for name, config in defaults.items():
        found, mine = _lookup(table, name)
        assert found, f"zensical.toml drops Zensical's default extension {name}"
        mine = mine if isinstance(mine, dict) else {}
        missing = sorted(set(config or {}) - set(mine))
        assert not missing, f"zensical.toml's {name} leaves out Zensical's default {missing}"
        for fence in (config or {}).get("custom_fences", []):
            assert any(_same_fence(fence, f) for f in mine.get("custom_fences", [])), (
                f"zensical.toml's {name} drops Zensical's {fence.get('name')} fence or changes "
                "its formatter"
            )
