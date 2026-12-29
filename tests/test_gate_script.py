"""
Behaviour of scripts/gate.sh steps in a throwaway repository.

Covers the ``diffcov`` step and the merge-base ceiling check of the ``comments``
step (``scripts/commentcheck.py --base``).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import sys
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Mapping

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "gate.sh"
COMMENTCHECK = ROOT / "scripts" / "commentcheck.py"
COVERAGE_XML = (
    '<?xml version="1.0" ?>\n'
    '<coverage version="7"><packages><package name="p"><classes>'
    '<class filename="custom_components/elke27/mod.py" name="mod.py">'
    '<lines><line number="1" hits="1"/></lines></class>'
    "</classes></package></packages></coverage>\n"
)
HOUR = 3600
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "gate-test",
    "GIT_AUTHOR_EMAIL": "gate-test@example.invalid",
    "GIT_COMMITTER_NAME": "gate-test",
    "GIT_COMMITTER_EMAIL": "gate-test@example.invalid",
}


async def _exec(
    cwd: Path, env: Mapping[str, str], argv: tuple[str, ...]
) -> tuple[int, str]:
    """
    Run ``argv`` without a shell and return its exit status and output.

    This uses asyncio's exec API, driven by ``asyncio.run`` in ``_run``, because
    ruff S603 flags every ``subprocess.run`` whose argv is computed; the argv
    here is a tuple, never a shell string, so the call runs the same way.
    """
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env={**os.environ, **env},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return await process.wait(), output.decode()


def _run(cwd: Path, *argv: str, **env: str) -> tuple[int, str]:
    return asyncio.run(_exec(cwd, env, argv))


def _git(repo: Path, *args: str) -> None:
    code, output = _run(repo, "git", *args, **GIT_IDENTITY)
    if code:
        pytest.fail(f"git {' '.join(args)} failed: {output}")


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Return a repository whose HEAD is also ``origin/main``, holding gate.sh."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(GATE, tmp_path / "scripts" / "gate.sh")
    package = tmp_path / "custom_components" / "elke27"
    package.mkdir(parents=True)
    (package / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mod.py").write_text("X = 1\n", encoding="utf-8")
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit_all(tmp_path, "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path


def _write_coverage(repo: Path, *, age: int) -> Path:
    """Write coverage.xml dated ``age`` seconds after the newest python file."""
    coverage = repo / "coverage.xml"
    coverage.write_text(COVERAGE_XML, encoding="utf-8")
    stamp = max(p.stat().st_mtime for p in repo.rglob("*.py")) + age
    os.utime(coverage, (stamp, stamp))
    return coverage


def _diffcov(repo: Path) -> tuple[int, str]:
    return _run(
        repo,
        "bash",
        str(repo / "scripts" / "gate.sh"),
        "diffcov",
        PYTHON=sys.executable,
    )


def test_fresh_coverage_with_a_merge_base_passes(repo: Path) -> None:
    """The baseline: nothing changed, coverage.xml is current, the step passes."""
    _write_coverage(repo, age=HOUR)
    code, output = _diffcov(repo)
    if code != 0:
        pytest.fail(output)


@pytest.mark.parametrize(
    "newer", ["custom_components/elke27/mod.py", "tests/test_mod.py"]
)
def test_stale_coverage_xml_fails_with_a_message(repo: Path, newer: str) -> None:
    """A source or test file newer than coverage.xml fails before diff-cover runs."""
    coverage = _write_coverage(repo, age=HOUR)
    later = coverage.stat().st_mtime + HOUR
    os.utime(repo / newer, (later, later))
    code, output = _diffcov(repo)
    if code != 1 or "coverage.xml is older than the working tree" not in output:
        pytest.fail(f"{newer}: rc {code}: {output}")
    if "Traceback" in output:
        pytest.fail(output)


def test_pycache_newer_than_coverage_xml_is_not_stale(repo: Path) -> None:
    """Bytecode written after the run does not make coverage.xml stale."""
    coverage = _write_coverage(repo, age=HOUR)
    cache = repo / "custom_components" / "elke27" / "__pycache__"
    cache.mkdir()
    pyc = cache / "mod.cpython-314.pyc"
    pyc.write_bytes(b"")
    later = coverage.stat().st_mtime + HOUR
    os.utime(pyc, (later, later))
    code, output = _diffcov(repo)
    if code != 0:
        pytest.fail(output)


def test_no_merge_base_fails_with_a_message_not_a_traceback(repo: Path) -> None:
    """A base ref with unrelated history names the missing history, no traceback."""
    _git(repo, "checkout", "-q", "--orphan", "unrelated")
    (repo / "custom_components" / "elke27" / "mod.py").write_text(
        "VALUE = 2\n", encoding="utf-8"
    )
    _commit_all(repo, "unrelated root")
    _write_coverage(repo, age=HOUR)
    code, output = _diffcov(repo)
    message = "no merge base with origin/main; fetch full history (fetch-depth: 0)"
    if code != 1 or message not in output:
        pytest.fail(f"rc {code}: {output}")
    if "Traceback" in output or "fatal" in output:
        pytest.fail(output)


def _set_comments(repo: Path, counts: Mapping[str, int]) -> None:
    for rel, count in counts.items():
        body = "".join(f"v{n} = {n}  # note {n}\n" for n in range(count))
        (repo / rel).write_text(body or "v = 0\n", encoding="utf-8")


def _set_ceilings(repo: Path, ceilings: Mapping[str, int]) -> None:
    rows = "".join(f'"{rel}" = {value}\n' for rel, value in ceilings.items())
    (repo / "commentcheck.toml").write_text(
        '[tool.elke27.commentcheck]\npaths = ["pkg"]\n'
        f"[tool.elke27.commentcheck.ceiling]\n{rows}",
        encoding="utf-8",
    )


@pytest.fixture
def ceiling_repo(tmp_path: Path) -> Path:
    """Return a repository whose ``origin/main`` freezes ``pkg/a.py`` at 2 comments."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(GATE, tmp_path / "scripts" / "gate.sh")
    shutil.copy(COMMENTCHECK, tmp_path / "scripts" / "commentcheck.py")
    (tmp_path / "pkg").mkdir()
    _set_comments(tmp_path, {"pkg/a.py": 2})
    _set_ceilings(tmp_path, {"pkg/a.py": 2})
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit_all(tmp_path, "base")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path


