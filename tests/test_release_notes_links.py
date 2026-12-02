"""Mutations and acceptance checks for scripts/release_notes_links.py (#221)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_notes_links.py"
REPO_BLOB_EXAMPLE = (
    "https://github.com/mitchmitchell/HACS-Elk-E27/blob/vX.Y.Z/README.md#garage-doors"
)
V051_GARAGE = (
    "https://github.com/mitchmitchell/HACS-Elk-E27/blob/v0.5.1/README.md#garage-doors"
)
V040_GARAGE = (
    "https://github.com/mitchmitchell/HACS-Elk-E27/blob/v0.4.0/README.md#garage-doors"
)
MAIN_GARAGE = (
    "https://github.com/mitchmitchell/HACS-Elk-E27/blob/main/README.md#garage-doors"
)
CASEFOLD_MAIN = "https://github.com/mitchmitchell/hacs-elk-e27/blob/main/README.md"
WWW_MAIN = "https://www.github.com/mitchmitchell/HACS-Elk-E27/blob/main/README.md"
RAW_MAIN = "https://github.com/mitchmitchell/HACS-Elk-E27/raw/main/README.md"
BLAME_MAIN = "https://github.com/mitchmitchell/HACS-Elk-E27/blame/main/README.md"
RAW_CONTENT_MAIN = (
    "https://raw.githubusercontent.com/mitchmitchell/HACS-Elk-E27/main/README.md"
)
RAW_GITHUB_MAIN = "https://raw.github.com/mitchmitchell/HACS-Elk-E27/main/README.md"
TRAILING_DOT_MAIN = "https://github.com./mitchmitchell/HACS-Elk-E27/blob/main/README.md"
WWW_TRAILING_DOT_MAIN = (
    "https://www.github.com./mitchmitchell/HACS-Elk-E27/blob/main/README.md"
)
UNPINNED_ALIASES = (
    pytest.param(CASEFOLD_MAIN, id="M7"),
    pytest.param(WWW_MAIN, id="M8"),
    pytest.param(RAW_MAIN, id="M9"),
    pytest.param(BLAME_MAIN, id="M10"),
    pytest.param(RAW_CONTENT_MAIN, id="M11"),
    pytest.param(RAW_GITHUB_MAIN, id="M12"),
    pytest.param(TRAILING_DOT_MAIN, id="M13"),
    pytest.param(WWW_TRAILING_DOT_MAIN, id="M14"),
)
PINNED_ALIASES = (
    "https://github.com/mitchmitchell/hacs-elk-e27/blob/v0.5.1/README.md",
    "https://www.github.com/mitchmitchell/HACS-Elk-E27/blob/v0.5.1/README.md",
    "https://github.com/mitchmitchell/HACS-Elk-E27/raw/v0.5.1/README.md",
    "https://github.com/mitchmitchell/HACS-Elk-E27/blame/v0.5.1/README.md",
    "https://raw.githubusercontent.com/mitchmitchell/HACS-Elk-E27/v0.5.1/README.md",
    "https://github.com/mitchmitchell/HACS-Elk-E27/tree/v0.5.1/docs",
    "https://raw.github.com/mitchmitchell/HACS-Elk-E27/v0.5.1/README.md",
    "https://github.com./mitchmitchell/HACS-Elk-E27/blob/v0.5.1/README.md",
    "https://www.github.com./mitchmitchell/HACS-Elk-E27/blob/v0.5.1/README.md",
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_notes_links", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _load()


@pytest.fixture
def notes(tmp_path: Path) -> Path:
    """Return a temporary repo root with an empty docs/release-notes directory."""
    path = tmp_path / "docs" / "release-notes"
    path.mkdir(parents=True)
    return tmp_path


def _write(root: Path, name: str, text: str) -> Path:
    path = root / "docs" / "release-notes" / name
    path.write_text(text, encoding="utf-8")
    return path


def test_current_release_notes_stay_green() -> None:
    """Grandfathered files on main a16966eba12e pass; they are not rewritten."""
    assert tool.check_tree(ROOT) == []
    assert tool.main([str(ROOT)]) == 0


def test_m1_relative_link_in_a_new_file_fails(notes: Path) -> None:
    """M1: a relative file link in a new v0.5.1.md must fail the lint."""
    _write(notes, "v0.5.1.md", "See [Garage doors](../../README.md#garage-doors).\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings
    assert any(
        "v0.5.1.md" in item and "../../README.md#garage-doors" in item
        for item in findings
    )
    _write(notes, "v0.5.1.md", "See [notes](v0.2.1.md).\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert any("v0.5.1.md" in item and "v0.2.1.md" in item for item in findings)


def test_m2_blob_main_fails(notes: Path) -> None:
    """M2: an in-repo file link pinned to main must fail in a non-allowlisted file."""
    _write(notes, "v0.5.1.md", f"See [Garage doors]({MAIN_GARAGE}).\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings
    assert any(
        "v0.5.1.md" in item and "not pinned to v0.5.1" in item for item in findings
    )


def test_m3_wrong_tag_pin_fails(notes: Path) -> None:
    """M3: /blob/v0.4.0/ inside v0.5.1.md must fail."""
    _write(notes, "v0.5.1.md", f"See [Garage doors]({V040_GARAGE}).\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings
    assert any(
        "v0.5.1.md" in item and "not pinned to v0.5.1" in item for item in findings
    )


def test_correctly_pinned_and_compare_links_pass(notes: Path) -> None:
    """A tag-pinned blob URL, a compare URL, and a PyPI URL are accepted."""
    _write(
        notes,
        "v0.5.1.md",
        f"See [Garage doors]({V051_GARAGE}) and [Upgrade](#upgrade).\n"
        "PyPI: [`elke27` 0.6.0](https://pypi.org/project/elke27/0.6.0/).\n"
        "**Full Changelog**: https://github.com/mitchmitchell/HACS-Elk-E27/"
        "compare/v0.5.0...v0.5.1\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_m4_in_page_anchor_passes(notes: Path) -> None:
    """M4: a fixture file whose only link is #garage-doors must pass."""
    _write(notes, "v0.5.1.md", "See [Garage doors](#garage-doors).\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_http_and_protocol_relative_urls_fail(notes: Path) -> None:
    """http:// and protocol-relative destinations are not absolute https://."""
    _write(
        notes,
        "v0.5.1.md",
        "See [HA](http://www.home-assistant.io) and "
        "[repo](//github.com/mitchmitchell/HACS-Elk-E27).\n",
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert any("http://www.home-assistant.io" in item for item in findings)
    assert any("//github.com/mitchmitchell/HACS-Elk-E27" in item for item in findings)
    assert all("is not an absolute https:// URL" in item for item in findings)


def test_bare_http_url_fails(notes: Path) -> None:
    """Bare http:// URLs in the text are checked the same way as Markdown links."""
    _write(notes, "v0.5.1.md", "Notes: http://example.invalid/path\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings
    assert any("http://example.invalid/path" in item for item in findings)


def test_relative_link_in_code_is_ignored(notes: Path) -> None:
    """A relative path only mentioned in code is not a link."""
    _write(
        notes,
        "v0.5.1.md",
        "An example of what not to write: `../../README.md#garage-doors`.\n\n"
        "```md\n[bad](v0.2.1.md)\n```\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_m5_allowlist_cannot_silently_drop_v050() -> None:
    """M5: removing v0.5.0.md from the allowlist turns the current tree red."""
    assert "docs/release-notes/v0.5.0.md" in tool.ALLOWLIST
    narrowed = tool.ALLOWLIST - {"docs/release-notes/v0.5.0.md"}
    findings = tool.check_tree(ROOT, allowlist=narrowed)
    assert findings
    assert any(
        "v0.5.0.md" in item and "../../README.md#garage-doors" in item
        for item in findings
    )
    assert tool.check_tree(ROOT) == []


def test_m6_readme_and_changelog_are_out_of_scope() -> None:
    """M6: widening the scan to the repo root would fail README and CHANGELOG."""
    readme_relative = [
        link.target
        for link in tool.iter_link_targets(
            (ROOT / "README.md").read_text(encoding="utf-8")
        )
        if not tool.is_https_absolute(link.target)
        and not tool.is_in_page_anchor(link.target)
    ]
    changelog_relative = [
        link.target
        for link in tool.iter_link_targets(
            (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        )
        if not tool.is_https_absolute(link.target)
        and not tool.is_in_page_anchor(link.target)
    ]
    assert readme_relative
    assert changelog_relative
    scanned = {path.resolve() for path in tool.note_files(ROOT)}
    assert ROOT / "README.md" not in scanned
    assert ROOT / "CHANGELOG.md" not in scanned
    for path in scanned:
        rel = path.relative_to(ROOT).as_posix()
        assert rel.startswith("docs/release-notes/")
        assert rel.endswith(".md")
    findings = tool.check_tree(ROOT)
    assert findings == []
    assert all(
        "README.md:" not in item and "CHANGELOG.md:" not in item for item in findings
    )


def test_template_uses_an_absolute_tag_pinned_example() -> None:
    """The template shows the tag-pinned blob URL so new notes copy byte-for-byte."""
    text = (ROOT / "docs" / "release-notes" / "TEMPLATE.md").read_text(encoding="utf-8")
    assert REPO_BLOB_EXAMPLE in text
    assert tool.check_tree(ROOT) == []


@pytest.mark.parametrize("url", UNPINNED_ALIASES)
def test_unpinned_in_repo_file_link_fails(notes: Path, url: str) -> None:
    """An unpinned file-link alias into this repo must fail the pin check."""
    _write(notes, "v0.5.1.md", f"See [README]({url}).\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings
    assert any(
        "v0.5.1.md" in item and url in item and "not pinned to v0.5.1" in item
        for item in findings
    )


def test_tag_pinned_host_and_kind_aliases_pass(notes: Path) -> None:
    """The same aliases pinned to v0.5.1, plus /tree/, are accepted."""
    body = "\n".join(f"See [README]({url})." for url in PINNED_ALIASES) + "\n"
    _write(notes, "v0.5.1.md", body)
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_reference_definition_in_a_blockquote_is_checked(notes: Path) -> None:
    """A relative reference definition inside a blockquote is still a finding."""
    _write(
        notes,
        "v0.5.1.md",
        "> [Garage doors][garage]\n>\n> [garage]: ../../README.md#garage-doors\n",
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert any("../../README.md#garage-doors" in item for item in findings)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("- [garage]: ../../README.md#garage-doors\n", id="M15-dash"),
        pytest.param("* [garage]: ../../README.md#garage-doors\n", id="M15-star"),
        pytest.param("+ [garage]: ../../README.md#garage-doors\n", id="M15-plus"),
        pytest.param("1. [garage]: ../../README.md#garage-doors\n", id="M16-dot"),
        pytest.param("1) [garage]: ../../README.md#garage-doors\n", id="M16-paren"),
        pytest.param(
            "> - [garage]: ../../README.md#garage-doors\n", id="M17-quote-list"
        ),
        pytest.param(
            "  > [garage]: ../../README.md#garage-doors\n", id="M18-list-quote"
        ),
    ],
)
def test_reference_definition_in_a_container_is_checked(notes: Path, body: str) -> None:
    """A relative reference definition in a list or quoted list is still a finding."""
    _write(notes, "v0.5.1.md", body)
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert any("../../README.md#garage-doors" in item for item in findings)


def test_indented_code_reference_definition_is_ignored(notes: Path) -> None:
    """Four-space indented code is not a Markdown reference definition."""
    _write(notes, "v0.5.1.md", "    [garage]: ../../README.md#garage-doors\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_allowlist_entry_with_no_findings_must_be_dropped(notes: Path) -> None:
    """An allowlisted file that would already pass must be removed from the list."""
    _write(notes, "v0.2.0.md", "See [Upgrade](#upgrade).\n")
    findings = tool.check_tree(
        notes, allowlist=frozenset({"docs/release-notes/v0.2.0.md"})
    )
    assert findings == [
        (
            "docs/release-notes/v0.2.0.md: drop this path from the legacy allowlist; "
            "it no longer needs the exception"
        )
    ]


def test_allowlist_entry_whose_file_is_gone_must_be_dropped(notes: Path) -> None:
    """An allowlist path whose file is missing must fail loudly."""
    findings = tool.check_tree(
        notes, allowlist=frozenset({"docs/release-notes/v0.9.9.md"})
    )
    assert findings == [
        (
            "docs/release-notes/v0.9.9.md: drop this path from the legacy "
            "allowlist; the file is gone"
        )
    ]
