"""Behaviour of the ``diffcov`` step of scripts/gate.sh in a throwaway repository."""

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
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env={**os.environ, **env},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return process.returncode or 0, output.decode()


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