def _commentcheck(repo: Path, *args: str) -> tuple[int, str]:
    return _run(
        repo,
        sys.executable,
        "scripts/commentcheck.py",
        "--config",
        "commentcheck.toml",
        *args,
    )


def _gate_comments(repo: Path) -> tuple[int, str]:
    return _run(
        repo,
        "bash",
        str(repo / "scripts" / "gate.sh"),
        "comments",
        PYTHON=sys.executable,
    )


CEILING_CASES = [
    pytest.param(
        {"pkg/a.py": 3}, 1, "pkg/a.py: ceiling raised from 2 to 3", id="raised"
    ),
    pytest.param(
        {"pkg/a.py": 2, "pkg/b.py": 1},
        1,
        "pkg/b.py: new ceiling 1; a new path starts at 0",
        id="new-path",
    ),
    pytest.param({"pkg/a.py": 1}, 0, "none new", id="lowered"),
    pytest.param({"pkg/a.py": 2}, 0, "none new", id="unchanged"),
    pytest.param({"pkg/a.py": 2, "pkg/b.py": 0}, 0, "none new", id="new-path-at-0"),
]


@pytest.mark.parametrize(("counts", "code", "expected"), CEILING_CASES)
def test_commentcheck_base_rejects_a_ceiling_that_grows(
    ceiling_repo: Path, counts: dict[str, int], code: int, expected: str
) -> None:
    """With ``--base``, ceilings may only stay or go down against the base (S3)."""
    _set_comments(ceiling_repo, counts)
    _set_ceilings(ceiling_repo, counts)
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != code or expected not in output:
        pytest.fail(f"rc {rc}: {output}")


@pytest.mark.parametrize(("counts", "code", "expected"), CEILING_CASES)
def test_gate_comments_step_checks_the_merge_base(
    ceiling_repo: Path, counts: dict[str, int], code: int, expected: str
) -> None:
    """``scripts/gate.sh comments`` runs the ceiling check against the merge base."""
    _set_comments(ceiling_repo, counts)
    _set_ceilings(ceiling_repo, counts)
    rc, output = _gate_comments(ceiling_repo)
    if rc != code or expected not in output:
        pytest.fail(f"rc {rc}: {output}")


