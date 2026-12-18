#!/usr/bin/env python3
"""
Check that docs/release-notes links are absolute https and tag-pinned.

A GitHub Release body is published byte-for-byte from
``docs/release-notes/vX.Y.Z.md``. Relative links resolve in the repository
view and break in a release body, so every Markdown link and bare URL in
those files must be an absolute ``https://`` URL (in-page ``#`` anchors are
allowed). Any link that resolves to a file in this repository — including
``github.com``, ``www.github.com`` and ``raw.githubusercontent.com``, any
case of the owner or repo name, and ``/blob/``, ``/tree/``, ``/raw/`` or
``/blame/`` — must be pinned to the tag in that notes file's name
(``v0.5.1.md`` → ref ``v0.5.1``). Compare URLs and other hosts stay allowed.

The only grandfathered files are listed in ``ALLOWLIST`` (exact paths, not a
glob). Adding a path needs a tracking issue; dropping a path is required
once that file no longer needs the exception. The checker does not rewrite
files.

Usage: ``python scripts/release_notes_links.py [ROOT]``. Prints findings and
exits 1 when any file fails.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from functools import cache
from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import unquote, urlparse

from linkify_it import LinkifyIt
from markdown_it import MarkdownIt

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

    from markdown_it.rules_inline import StateInline
    from markdown_it.token import Token

REPO_ROOT = Path(__file__).resolve().parents[1]
NOTES_DIR = Path("docs") / "release-notes"
REPO_NAMES = frozenset(
    {
        ("mitchmitchell", "elk-e27"),
        ("mitchmitchell", "hacs-elk-e27"),
        ("elkproducts", "elk-e27"),
    }
)
GITHUB_HOSTS = frozenset({"github.com"})
RAW_HOSTS = frozenset({"raw.githubusercontent.com", "raw.github.com"})
GITHUB_FILE_KINDS = frozenset({"blob", "tree", "raw", "blame"})
VERSION_FILE = re.compile(r"^(v[0-9]+(?:\.[0-9]+)*)\.md$")
ALLOWLIST: frozenset[str] = frozenset(
    {
        "docs/release-notes/v0.2.0.md",
        "docs/release-notes/v0.2.1.md",
        "docs/release-notes/v0.5.0.md",
    }
)

_BARE_SCHEMES = frozenset({"http:", "https:", "//"})


@dataclass(frozen=True, slots=True)
class LinkUse:
    """One link or bare URL destination, with its 1-based line number."""

    line: int
    target: str


def _record_source_span(
    rule: Callable[[StateInline, Literal[True, False]], bool],
) -> Callable[[StateInline, Literal[True, False]], bool]:
    """Wrap an inline rule so each token it adds knows where it began and ended."""

    def recorded(state: StateInline, silent: Literal[True, False]) -> bool:
        start, before = state.pos, len(state.tokens)
        matched = rule(state, silent)
        if matched and not silent:
            added = state.tokens[before:]
            if any("start" in token.meta for token in added):
                added = []
            for token in added:
                token.meta.setdefault("start", start)
                token.meta.setdefault("end", state.pos)
        return matched

    return recorded


def _wrap_inline_rules(parser: MarkdownIt) -> None:
    """Wrap every active inline rule, using only the public ruler API."""
    ruler = parser.inline.ruler
    names = ruler.get_active_rules()
    functions = ruler.getRules("")
    known = ruler.get_all_rules()
    if len(names) != len(functions) or not names or not set(names) <= set(known):
        msg = "markdown-it inline rules changed shape"
        raise RuntimeError(msg)
    wrappers = [_record_source_span(fn) for fn in functions]
    for name, wrapper in zip(names, wrappers, strict=True):
        ruler.at(name, wrapper)
    if ruler.getRules("") != wrappers:
        msg = "every active inline rule must record its source span"
        raise RuntimeError(msg)


@cache
def _parser() -> MarkdownIt:
    """
    Return the CommonMark parser, with the GitHub table and strike rules.

    Every destination is accepted and kept as written, so a ``file:`` or
    ``javascript:`` link is still a link to check. Each inline token records its
    offset in the source, because the parser normalizes the text it keeps.
    """
    parser = MarkdownIt("commonmark").enable(["table", "strikethrough"])
    parser.validateLink = lambda _url: True
    parser.normalizeLink = lambda url: url
    parser.normalizeLinkText = lambda url: url
    _wrap_inline_rules(parser)
    return parser


@cache
def _bare_url_finder() -> LinkifyIt:
    """Return the finder that spots URLs written out in text."""
    return LinkifyIt()


def _bare_urls(text: str) -> Iterator[tuple[int, str]]:
    """Yield (offset, URL) for each bare URL written out in ``text``."""
    for match in _bare_url_finder().match(text) or ():
        if match.schema in _BARE_SCHEMES:
            yield match.index, match.raw


def _source_start_line(token: Token) -> int:
    """Return the 1-based source line where a block token begins."""
    span = token.map
    if span is None:
        msg = f"{token.type} token is missing its source map"
        raise RuntimeError(msg)
    return span[0] + 1


def _uses_in_children(
    children: Sequence[Token], first: int, source: str
) -> Iterator[LinkUse]:
    """Yield destinations from one sequence of inline children."""
    position = 0
    skip_autolink_text = 0
    for child in children:
        position = child.meta.get("start", position)
        line = first + source.count("\n", 0, position)
        if child.type == "link_open":
            yield LinkUse(line, str(child.attrGet("href")))
            if child.markup == "autolink":
                skip_autolink_text += 1
        elif child.type == "link_close":
            if child.markup == "autolink" and skip_autolink_text:
                skip_autolink_text -= 1
        elif child.type == "image":
            yield LinkUse(line, str(child.attrGet("src")))
            yield from _uses_in_children(child.children or (), line, child.content)
        elif child.type == "html_inline" or (
            child.type == "text" and not skip_autolink_text
        ):
            for offset, url in _bare_urls(child.content):
                at = line
                if child.type == "html_inline":
                    at += child.content.count("\n", 0, offset)
                yield LinkUse(at, url)
        position = child.meta.get("end", position)


def _inline_uses(token: Token) -> Iterator[LinkUse]:
    """Yield the link destinations and bare URLs of one inline token."""
    yield from _uses_in_children(
        token.children or (), _source_start_line(token), token.content
    )


def collect_link_uses(text: str) -> list[LinkUse]:
    """
    Return every link destination and bare URL from the Markdown in ``text``.

    Duplicates are kept, in source order. ``iter_link_targets`` sorts and
    deduplicates this list. The text is parsed as CommonMark, so containers
    and code blocks decide what is a link: inline links, images, autolinks and
    reference definitions (including unused ones) are destinations, and code
    spans and code blocks are not. A bare ``http://``, ``https://`` or ``//``
    URL in any other text, including raw HTML, is a destination too. Raw HTML
    ``href`` and ``src`` values are not read. A reference link is reported at
    its use and at its definition.
    """
    env: dict[str, Any] = {}
    uses: list[LinkUse] = []
    for token in _parser().parse(text, env):
        if token.type == "inline":
            uses.extend(_inline_uses(token))
        elif token.type == "html_block":
            start = _source_start_line(token)
            uses.extend(
                LinkUse(start + token.content.count("\n", 0, offset), url)
                for offset, url in _bare_urls(token.content)
            )
    uses.extend(
        LinkUse(reference["map"][0] + 1, reference["href"])
        for reference in env.get("references", {}).values()
    )
    return [use for use in uses if use.target]


def iter_link_targets(text: str) -> list[LinkUse]:
    """Return unique destinations from ``text``, earliest line first."""
    found: list[LinkUse] = []
    seen: set[LinkUse] = set()
    for use in sorted(collect_link_uses(text), key=lambda item: item.line):
        if use not in seen:
            seen.add(use)
            found.append(use)
    return found


def iter_parsed_inline_tokens(text: str) -> Iterator[Token]:
    """
    Yield the inline children of ``text`` after the same parse the checker uses.

    This exists for the test that every active inline rule records a source span.
    """
    for token in _parser().parse(text):
        if token.type == "inline":
            yield from token.children or ()


def is_in_page_anchor(target: str) -> bool:
    """Return True when ``target`` is a same-document ``#`` fragment only."""
    return bool(target) and target.startswith("#") and not target.startswith("#/")


