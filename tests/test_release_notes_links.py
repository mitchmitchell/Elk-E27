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
    "https://github.com/mitchmitchell/Elk-E27/blob/vX.Y.Z/README.md#garage-doors"
)
V051_GARAGE = (
    "https://github.com/mitchmitchell/Elk-E27/blob/v0.5.1/README.md#garage-doors"
)
V040_GARAGE = (
    "https://github.com/mitchmitchell/Elk-E27/blob/v0.4.0/README.md#garage-doors"
)
MAIN_GARAGE = (
    "https://github.com/mitchmitchell/Elk-E27/blob/main/README.md#garage-doors"
)
CASEFOLD_MAIN = "https://github.com/mitchmitchell/elk-e27/blob/main/README.md"
WWW_MAIN = "https://www.github.com/mitchmitchell/Elk-E27/blob/main/README.md"
RAW_MAIN = "https://github.com/mitchmitchell/Elk-E27/raw/main/README.md"
BLAME_MAIN = "https://github.com/mitchmitchell/Elk-E27/blame/main/README.md"
RAW_CONTENT_MAIN = (
    "https://raw.githubusercontent.com/mitchmitchell/Elk-E27/main/README.md"
)
RAW_GITHUB_MAIN = "https://raw.github.com/mitchmitchell/Elk-E27/main/README.md"
TRAILING_DOT_MAIN = "https://github.com./mitchmitchell/Elk-E27/blob/main/README.md"
WWW_TRAILING_DOT_MAIN = (
    "https://www.github.com./mitchmitchell/Elk-E27/blob/main/README.md"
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
    "https://github.com/mitchmitchell/elk-e27/blob/v0.5.1/README.md",
    "https://www.github.com/mitchmitchell/Elk-E27/blob/v0.5.1/README.md",
    "https://github.com/mitchmitchell/Elk-E27/raw/v0.5.1/README.md",
    "https://github.com/mitchmitchell/Elk-E27/blame/v0.5.1/README.md",
    "https://raw.githubusercontent.com/mitchmitchell/Elk-E27/v0.5.1/README.md",
    "https://github.com/mitchmitchell/Elk-E27/tree/v0.5.1/docs",
    "https://raw.github.com/mitchmitchell/Elk-E27/v0.5.1/README.md",
    "https://github.com./mitchmitchell/Elk-E27/blob/v0.5.1/README.md",
    "https://www.github.com./mitchmitchell/Elk-E27/blob/v0.5.1/README.md",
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
        "**Full Changelog**: https://github.com/mitchmitchell/Elk-E27/"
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
        "[repo](//github.com/mitchmitchell/Elk-E27).\n",
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert any("http://www.home-assistant.io" in item for item in findings)
    assert any("//github.com/mitchmitchell/Elk-E27" in item for item in findings)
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


def test_reference_definition_in_a_list_item_continuation_is_checked(
    notes: Path,
) -> None:
    """A definition in a list item's indented continuation is a finding."""
    _write(
        notes,
        "v0.5.1.md",
        "- See [garage].\n\n    [garage]: ../../README.md\n",
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert [item.split(": ", 1)[0] for item in findings] == [
        "docs/release-notes/v0.5.1.md:1",
        "docs/release-notes/v0.5.1.md:3",
    ]
    assert all("'../../README.md'" in item for item in findings)


def test_unused_reference_definition_is_checked(notes: Path) -> None:
    """A definition no link uses is still a destination."""
    _write(notes, "v0.5.1.md", "Text.\n\n[unused]: ../../README.md\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings == [
        (
            "docs/release-notes/v0.5.1.md:3: '../../README.md' "
            "is not an absolute https:// URL"
        )
    ]


def test_list_shaped_top_level_indented_code_is_ignored(notes: Path) -> None:
    """Four-space indented code is code even when it looks like a list item."""
    _write(
        notes,
        "v0.5.1.md",
        "Intro.\n\n    - [garage]: ../../README.md\n    * [bad](v0.2.1.md)\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_fenced_block_in_a_deeply_nested_list_is_ignored(notes: Path) -> None:
    """A fence indented four or more spaces inside nested lists is still a fence."""
    _write(
        notes,
        "v0.5.1.md",
        "- one\n  - two\n    - three\n\n      ~~~md\n      [bad](v0.2.1.md)\n"
        "      ~~~\n\n- after\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []


@pytest.mark.parametrize(
    ("body", "line"),
    [
        pytest.param("> - one\n>\n>   [r]: ../../README.md\n", 3, id="quote-list"),
        pytest.param("- > [r]: ../../README.md\n", 1, id="list-quote"),
        pytest.param("1. a\n   - b\n\n     [r]: ../../README.md\n", 4, id="ordered"),
        pytest.param(">> > [r]: ../../README.md\n", 1, id="deep-quote"),
    ],
)
def test_reference_definition_in_nested_containers_is_checked(
    notes: Path, body: str, line: int
) -> None:
    """Definitions are found through nested lists and blockquotes, on their line."""
    _write(notes, "v0.5.1.md", body)
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            f"docs/release-notes/v0.5.1.md:{line}: '../../README.md' "
            "is not an absolute https:// URL"
        )
    ]


def test_findings_name_the_file_and_line(notes: Path) -> None:
    """Each finding is ``file:line: 'target' ...`` on the line of the link."""
    _write(
        notes,
        "v0.5.1.md",
        "Intro.\nsecond line [a](../a.md)\n\n![img](../b.png)\n\n"
        "| h |\n|---|\n| [c](../c.md) |\n\nSee <http://example.invalid/d>.\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        "docs/release-notes/v0.5.1.md:2: '../a.md' is not an absolute https:// URL",
        "docs/release-notes/v0.5.1.md:4: '../b.png' is not an absolute https:// URL",
        "docs/release-notes/v0.5.1.md:8: '../c.md' is not an absolute https:// URL",
        (
            "docs/release-notes/v0.5.1.md:10: 'http://example.invalid/d' "
            "is not an absolute https:// URL"
        ),
    ]


def test_findings_come_in_line_order(notes: Path) -> None:
    """A definition above a later link is reported first."""
    _write(notes, "v0.5.1.md", "[r]: ../r.md\n\nSee [x](../x.md).\n")
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert [item.split(": ", 1)[0] for item in findings] == [
        "docs/release-notes/v0.5.1.md:1",
        "docs/release-notes/v0.5.1.md:3",
    ]


def test_empty_destinations_are_not_findings(notes: Path) -> None:
    """A link or definition with no destination has nothing to check."""
    _write(notes, "v0.5.1.md", "See [a]() and [b][r].\n\n[r]: <>\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_raw_html_attributes_are_not_read_but_bare_urls_in_it_are(
    notes: Path,
) -> None:
    """Relative href and src are no findings; a bare URL in raw HTML still is."""
    _write(
        notes,
        "v0.5.1.md",
        'See <a href="../../README.md">readme</a> and <img src="v0.2.1.md">.\n\n'
        '<div>\n<a href="docs/x.md">x</a>\n</div>\n',
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []
    _write(
        notes,
        "v0.5.1.md",
        'See <a href="http://example.invalid/a">a</a>.\n\n'
        "<!-- http://example.invalid/b -->\n\n"
        '<div>\n<img src="//example.invalid/c">\n</div>\n',
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings == [
        (
            "docs/release-notes/v0.5.1.md:1: 'http://example.invalid/a' "
            "is not an absolute https:// URL"
        ),
        (
            "docs/release-notes/v0.5.1.md:3: 'http://example.invalid/b' "
            "is not an absolute https:// URL"
        ),
        (
            "docs/release-notes/v0.5.1.md:6: '//example.invalid/c' "
            "is not an absolute https:// URL"
        ),
    ]


def test_table_cells_split_on_pipes_like_github(notes: Path) -> None:
    """A link that would span a cell boundary in a table is not a link."""
    _write(notes, "v0.5.1.md", "| h | h |\n|---|---|\n| [a | b](../c.md) | x |\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_bare_url_in_a_multiline_inline_html_tag_has_its_own_line(
    notes: Path,
) -> None:
    """The line of a bare URL follows newlines inside an inline HTML tag."""
    _write(
        notes,
        "v0.5.1.md",
        'Line one <span\ntitle="http://example.invalid/m">x</span>.\n',
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:2: 'http://example.invalid/m' "
            "is not an absolute https:// URL"
        )
    ]


def test_line_numbers_follow_the_source_after_a_multiline_code_span(
    notes: Path,
) -> None:
    """A code span over several lines does not shift later findings."""
    _write(
        notes,
        "v0.5.1.md",
        "Para `a\nb` and `c\nd`\nline3 http://x.example/y and [z](../z.md)\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:4: 'http://x.example/y' "
            "is not an absolute https:// URL"
        ),
        "docs/release-notes/v0.5.1.md:4: '../z.md' is not an absolute https:// URL",
    ]


def test_line_numbers_follow_the_source_after_entities_and_escapes(
    notes: Path,
) -> None:
    """Entities, escapes and a hard break do not shift later findings."""
    _write(
        notes,
        "v0.5.1.md",
        "a &#10; b \\_ c\\\nnext [x](../x.md)\n- item\n  tail [y](../y.md)\n",
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert [item.split(": ", 1)[0] for item in findings] == [
        "docs/release-notes/v0.5.1.md:2",
        "docs/release-notes/v0.5.1.md:4",
    ]


def test_links_the_parser_would_call_unsafe_are_still_findings(notes: Path) -> None:
    """file:, javascript: and data: destinations fail the https check."""
    _write(
        notes,
        "v0.5.1.md",
        "See [x](file:///etc/passwd) and [y](javascript:alert(1)).\n\n"
        "![i](data:text/html;base64,AAAA)\n\n"
        "[r]: vbscript:msgbox(1)\n",
    )
    findings = tool.check_tree(notes, allowlist=frozenset())
    assert findings == [
        (
            "docs/release-notes/v0.5.1.md:1: 'file:///etc/passwd' "
            "is not an absolute https:// URL"
        ),
        (
            "docs/release-notes/v0.5.1.md:1: 'javascript:alert(1)' "
            "is not an absolute https:// URL"
        ),
        (
            "docs/release-notes/v0.5.1.md:3: 'data:text/html;base64,AAAA' "
            "is not an absolute https:// URL"
        ),
        (
            "docs/release-notes/v0.5.1.md:5: 'vbscript:msgbox(1)' "
            "is not an absolute https:// URL"
        ),
    ]


def test_destinations_are_reported_as_written(notes: Path) -> None:
    """A non-ASCII destination is shown as written, once, and still checked."""
    _write(
        notes,
        "v0.5.1.md",
        "See <https://example.com/é> and [x](../é.md) and [y](<../a b.md>).\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        "docs/release-notes/v0.5.1.md:1: '../é.md' is not an absolute https:// URL",
        "docs/release-notes/v0.5.1.md:1: '../a b.md' is not an absolute https:// URL",
    ]


def test_an_autolink_is_one_destination_as_written() -> None:
    """The autolink text is not turned into a second, decoded destination."""
    uses = tool.iter_link_targets("See <https://example.com/%C3%A9>.\n")
    assert [(use.line, use.target) for use in uses] == [
        (1, "https://example.com/%C3%A9")
    ]


def test_text_after_a_line_break_is_on_its_own_line(notes: Path) -> None:
    """Trailing text after a soft break is reported on the later line."""
    _write(notes, "v0.5.1.md", "first\nlast http://x.example/y\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:2: 'http://x.example/y' "
            "is not an absolute https:// URL"
        )
    ]


def test_bare_urls_in_image_alt_are_checked(notes: Path) -> None:
    """A bare URL written as image alt text is checked."""
    _write(
        notes,
        "v0.5.1.md",
        "![http://example.invalid/alt](https://example.com/ok)\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:1: 'http://example.invalid/alt' "
            "is not an absolute https:// URL"
        )
    ]


def test_bare_url_inside_strikethrough_is_checked(notes: Path) -> None:
    """A bare URL inside strikethrough is still a destination, as on GitHub."""
    _write(notes, "v0.5.1.md", "~~http://example.invalid/s~~\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:1: 'http://example.invalid/s' "
            "is not an absolute https:// URL"
        )
    ]


