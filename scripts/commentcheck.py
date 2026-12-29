#!/usr/bin/env python3
"""
Report comments that break the comment convention, against a per-file ceiling.

Code and config carry no explanatory comments; docstrings, names and tests carry
the explanation. A comment is allowed only when it is one of:

- a shebang on the first line;
- license text: a full-line comment that starts with
  ``SPDX-License-Identifier:`` or ``Copyright``;
- nothing but an upstream URL;
- a suppression with codes and a reason of at least three words after ``--``:
  ``noqa: CODE``, ``ruff: noqa: CODE``, ``type: ignore[code]``,
  ``pyright: ignore[code]``, ``pragma: no cover`` or ``pragma: no branch``;
- in a config file, the reason for a rule code: a comment on the line that names
  the code, or a full-line comment directly above that line or above a
  per-file-ignores entry;
- in a config file, the reason on an entry of an ``exclude`` or
  ``extend-exclude`` list, or on a one-line list with a single entry (those
  reasons are required).

Shell scripts, ``.gitignore`` and ``.gitattributes`` get none of the config
allowances. A leading byte order mark is skipped in config files. In YAML the
first ``#`` on a line outside every token the PyYAML scanner reads is a comment,
even with no whitespace before it, so the apostrophe in ``name: Mitch's job`` is
text; a comment on a block scalar's ``|`` or ``>`` header line still counts, and
a YAML file that does not parse fails the check. In ``.gitignore`` only a line
that starts with ``#`` is a comment; in ``.gitattributes`` so is a line whose
first non-blank character is ``#``.

Every other comment is a finding. Existing findings are frozen per file in the
``ceiling`` table of ``[tool.elke27.commentcheck]``; the counts must match
exactly, so a fixed comment lowers its entry in the same change. Ceilings only
go down and the scope only grows: with ``--base REF`` the config is compared with
``commentcheck.toml`` at ``REF``, and a raised ceiling, a new path with a ceiling
above 0, a new ``exclude`` entry the base did not already exclude, or a dropped
``paths`` entry that still exists and is no longer covered fails. A base that
cannot be read fails too.

Usage: ``python scripts/commentcheck.py [--config commentcheck.toml] [--base REF]``.
Prints ``path:line text`` for each finding in a file over its ceiling, names
entries to lower, names raised ceilings, and exits 1 on any of them. ``--counts``
prints the current per-file counts as a TOML table instead.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import io
from pathlib import Path
import re
import sys
import tokenize
import tomllib
from typing import TYPE_CHECKING, Any, Literal

import yaml

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

type Syntax = Literal["toml", "yaml", "gitignore", "gitattributes", "plain"]

SHELL_SHEBANG = "#!"
CONFIG_SUFFIXES = {".toml", ".ini", ".cfg", ".txt", ".yml", ".yaml", ".sh"}
MIN_REASON_WORDS = 3
GIT_DOTFILES = {".gitignore", ".gitattributes"}
FETCH_HINT = "fetch origin/main (git fetch origin main; in CI, fetch-depth: 0)"
MULTILINE_QUOTES = {'"""', "'''"}

URL_ONLY = re.compile(r"https?://\S+")
LICENSE = re.compile(r"(?:SPDX-License-Identifier:|Copyright\b)")
CODE_LIST = r"[A-Za-z]+[0-9]+(?:[\s,]+[A-Za-z]+[0-9]+)*"
SUPPRESSION = re.compile(
    rf"^(?:(?:ruff:\s*)?noqa(?P<noqa>:\s*{CODE_LIST})?"
    r"|(?:type|pyright):\s*ignore(?P<codes>\[[^\]]+\])?"
    r"|pragma:\s*no\s+(?:cover|branch))",
    re.IGNORECASE,
)
RULE_CODE = re.compile(r"[\"'][A-Z]{1,4}[0-9]{2,4}[\"']")
PER_FILE_ENTRY = re.compile(r"^\s*[\"'][^\"']+[\"']\s*=\s*\[")
EXCLUDE_LIST = re.compile(r"^\s*(?:extend-)?exclude\s*=\s*\[")
LIST_ENTRY = re.compile(r"^\s*[\"'][^\"']+[\"']\s*,?\s*$")
ONE_LINE_EXCLUDE = re.compile(
    r"^\s*(?:extend-)?exclude\s*=\s*\[\s*[\"'][^\"']+[\"']\s*,?\s*\]\s*$"
)


