"""Tests for scripts/loopcheck.py against fixtures in tests/loopcheck."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import re
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "loopcheck"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "loopcheck", ROOT / "scripts" / "loopcheck.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["loopcheck"] = module
    spec.loader.exec_module(module)
    return module


loopcheck = _load()


def _config(**overrides: object):
    config = loopcheck.Config(root=FIXTURES)
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _codes(name: str) -> list[tuple[str, int]]:
    path = FIXTURES / name
    findings = loopcheck.check_source(path.read_text(encoding="utf-8"), path, _config())
    return [(f.code, f.line) for f in findings]


BAD = {
    "bad_elk101_loop.py": [("ELK101", 5)],
    "bad_elk101_alias_loop.py": [("ELK101", 5)],
    "bad_elk102_loop.py": [("ELK002", 1), ("ELK102", 5), ("ELK102", 6)],
    "bad_elk103_loop.py": [("ELK002", 1), ("ELK103", 5)],
    "bad_elk104_loop.py": [("ELK104", 5)],
    "bad_elk104_alias_loop.py": [("ELK002", 1), ("ELK104", 5)],
    "bad_elk105_loop.py": [("ELK105", 2)],
    "bad_elk106_loop.py": [("ELK106", 9)],
    "bad_elk107_loop.py": [("ELK107", 2)],
    "bad_elk108_loop.py": [("ELK002", 1), ("ELK108", 6)],
    "bad_elk109_loop.py": [("ELK109", 5)],
    "bad_elk110_loop.py": [("ELK110", 5)],
    "bad_elk111_loop.py": [("ELK111", 6), ("ELK111", 10), ("ELK111", 14)],
    "bad_unsuffixed_imports_session.py": [("ELK001", 1)],
    "bad_noqa_no_reason_loop.py": [("ELK003", 5), ("ELK101", 5)],
    "bad_async_in_thread.py": [("ELK004", 1)],
}


@pytest.mark.parametrize(("name", "expected"), sorted(BAD.items()))
def test_bad_fixture_fails_with_exactly_its_code_and_line(
    name: str, expected: list[tuple[str, int]]
) -> None:
    assert sorted(_codes(name)) == sorted(expected)


@pytest.mark.parametrize(
    "name", ["good_loop.py", "good_thread.py", "good_noqa_with_reason_loop.py"]
)
def test_good_fixture_passes(name: str) -> None:
    assert _codes(name) == []


def test_every_code_has_a_bad_fixture() -> None:
    covered = {code for findings in BAD.values() for code, _ in findings}
    expected = {f"ELK00{n}" for n in range(1, 5)} | {
        f"ELK1{n:02d}" for n in range(1, 12)
    }
    assert expected <= covered


def test_stale_config_entry_is_elk005(tmp_path: Path) -> None:
    config = _config(
        loop_modules=[FIXTURES / "missing.py"], config_file=FIXTURES / "x.toml"
    )
    findings = loopcheck.check_paths([], config)
    assert [(f.code, f.line) for f in findings] == [("ELK005", 1)]


def test_configured_loop_module_gets_the_full_ban(tmp_path: Path) -> None:
    target = tmp_path / "client.py"
    target.write_text(
        "import time\n\n\ndef f():\n    time.sleep(1)\n", encoding="utf-8"
    )
    config = loopcheck.Config(root=tmp_path, loop_modules=[target])
    findings = loopcheck.check_paths([tmp_path], config)
    assert [(f.code, f.line) for f in findings] == [("ELK101", 5)]


def test_loop_path_directory_scopes_every_file(tmp_path: Path) -> None:
    pkg = tmp_path / "handlers"
    pkg.mkdir()
    (pkg / "zone.py").write_text("def f():\n    return input()\n", encoding="utf-8")
    config = loopcheck.Config(root=tmp_path, loop_paths=[pkg])
    findings = loopcheck.check_paths([tmp_path], config)
    assert [(f.code, f.render().split()[0]) for f in findings] == [
        ("ELK107", "handlers/zone.py:2:12")
    ]


def test_reasoned_noqa_cannot_silence_elk003(tmp_path: Path) -> None:
    target = tmp_path / "a_loop.py"
    target.write_text(
        "x = 1  # noqa: ELK003 -- reason given here  # type: ignore\n", encoding="utf-8"
    )
    findings = loopcheck.check_paths([target], loopcheck.Config(root=tmp_path))
    assert [f.code for f in findings] == ["ELK003"]


def test_cli_exits_nonzero_and_prints_path_line_col(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text("[tool.elke27.loopcheck]\nloop_modules = []\n", encoding="utf-8")
    (tmp_path / "b_loop.py").write_text(
        "import time\ntime.sleep(1)\n", encoding="utf-8"
    )
    assert loopcheck.main(["--config", str(cfg), str(tmp_path)]) == 1
    assert (
        capsys.readouterr().out.strip()
        == "b_loop.py:2:1 ELK101 time.sleep blocks the event loop"
    )


def test_cli_exits_zero_when_clean(tmp_path: Path) -> None:
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text("", encoding="utf-8")
    (tmp_path / "c_loop.py").write_text("x = 1\n", encoding="utf-8")
    assert loopcheck.main(["--config", str(cfg), str(tmp_path)]) == 0


def test_wired_into_lint() -> None:
    text = (ROOT / "scripts" / "lint").read_text(encoding="utf-8")
    pattern = (
        r"^python3 scripts/loopcheck\.py --config loopcheck\.toml "
        r"custom_components/elke27\s*$"
    )
    assert re.search(pattern, text, re.MULTILINE)


def test_loopcheck_toml_scopes_integration_not_vendor() -> None:
    config = loopcheck.Config.load(ROOT / "loopcheck.toml")
    assert config.is_loop(ROOT / "custom_components" / "elke27" / "sensor.py")
    assert not config.is_loop(ROOT / "scripts" / "loopcheck.py")


def test_syntax_error_is_one_elk000_finding_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text("", encoding="utf-8")
    (tmp_path / "broken_loop.py").write_text("x = 1\ndef f(:\n", encoding="utf-8")
    assert loopcheck.main(["--config", str(cfg), str(tmp_path)]) == 1
    out = capsys.readouterr().out.strip()
    assert out.startswith("broken_loop.py:2:")
    assert " ELK000 syntax error: " in out
    assert len(out.splitlines()) == 1


def test_nonexistent_path_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text("", encoding="utf-8")
    missing = tmp_path / "nope"
    with pytest.raises(SystemExit) as exc:
        loopcheck.main(["--config", str(cfg), str(missing)])
    assert exc.value.code == 2
    assert f"no such path: {missing}" in capsys.readouterr().err


def test_each_import_is_recorded_once() -> None:
    imports = loopcheck.ImportTable()
    imports.visit(ast.parse("from . import client\nfrom .hub_loop import Elke27Hub\n"))
    assert [(name, relative) for _, name, relative in imports.imports] == [
        ("client", True),
        ("hub_loop", True),
    ]


def test_builtin_open_and_io_open_are_elk105(tmp_path: Path) -> None:
    target = tmp_path / "f_loop.py"
    target.write_text(
        "import io\n\n\ndef f():\n    open('a')\n    io.open('b')\n",
        encoding="utf-8",
    )
    findings = loopcheck.check_paths([target], loopcheck.Config(root=tmp_path))
    assert [(f.code, f.line, f.message) for f in findings] == [
        ("ELK105", 5, "blocking file I/O open"),
        ("ELK105", 6, "blocking file I/O io.open"),
    ]


def _lock_and_queue_findings(tmp_path: Path, body: str) -> list[tuple[str, int]]:
    target = tmp_path / "w_loop.py"
    target.write_text(
        "import threading\nfrom queue import Queue\n\n\ndef f():\n"
        "    lock = threading.Lock()\n    q = Queue()\n" + body,
        encoding="utf-8",
    )
    findings = loopcheck.check_paths([target], loopcheck.Config(root=tmp_path))
    assert [(f.code, f.line) for f in findings if f.code == "ELK002"] == [("ELK002", 2)]
    return [(f.code, f.line) for f in findings if f.code != "ELK002"]


def test_timeout_keyword_makes_acquire_and_queue_calls_nonblocking(
    tmp_path: Path,
) -> None:
    body = (
        "    lock.acquire(timeout=1)\n    q.get(timeout=1)\n    q.put(1, timeout=1)\n"
    )
    assert _lock_and_queue_findings(tmp_path, body) == []


def test_single_positional_blocking_true_is_still_blocking(tmp_path: Path) -> None:
    body = "    lock.acquire(True)\n    q.get(True)\n    q.put(1, True)\n"
    assert _lock_and_queue_findings(tmp_path, body) == [
        ("ELK106", 8),
        ("ELK108", 9),
        ("ELK108", 10),
    ]


def test_positional_timeout_makes_acquire_nonblocking(tmp_path: Path) -> None:
    body = "    lock.acquire(True, 1)\n    q.get(True, 1)\n    q.put(1, True, 1)\n"
    assert _lock_and_queue_findings(tmp_path, body) == []


ELK111_SOURCES = {
    "reload": (
        "import importlib\nimport json\n\n\n"
        "def f():\n    return importlib.reload(json)\n"
    ),
    "importlib-dunder-import": (
        "import importlib\n\n\ndef f():\n    return importlib.__import__('json')\n"
    ),
    "from-import-import_module": (
        "from importlib import import_module\n\n\n"
        "def f():\n    return import_module('json')\n"
    ),
    "metadata-attribute-call": (
        "import importlib.metadata\n\n\n"
        "def f():\n    return importlib.metadata.version('elke27')\n"
    ),
    "importlib_metadata-backport": (
        "import importlib_metadata\n\n\n"
        "def f():\n    return importlib_metadata.version('elke27')\n"
    ),
    "pkg_resources": (
        "import pkg_resources\n\n\n"
        "def f():\n    return pkg_resources.get_distribution('elke27')\n"
    ),
    "import_module-in-async-def": (
        "import importlib\n\n\n"
        "async def f():\n    return importlib.import_module('json')\n"
    ),
    "metadata-in-async-def": (
        "from importlib.metadata import version\n\n\n"
        "async def f():\n    return version('elke27')\n"
    ),
    "getattr-import_module": (
        "import importlib\n\n\n"
        "def f():\n    return getattr(importlib, 'import_module')('json')\n"
    ),
    "builtins-dunder-import": (
        "import builtins\n\n\ndef f():\n    return builtins.__import__('json')\n"
    ),
    "pkg_resources-WorkingSet": (
        "import pkg_resources\n\n\ndef f():\n    return pkg_resources.WorkingSet()\n"
    ),
    "pkg_resources-Environment": (
        "import pkg_resources\n\n\ndef f():\n    return pkg_resources.Environment()\n"
    ),
    "find_spec": (
        "import importlib.util\n\n\n"
        "def f():\n    return importlib.util.find_spec('json')\n"
    ),
}


@pytest.mark.parametrize("source", ELK111_SOURCES.values(), ids=ELK111_SOURCES.keys())
def test_elk111_flags_each_matcher_entry(tmp_path: Path, source: str) -> None:
    """Each ELK111 entry and call form is flagged once, on the call line (D55)."""
    path = tmp_path / "probe_loop.py"
    path.write_text(source, encoding="utf-8")
    findings = loopcheck.check_source(source, path, loopcheck.Config(root=tmp_path))
    assert [(f.code, f.line) for f in findings] == [("ELK111", source.count("\n"))]


@pytest.mark.parametrize(
    "exception",
    [
        "importlib.metadata.PackageNotFoundError",
        "importlib_metadata.PackageNotFoundError",
        "pkg_resources.DistributionNotFound",
        "pkg_resources.VersionConflict",
    ],
)
def test_elk111_ignores_metadata_exception_classes(
    tmp_path: Path, exception: str
) -> None:
    """Building a metadata exception reads no files: not ELK111 (D55 N2)."""
    module = exception.rpartition(".")[0]
    source = f"import {module}\n\n\ndef f():\n    return {exception}('elke27')\n"
    path = tmp_path / "probe_loop.py"
    path.write_text(source, encoding="utf-8")
    assert loopcheck.check_source(source, path, loopcheck.Config(root=tmp_path)) == []


def _elk111(tmp_path: Path, source: str) -> list[tuple[str, int]]:
    path = tmp_path / "probe_loop.py"
    path.write_text(source, encoding="utf-8")
    findings = loopcheck.check_source(source, path, loopcheck.Config(root=tmp_path))
    return [(f.code, f.line) for f in findings]


@pytest.mark.parametrize(
    "call",
    [
        "importlib.metadata.distribution('elke27')",
        "importlib.metadata.distributions()",
        "importlib.metadata.files('elke27')",
        "importlib.metadata.requires('elke27')",
        "importlib.metadata.metadata('elke27')",
        "importlib.metadata.entry_points()",
        "importlib.metadata.packages_distributions()",
    ],
)
def test_elk111_flags_every_metadata_reader(tmp_path: Path, call: str) -> None:
    """Every importlib.metadata reader is ELK111; the no-I/O list is exceptions only."""
    source = f"import importlib.metadata\n\n\ndef f():\n    return {call}\n"
    assert _elk111(tmp_path, source) == [("ELK111", 5)]


def test_elk111_getattr_resolution_needs_builtin_getattr(tmp_path: Path) -> None:
    """A local function named like getattr does not resolve to the imported member."""
    source = (
        "import importlib\n\n\ndef pick(a, b):\n    return a\n\n\n"
        "def f():\n    return pick(importlib, 'import_module')('json')\n"
    )
    assert _elk111(tmp_path, source) == []