def test_a_bare_url_in_a_link_label_keeps_its_source_line(notes: Path) -> None:
    """A bare URL after a multi-line code span in a link label is on its own line."""
    _write(
        notes,
        "v0.5.1.md",
        "[`a\nb` http://y.example/z](https://example.com/ok)\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:2: 'http://y.example/z' "
            "is not an absolute https:// URL"
        )
    ]


def test_a_decoded_entity_newline_does_not_shift_a_bare_url(notes: Path) -> None:
    """A &#10; entity is not a source line break for a later bare URL."""
    _write(notes, "v0.5.1.md", "a &#10; http://x.example/y\n")
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:1: 'http://x.example/y' "
            "is not an absolute https:// URL"
        )
    ]


def test_every_active_inline_rule_records_a_source_span() -> None:
    """Top-level tokens from each active inline rule have a recorded source span."""
    required = {
        "text",
        "softbreak",
        "code_inline",
        "s_open",
        "em_open",
        "link_open",
        "image",
        "html_inline",
    }
    body = (
        "See\n"
        "`code` ~~strike~~ *em* [t](https://example.com/t) "
        "![i](https://example.com/i) <https://example.com/a> "
        "<span>h</span> a\\_b &copy;\n"
    )
    recorded: set[str] = set()
    for token in tool.iter_parsed_inline_tokens(body):
        if token.meta.get("start") is not None and token.meta.get("end") is not None:
            recorded.add(token.type)
    assert required <= recorded