def is_https_absolute(target: str) -> bool:
    """Return True when ``target`` is an absolute ``https://`` URL."""
    parsed = urlparse(target)
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def tag_for_notes(filename: str) -> str | None:
    """Return the release tag encoded in a ``vX.Y.Z.md`` file name, if any."""
    match = VERSION_FILE.fullmatch(filename)
    return match.group(1) if match else None


def _canonical_host(hostname: str) -> str:
    """Return a lowercase host, without a trailing dot or a leading ``www.``."""
    return hostname.casefold().rstrip(".").removeprefix("www.")


def _is_this_repo(owner: str, repo: str) -> bool:
    """Return True when owner and repo name this repository, ignoring case."""
    return (owner.casefold(), repo.casefold().removesuffix(".git")) in REPO_NAMES


_GITHUB_FILE_PARTS = 4
_RAW_FILE_PARTS = 3


def repo_file_target(target: str) -> str | None:
    """
    Return the ref if ``target`` is a file link into this repository.

    One parser covers GitHub host aliases (including ``raw.github.com`` and a
    trailing dot on the host), every file path kind (``blob``, ``tree``,
    ``raw``, ``blame``), ``raw.githubusercontent.com``, and any case of the
    owner or repository name. Compare, issue and other non-file URLs return
    None.
    """
    parsed = urlparse(target)
    host = _canonical_host(parsed.hostname or "")
    parts = [unquote(part) for part in (parsed.path or "").split("/") if part]
    if host in GITHUB_HOSTS:
        if len(parts) < _GITHUB_FILE_PARTS:
            return None
        owner, repo, kind, ref, *_rest = parts
        if kind.casefold() not in GITHUB_FILE_KINDS or not _is_this_repo(owner, repo):
            return None
        return ref
    if host in RAW_HOSTS:
        if len(parts) < _RAW_FILE_PARTS:
            return None
        owner, repo, ref, *_rest = parts
        if not _is_this_repo(owner, repo):
            return None
        return ref
    return None