class BaseError(Exception):
    """The base ceilings cannot be read, so the check fails closed."""


class YamlError(Exception):
    """A YAML file does not parse, so its comments cannot be found."""


@dataclass(frozen=True, order=True)
class Finding:
    """One disallowed comment."""

    path: str
    line: int
    text: str

    def render(self) -> str:
        """Return the one-line report form."""
        return f"{self.path}:{self.line} {self.text}"


@dataclass
class Config:
    """Scope and ceiling, with paths relative to the config file's directory."""

    root: Path
    paths: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    ceiling: dict[str, int] = field(default_factory=dict)

    @classmethod
    def load(cls, config_file: Path) -> Config:
        """Read ``[tool.elke27.commentcheck]`` from a TOML file."""
        return cls.parse(config_file, config_file.read_text(encoding="utf-8"))

    @classmethod
    def parse(cls, config_file: Path, text: str) -> Config:
        """Read ``[tool.elke27.commentcheck]`` from the TOML text of ``config_file``."""
        section = _section(text)
        return cls(
            root=config_file.resolve().parent,
            paths=list(section.get("paths", [])),
            exclude=list(section.get("exclude", [])),
            ceiling=_ceiling(section),
        )

    def covers(self, rel: str) -> bool:
        """Return True when ``rel`` is a configured path or under one."""
        return any(rel == p or rel.startswith(f"{p.rstrip('/')}/") for p in self.paths)

    def excluded(self, rel: str) -> bool:
        """Return True when ``rel`` is an excluded file or under an excluded dir."""
        return any(
            rel == e or rel.startswith(f"{e.rstrip('/')}/") for e in self.exclude
        )


def _section(text: str) -> dict[str, Any]:
    data = tomllib.loads(text)
    section: dict[str, Any] = (
        data.get("tool", {}).get("elke27", {}).get("commentcheck", {})
    )
    return section


def _ceiling(section: dict[str, Any]) -> dict[str, int]:
    return {str(k): int(v) for k, v in section.get("ceiling", {}).items()}


def is_shell_script(path: Path) -> bool:
    """Return True for an extensionless file that starts with a shebang."""
    if path.suffix:
        return False
    try:
        with path.open("rb") as handle:
            return handle.read(2) == SHELL_SHEBANG.encode()
    except OSError:
        return False


def in_scope(path: Path) -> bool:
    """Return True for files this checker reads."""
    return (
        path.suffix == ".py"
        or path.suffix in CONFIG_SUFFIXES
        or path.name in GIT_DOTFILES
        or is_shell_script(path)
    )


def syntax_of(path: Path) -> Syntax:
    """Return how ``#`` comments are found in a config file."""
    if path.suffix == ".toml":
        return "toml"
    if path.suffix in {".yml", ".yaml"}:
        return "yaml"
    if path.name == ".gitignore":
        return "gitignore"
    if path.name == ".gitattributes":
        return "gitattributes"
    return "plain"


def gets_config_allowances(path: Path) -> bool:
    """Return False for files whose comments never explain a rule or exclusion."""
    return not (
        path.suffix == ".sh" or path.name in GIT_DOTFILES or is_shell_script(path)
    )


def iter_files(config: Config) -> list[Path]:
    """Every in-scope file under the configured paths, minus exclusions."""
    out: set[Path] = set()
    for entry in config.paths:
        base = config.root / entry
        candidates = base.rglob("*") if base.is_dir() else [base]
        for path in candidates:
            if not path.is_file() or not in_scope(path):
                continue
            rel = path.relative_to(config.root).as_posix()
            if "__pycache__" in rel or config.excluded(rel):
                continue
            out.add(path)
    return sorted(out)


def _reason_words(text: str) -> int:
    _, sep, reason = text.partition("--")
    return len(reason.split()) if sep else 0