def test_a_bare_url_in_a_multiline_image_alt_keeps_its_source_line(
    notes: Path,
) -> None:
    """A bare URL after a newline in image alt text is on its own source line."""
    _write(
        notes,
        "v0.5.1.md",
        "![a\nhttp://x.example/y](https://example.com/ok)\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:2: 'http://x.example/y' "
            "is not an absolute https:// URL"
        )
    ]


def test_a_code_span_in_an_image_description_is_not_a_link(notes: Path) -> None:
    """A URL only mentioned in a code span inside image alt is not a destination."""
    _write(
        notes,
        "v0.5.1.md",
        "![foo `see http://example.invalid/c here` bar]"
        "(https://example.com/image.png)\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_an_autolink_text_child_is_not_a_second_destination() -> None:
    """An autolink yields its href once; the inner text is not a second use."""
    uses = tool.collect_link_uses("See <https://b.com/ä>.\n")
    assert [(use.line, use.target) for use in uses] == [(1, "https://b.com/ä")]


def test_bare_urls_are_found_in_link_text_and_skipped_in_code(notes: Path) -> None:
    """A bare URL written as link text is checked; one in a code span is not."""
    _write(
        notes,
        "v0.5.1.md",
        "[http://example.invalid/t](#anchor) and `http://example.invalid/c`.\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        (
            "docs/release-notes/v0.5.1.md:1: 'http://example.invalid/t' "
            "is not an absolute https:// URL"
        )
    ]