def _rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def note_files(root: Path) -> list[Path]:
    """Return markdown files under ``docs/release-notes/`` only."""
    notes = root / NOTES_DIR
    if not notes.is_dir():
        return []
    return sorted(path for path in notes.glob("*.md") if path.is_file())


def findings_for_file(path: Path, *, root: Path) -> list[str]:
    """Return lint findings for one notes file."""
    rel = _rel(path, root)
    tag = tag_for_notes(path.name)
    findings: list[str] = []
    for link in iter_link_targets(path.read_text(encoding="utf-8")):
        if is_in_page_anchor(link.target):
            continue
        loc = f"{rel}:{link.line}"
        if not is_https_absolute(link.target):
            findings.append(f"{loc}: {link.target!r} is not an absolute https:// URL")
            continue
        if tag is None:
            continue
        ref = repo_file_target(link.target)
        if ref is not None and ref != tag:
            findings.append(f"{loc}: {link.target!r} is not pinned to {tag}")
    return findings


def check_tree(
    root: Path,
    *,
    allowlist: Iterable[str] | None = None,
) -> list[str]:
    """
    Return all findings under ``root``.

    Uses ``allowlist`` when given, otherwise ``ALLOWLIST``. An allowlisted
    file that no longer has findings must be dropped from the list.
    """
    allowed = frozenset(ALLOWLIST if allowlist is None else allowlist)
    findings: list[str] = []
    seen: set[str] = set()
    for path in note_files(root):
        rel = _rel(path, root)
        seen.add(rel)
        file_findings = findings_for_file(path, root=root)
        if rel in allowed:
            if not file_findings:
                findings.append(
                    f"{rel}: drop this path from the legacy allowlist; "
                    "it no longer needs the exception"
                )
            continue
        findings.extend(file_findings)
    findings.extend(
        f"{rel}: drop this path from the legacy allowlist; the file is gone"
        for rel in sorted(allowed - seen)
    )
    return findings


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 1 when any release-notes file fails the check."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "root",
        nargs="?",
        type=Path,
        default=REPO_ROOT,
        help="repository root (default: this repository)",
    )
    args = parser.parse_args(argv)
    findings = check_tree(args.root.resolve())
    for line in findings:
        sys.stdout.write(f"{line}\n")
    if findings:
        return 1
    sys.stdout.write("release-notes links: ok\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