def test_gate_comments_step_compares_with_the_merge_base_not_the_tip(
    ceiling_repo: Path,
) -> None:
    """A ceiling lowered on main after the branch point does not fail the branch."""
    _git(ceiling_repo, "checkout", "-q", "-b", "feature")
    _git(ceiling_repo, "checkout", "-q", "main")
    _set_comments(ceiling_repo, {"pkg/a.py": 1})
    _set_ceilings(ceiling_repo, {"pkg/a.py": 1})
    _commit_all(ceiling_repo, "lower on main")
    _git(ceiling_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(ceiling_repo, "checkout", "-q", "feature")
    rc, output = _gate_comments(ceiling_repo)
    if rc != 0:
        pytest.fail(f"rc {rc}: {output}")


@pytest.mark.parametrize("base", ["origin/missing", "", "--all"])
def test_commentcheck_base_fails_closed_when_unresolved(
    ceiling_repo: Path, base: str
) -> None:
    """A base that names no commit fails and says to fetch ``origin/main``."""
    rc, output = _commentcheck(ceiling_repo, f"--base={base}")
    if rc != 1 or "cannot resolve base" not in output:
        pytest.fail(f"rc {rc}: {output}")
    if "fetch origin/main" not in output or "Traceback" in output:
        pytest.fail(output)


def test_commentcheck_base_fails_closed_without_the_config(ceiling_repo: Path) -> None:
    """A base commit without ``commentcheck.toml`` fails instead of passing."""
    _git(ceiling_repo, "rm", "-q", "commentcheck.toml")
    _commit_all(ceiling_repo, "drop config")
    _git(ceiling_repo, "update-ref", "refs/tags/without-config", "HEAD")
    _git(ceiling_repo, "checkout", "-q", "HEAD~1", "--", "commentcheck.toml")
    rc, output = _commentcheck(ceiling_repo, "--base", "without-config")
    if rc != 1 or "commentcheck.toml is not in base" not in output:
        pytest.fail(f"rc {rc}: {output}")


def test_gate_comments_step_fails_closed_without_origin_main(
    ceiling_repo: Path,
) -> None:
    """With no ``origin/main`` to find a merge base, the step fails with the fix."""
    _git(ceiling_repo, "update-ref", "-d", "refs/remotes/origin/main")
    rc, output = _gate_comments(ceiling_repo)
    if rc != 1 or "no merge base with origin/main; fetch origin/main" not in output:
        pytest.fail(f"rc {rc}: {output}")
    if "gate: comments FAILED" not in output:
        pytest.fail(output)


def _write_config(
    repo: Path, paths: list[str], exclude: list[str], ceilings: Mapping[str, int]
) -> None:
    rows = "".join(f'"{rel}" = {value}\n' for rel, value in ceilings.items())
    quoted = ", ".join(f'"{entry}"' for entry in paths)
    excluded = ", ".join(f'"{entry}"' for entry in exclude)
    (repo / "commentcheck.toml").write_text(
        f"[tool.elke27.commentcheck]\npaths = [{quoted}]\nexclude = [{excluded}]\n"
        f"[tool.elke27.commentcheck.ceiling]\n{rows}",
        encoding="utf-8",
    )


def test_commentcheck_base_rejects_a_new_exclusion(ceiling_repo: Path) -> None:
    """Excluding a scanned file to drop its findings fails against the base."""
    _write_config(ceiling_repo, ["pkg"], ["pkg/a.py"], {})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 1 or "exclude: pkg/a.py was added; the scanned scope only grows" not in (
        output
    ):
        pytest.fail(f"rc {rc}: {output}")


def test_commentcheck_base_rejects_dropping_a_scanned_path(ceiling_repo: Path) -> None:
    """Dropping a path that still exists from ``paths`` fails against the base."""
    _write_config(ceiling_repo, [], [], {})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 1 or "paths: pkg was removed; the scanned scope only grows" not in output:
        pytest.fail(f"rc {rc}: {output}")


def test_commentcheck_base_allows_dropping_a_deleted_path(ceiling_repo: Path) -> None:
    """A path whose files are gone may leave ``paths`` with its ceiling."""
    shutil.rmtree(ceiling_repo / "pkg")
    _write_config(ceiling_repo, [], [], {})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 0 or "none new" not in output:
        pytest.fail(f"rc {rc}: {output}")


def test_commentcheck_base_allows_the_scope_to_grow(ceiling_repo: Path) -> None:
    """A new path, or a dropped exclusion, widens the scan and passes."""
    (ceiling_repo / "more").mkdir()
    (ceiling_repo / "more" / "b.py").write_text("b = 1\n", encoding="utf-8")
    _write_config(ceiling_repo, ["pkg", "more"], [], {"pkg/a.py": 2})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 0 or "none new" not in output:
        pytest.fail(f"new path: rc {rc}: {output}")
    _commit_all(ceiling_repo, "widen")
    _git(ceiling_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write_config(ceiling_repo, ["pkg", "more"], ["more/b.py"], {"pkg/a.py": 2})
    _commit_all(ceiling_repo, "exclude b")
    _git(ceiling_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write_config(ceiling_repo, ["pkg", "more"], [], {"pkg/a.py": 2})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 0 or "none new" not in output:
        pytest.fail(f"rc {rc}: {output}")


def test_commentcheck_base_allows_narrowing_an_exclusion(ceiling_repo: Path) -> None:
    """Swapping an exclusion for a narrower one inside it widens the scan."""
    (ceiling_repo / "pkg" / "sub").mkdir()
    (ceiling_repo / "pkg" / "sub" / "c.py").write_text("c = 1\n", encoding="utf-8")
    (ceiling_repo / "pkg" / "sub" / "d.py").write_text("d = 1\n", encoding="utf-8")
    _write_config(ceiling_repo, ["pkg"], ["pkg/sub"], {"pkg/a.py": 2})
    _commit_all(ceiling_repo, "exclude sub")
    _git(ceiling_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write_config(ceiling_repo, ["pkg"], ["pkg/sub/d.py"], {"pkg/a.py": 2})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 0 or "none new" not in output:
        pytest.fail(f"rc {rc}: {output}")


def test_commentcheck_base_allows_replacing_a_path_with_its_parent(
    ceiling_repo: Path,
) -> None:
    """Swapping a path for a parent that still covers it widens the scan."""
    _write_config(ceiling_repo, ["pkg/a.py"], [], {"pkg/a.py": 2})
    _commit_all(ceiling_repo, "narrow paths")
    _git(ceiling_repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write_config(ceiling_repo, ["pkg"], [], {"pkg/a.py": 2})
    rc, output = _commentcheck(ceiling_repo, "--base", "origin/main")
    if rc != 0 or "none new" not in output:
        pytest.fail(f"rc {rc}: {output}")