def test_other_schemes_and_fuzzy_links_are_not_bare_urls(notes: Path) -> None:
    """Only http, https and // are bare URLs; www. hosts and emails are not."""
    _write(
        notes,
        "v0.5.1.md",
        "Mail a@example.invalid, see www.example.invalid and ftp://example.invalid.\n",
    )
    assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_short_github_and_raw_urls_are_not_file_links(notes: Path) -> None:
    """A short in-repo URL must not crash and is not a tag-pinned file link."""
    urls = (
        "https://github.com/mitchmitchell/Elk-E27",
        "https://github.com/mitchmitchell/Elk-E27/issues",
        "https://raw.github.com/mitchmitchell/Elk-E27",
        "https://raw.githubusercontent.com/mitchmitchell/Elk-E27",
    )
    for url in urls:
        _write(notes, "v0.5.1.md", f"See [x]({url}).\n")
        assert tool.repo_file_target(url) is None
        assert tool.check_tree(notes, allowlist=frozenset()) == []


def test_ordinary_list_and_midline_text_are_not_ref_defs(notes: Path) -> None:
    """Ordinary list text, mid-line [label]:, and a marker with no space are not."""
    bodies = (
        "- See the garage doors in the README.\n",
        "* TODO: pin the remaining links\n",
        "+ still a regular plus list item\n",
        "1. Install from HACS and restart.\n",
        "1) Another numbered item without a dest.\n",
        "- [garage] is described in the README\n",
        "- [x] a task-list item, not a ref def\n",
        "See also [garage]: ../../README.md#garage-doors\n",
        "-[garage]: ../../README.md#garage-doors\n",
    )
    for body in bodies:
        _write(notes, "v0.5.1.md", body)
        assert tool.check_tree(notes, allowlist=frozenset()) == [], body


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


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(
            "https://github.com/MITCHMITCHELL/ELK-E27/blob/main/README.md",
            id="mitchmitchell-elk-e27-upper",
        ),
        pytest.param(
            "https://github.com/MitchMitchell/Elk-E27.git/blob/main/README.md",
            id="mitchmitchell-elk-e27-mixed-git",
        ),
        pytest.param(
            "https://github.com/MITCHMITCHELL/ELK-E27.GIT/blob/main/README.md",
            id="mitchmitchell-elk-e27-upper-git",
        ),
        pytest.param(
            "https://github.com/mitchmitchell/HACS-Elk-E27/blob/main/README.md",
            id="mitchmitchell-hacs-mixed",
        ),
        pytest.param(
            "https://github.com/MITCHMITCHELL/HACS-ELK-E27/blob/main/README.md",
            id="mitchmitchell-hacs-upper",
        ),
        pytest.param(
            "https://github.com/MitchMitchell/HACS-Elk-E27.git/blob/main/README.md",
            id="mitchmitchell-hacs-mixed-git",
        ),
        pytest.param(
            "https://github.com/ElkProducts/Elk-E27/blob/main/README.md",
            id="elkproducts-elk-e27-mixed",
        ),
        pytest.param(
            "https://github.com/ELKPRODUCTS/ELK-E27/blob/main/README.md",
            id="elkproducts-elk-e27-upper",
        ),
        pytest.param(
            "https://github.com/ElkProducts/Elk-E27.git/blob/main/README.md",
            id="elkproducts-elk-e27-mixed-git",
        ),
        pytest.param(
            "https://raw.githubusercontent.com/ElkProducts/Elk-E27.git/main/README.md",
            id="elkproducts-raw-git",
        ),
    ],
)
def test_repo_aliases_and_git_suffix_must_be_pinned(notes: Path, url: str) -> None:
    """Official mirror, former name, mixed/upper case and .git URLs require a tag."""
    _write(notes, "v0.5.1.md", f"See [doc]({url}).\n")
    assert tool.repo_file_target(url) == "main"
    assert tool.check_tree(notes, allowlist=frozenset()) == [
        f"docs/release-notes/v0.5.1.md:1: '{url}' is not pinned to v0.5.1"
    ]


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/MITCHMITCHELL/ELK-E27.git/blob/v0.5.1/README.md",
        "https://github.com/MitchMitchell/HACS-Elk-E27.git/blob/v0.5.1/README.md",
        "https://github.com/ElkProducts/Elk-E27.git/blob/v0.5.1/README.md",
        "https://raw.githubusercontent.com/ElkProducts/Elk-E27/v0.5.1/README.md",
    ],
)
def test_repo_aliases_pinned_to_matching_tag_pass(notes: Path, url: str) -> None:
    """Mirror, former name and .git URLs pass when pinned to the file's tag."""
    _write(notes, "v0.5.1.md", f"See [doc]({url}).\n")
    assert tool.repo_file_target(url) == "v0.5.1"
    assert tool.check_tree(notes, allowlist=frozenset()) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/other/elk-e27/blob/main/README.md",
        "https://github.com/other/hacs-elk-e27/blob/main/README.md",
        "https://raw.githubusercontent.com/other/elk-e27/main/README.md",
        "https://github.com/mitchmitchell/other-repo/blob/main/README.md",
        "https://github.com/elkproducts/other-repo/blob/main/README.md",
        "https://github.com/elkproducts/hacs-elk-e27/blob/main/README.md",
    ],
)
def test_unrelated_owner_or_repo_is_not_treated_as_this_repo(
    notes: Path, url: str
) -> None:
    """An unrelated owner/repo pair is not checked for tag pinning."""
    _write(notes, "v0.5.1.md", f"See [doc]({url}).\n")
    assert tool.repo_file_target(url) is None
    assert tool.check_tree(notes, allowlist=frozenset()) == []