def suppression_ok(body: str) -> bool | None:
    """
    Classify a suppression comment body.

    Returns None when ``body`` is not a suppression, True when it names its
    codes and gives a reason after ``--``, False otherwise.
    """
    match = SUPPRESSION.match(body)
    if match is None:
        return None
    lowered = body.lower()
    if "noqa" in lowered.split("--")[0] and not match.group("noqa"):
        return False
    if lowered.startswith(("type:", "pyright:")) and not match.group("codes"):
        return False
    return _reason_words(body[match.end() :]) >= MIN_REASON_WORDS


def allowed(body: str, *, first_line: bool, raw: str, full_line: bool) -> bool:
    """
    Return True when a comment body is one of the allowed forms.

    ``full_line`` is False for a comment after code on the same line; a shebang
    or license comment must stand on its own line.
    """
    if full_line and first_line and raw.startswith(SHELL_SHEBANG):
        return True
    if (full_line and LICENSE.match(body)) or URL_ONLY.fullmatch(body):
        return True
    return bool(suppression_ok(body))


def python_comments(source: str) -> Iterator[tuple[int, str, str]]:
    """Yield ``(line, raw comment, code before it)`` for each comment token."""
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            yield tok.start[0], tok.string, tok.line[: tok.start[1]]


def _hash_index(line: str) -> int | None:
    quote: str | None = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in {"'", '"'}:
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return index
    return None


def _skip_quoted(line: str, index: int, state: str) -> tuple[int, str | None]:
    """Advance through string content from ``index``; return ``(index, state)``."""
    quote = state[0]
    multiline = state in MULTILINE_QUOTES
    while index < len(line):
        char = line[index]
        if char == "\\" and quote == '"':
            index += 2
        elif char != quote:
            index += 1
        elif not multiline:
            return index + 1, None
        else:
            run = len(line) - index - len(line[index:].lstrip(quote))
            if run >= len(state):
                return index + run, None
            index += run
    return index, state if multiline else None


def toml_hash_indexes(source: str) -> dict[int, int]:
    """
    Return ``{line: column}`` for the ``#`` that starts a TOML comment on a line.

    A ``#`` inside a basic, literal or multi-line string is not a comment, and a
    comment needs no whitespace before it (``x = 1#c`` is a comment).
    """
    found: dict[int, int] = {}
    state: str | None = None
    for number, line in enumerate(source.splitlines(), 1):
        index = 0
        while index < len(line):
            if state is not None:
                index, state = _skip_quoted(line, index, state)
                continue
            char = line[index]
            if char == "#":
                found[number] = index
                break
            if char in {"'", '"'}:
                opener = char * 3 if line.startswith(char * 3, index) else char
                state = opener
                index += len(opener)
            else:
                index += 1
    return found


def _yaml_spans(source: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """
    Return ``((line, column), (line, column))`` spans of every YAML token.

    Lines are 1-based. A block scalar's span starts on the line after its ``|``
    or ``>`` header, so a comment on the header line stays outside it. Raises
    YamlError when the source does not scan and parse as YAML.
    """
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    try:
        for token in yaml.scan(source, Loader=yaml.SafeLoader):
            start, end = token.start_mark, token.end_mark
            begin = (start.line + 1, start.column)
            if isinstance(token, yaml.ScalarToken) and token.style in {"|", ">"}:
                begin = (start.line + 2, 0)
            spans.append((begin, (end.line + 1, end.column)))
        list(yaml.parse(source, Loader=yaml.SafeLoader))
    except yaml.YAMLError as error:
        detail = " ".join(str(error).split())
        msg = f"does not parse as YAML: {detail}"
        raise YamlError(msg) from error
    return spans


def yaml_hash_indexes(source: str) -> dict[int, int]:
    """
    Return ``{line: column}`` for the ``#`` that starts a YAML comment on a line.

    The first ``#`` on a line that lies outside every token span from ``yaml.scan``
    starts a comment, with or without whitespace before it (``k: 'a'#c``). Raises
    YamlError when the source does not parse.
    """
    spans = _yaml_spans(source)
    found: dict[int, int] = {}
    for number, line in enumerate(source.splitlines(), 1):
        for index, char in enumerate(line):
            if char == "#" and not any(
                begin <= (number, index) < end for begin, end in spans
            ):
                found[number] = index
                break
    return found


def hash_indexes(source: str, *, syntax: Syntax) -> dict[int, int]:
    """Return ``{line: column}`` of each comment-starting ``#`` in a config file."""
    if syntax == "toml":
        return toml_hash_indexes(source)
    if syntax == "yaml":
        return yaml_hash_indexes(source)
    lines = source.splitlines()
    if syntax == "gitignore":
        return {n: 0 for n, line in enumerate(lines, 1) if line.startswith("#")}
    if syntax == "gitattributes":
        return {
            number: len(line) - len(stripped)
            for number, line in enumerate(lines, 1)
            if (stripped := line.lstrip(" \t")).startswith("#")
        }
    return {
        number: index
        for number, line in enumerate(lines, 1)
        if (index := _hash_index(line)) is not None
    }


def config_comments(
    source: str,
    hashes: dict[int, int],
) -> Iterator[tuple[int, str, str]]:
    """Yield ``(line, raw comment, code before it)`` for ``#`` comments."""
    lines = source.splitlines()
    for number, index in hashes.items():
        yield number, lines[number - 1][index:], lines[number - 1][:index]


def _explains_rule(lines: list[str], number: int, code: str) -> bool:
    if RULE_CODE.search(code):
        return True
    if code.strip():
        return False
    for following in lines[number:]:
        stripped = following.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return bool(RULE_CODE.search(following) or PER_FILE_ENTRY.match(following))
    return False


def exclusion_entry_lines(lines: list[str], hashes: dict[int, int]) -> set[int]:
    """Return the line numbers of string entries inside exclude lists."""
    entries: set[int] = set()
    inside = False
    for number, line in enumerate(lines, 1):
        index = hashes.get(number)
        code = line if index is None else line[:index]
        if EXCLUDE_LIST.match(code):
            if ONE_LINE_EXCLUDE.match(code):
                entries.add(number)
            inside = "]" not in code
            continue
        if inside:
            if LIST_ENTRY.match(code):
                entries.add(number)
            if "]" in code:
                inside = False
    return entries


def check_file(path: Path, rel: str) -> list[Finding]:
    """Return the disallowed comments in one file."""
    source = path.read_text(encoding="utf-8")
    findings: list[Finding] = []
    if path.suffix == ".py":
        for number, raw, code in python_comments(source):
            body = raw.lstrip("#").strip()
            if not allowed(
                body, first_line=number == 1, raw=raw, full_line=not code.strip()
            ):
                findings.append(Finding(rel, number, raw.strip()))
        return findings
    source = source.removeprefix("\ufeff")
    lines = source.splitlines()
    try:
        hashes = hash_indexes(source, syntax=syntax_of(path))
    except YamlError as error:
        msg = f"{rel} {error}"
        raise YamlError(msg) from error
    excluded_entries = exclusion_entry_lines(lines, hashes)
    allowances = gets_config_allowances(path)
    for number, raw, code in config_comments(source, hashes):
        body = raw.lstrip("#").strip()
        if allowed(body, first_line=number == 1, raw=raw, full_line=not code.strip()):
            continue
        if allowances and (
            _explains_rule(lines, number, code)
            or (number in excluded_entries and len(body.split()) >= MIN_REASON_WORDS)
        ):
            continue
        findings.append(Finding(rel, number, raw.strip()))
    return findings


def collect(config: Config) -> tuple[dict[str, list[Finding]], dict[str, str]]:
    """
    Return findings per relative path, and the files that do not parse.

    The first mapping holds files that have findings. The second maps each YAML
    file that does not parse to its report line; scanning goes on past it, and
    any entry in it fails the check.
    """
    out: dict[str, list[Finding]] = {}
    unparsed: dict[str, str] = {}
    for path in iter_files(config):
        rel = path.relative_to(config.root).as_posix()
        try:
            found = check_file(path, rel)
        except YamlError as error:
            unparsed[rel] = f"commentcheck: {error}"
            continue
        if found:
            out[rel] = found
    return out, unparsed


def compare(
    config: Config,
    found: dict[str, list[Finding]],
    skip: Collection[str] = (),
) -> list[str]:
    """Report each file outside ``skip`` whose count differs from its ceiling."""
    report: list[str] = []
    for rel in sorted((set(found) | set(config.ceiling)) - set(skip)):
        count = len(found.get(rel, []))
        limit = config.ceiling.get(rel, 0)
        if count > limit:
            report.append(f"{rel}: {count} disallowed comments, ceiling {limit}")
            report += [f"  {f.render()}" for f in found[rel]]
        elif count < limit:
            report.append(
                f"{rel}: {count} disallowed comments; lower the ceiling to {count}"
            )
    return report


async def _git_exec(root: Path, args: tuple[str, ...]) -> str | None:
    process = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(root),
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    output, _ = await process.communicate()
    return output.decode() if process.returncode == 0 else None


def git_output(root: Path, *args: str) -> str | None:
    """
    Return the stdout of ``git -C root *args``, or None when git fails.

    The argv runs without a shell through asyncio's exec API, as in
    ``tests/test_gate_script.py``. A missing git binary raises OSError rather
    than looking like an unresolved base.
    """
    return asyncio.run(_git_exec(root, args))


def base_config(config_file: Path, base: str) -> Config:
    """
    Return ``config_file`` as committed at ``base``.

    Raises BaseError when ``base`` does not name a commit or the config file is
    not in it.
    """
    root = config_file.resolve().parent
    commit = None
    if base and not base.startswith("-"):
        commit = git_output(
            root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"
        )
    if commit is None:
        msg = f"commentcheck: cannot resolve base {base!r}; {FETCH_HINT}"
        raise BaseError(msg)
    sha = commit.strip()
    text = git_output(root, "show", f"{sha}:./{config_file.name}")
    if text is None:
        msg = f"commentcheck: {config_file.name} is not in base {sha[:12]}"
        raise BaseError(msg)
    return Config.parse(config_file, text)


def raised(config: Config, base: Config) -> list[str]:
    """
    Report every way ``config`` loosens the check compared with ``base``.

    A ceiling above its base value, a new path with a ceiling above 0, an entry
    added to ``exclude`` that the base did not already exclude, and an entry
    dropped from ``paths`` that still exists on disk and no remaining entry
    covers all count.
    """
    report = [
        f"paths: {entry} was removed; the scanned scope only grows"
        for entry in sorted(set(base.paths) - set(config.paths))
        if (config.root / entry).exists() and not config.covers(entry)
    ]
    report += [
        f"exclude: {entry} was added; the scanned scope only grows"
        for entry in sorted(set(config.exclude) - set(base.exclude))
        if not base.excluded(entry)
    ]
    for rel, limit in sorted(config.ceiling.items()):
        before = base.ceiling.get(rel)
        if before is None and limit > 0:
            report.append(f"{rel}: new ceiling {limit}; a new path starts at 0")
        elif before is not None and limit > before:
            report.append(
                f"{rel}: ceiling raised from {before} to {limit}; ceilings only go down"
            )
    return report


def render_counts(found: dict[str, list[Finding]]) -> str:
    """Return the current counts as a TOML ceiling table."""
    rows = [f'"{rel}" = {len(items)}' for rel, items in sorted(found.items())]
    return "\n".join(["[tool.elke27.commentcheck.ceiling]", *rows])


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; returns 1 when any file differs from its ceiling."""
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").strip().splitlines()[0]
    )
    parser.add_argument("--config", type=Path, default=Path("commentcheck.toml"))
    parser.add_argument("--counts", action="store_true")
    parser.add_argument("--base", metavar="REF")
    args = parser.parse_args(argv)
    config = Config.load(args.config)
    found, unparsed = collect(config)
    if args.counts:
        sys.stdout.write(f"{render_counts(found)}\n")
        for line in unparsed.values():
            sys.stderr.write(f"{line}\n")
        return 1 if unparsed else 0
    report = [*unparsed.values(), *compare(config, found, skip=unparsed)]
    if args.base is not None:
        try:
            report += raised(config, base_config(args.config, args.base))
        except BaseError as error:
            report.append(str(error))
    for line in report:
        sys.stdout.write(f"{line}\n")
    if not report:
        total = sum(map(len, found.values()))
        sys.stdout.write(f"commentcheck: {total} frozen findings, none new\n")
    return 1 if report else 0


if __name__ == "__main__":
    sys.exit(main())
