# ruff: noqa: S101 -- asserts are the contract under test
"""
Guards for review findings that kept coming back.

Each test here turns a finding that Architect or Claude raised on several PRs
into a check, so CI catches it before review does:

- tests reaching into private members (ruff SLF001 is on; these tests stop new
  ``noqa`` escapes and private access ruff can't see);
- helpers imported from another test module instead of ``conftest.py``;
- strict xfails without ``raises=`` or a linked issue;
- docstrings that promise retry behaviour without a test pinning it;
- any ``getattr``/``hasattr`` call outside the allowlist instead of a typed member;
- new ``noqa`` escapes for broad ``except`` (BLE001);
- tests that build ``AreaState``, ``ZoneState`` or ``PanelSnapshot`` by hand (#249).

Legacy code is listed explicitly. The lists may only shrink: when you fix one,
lower or remove its entry (the equality checks fail until you do).
"""

from __future__ import annotations

import ast
import configparser
import datetime as dt
import importlib.util
from pathlib import Path
import re
import sys
import tokenize
from typing import TYPE_CHECKING

import pytest
import yaml

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "custom_components" / "elke27"
TESTS = ROOT / "tests"
THIS = Path(__file__).resolve()


def _files(base: Path) -> list[Path]:
    return sorted(base.rglob("*.py"))


def _rel(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _is_private(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def _literal_name(call: ast.Call) -> str | None:
    if len(call.args) > 1:
        arg = call.args[1]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
    return None


def _test_modules() -> list[Path]:
    return [p for p in _files(TESTS) if p.resolve() != THIS]


# --- noqa escapes for SLF001 / BLE001 ------------------------------------------

_NOQA = re.compile(r"#\s*(ruff:\s*)?noqa\b(?::([^#]*))?", re.IGNORECASE)
WATCHED = ("SLF001", "BLE001")

# "<file>:<code>" -> comments that silence it. The key ends in ":file" for a
# file-level ruff noqa header. Only real comments count (tokenized, so noqa text in
# strings and docstrings is ignored). Matching is case-insensitive, codes may be
# comma- or space-separated, and a bare noqa (no codes, line- or file-level)
# counts for every watched code. New tests use the public API and never add to
# this.
NOQA_CEILING: dict[str, int] = {
    "custom_components/elke27/coordinator.py:BLE001": 4,
    "custom_components/elke27/panel_mac.py:BLE001": 1,
    "tests/test_arming.py:SLF001": 1,
    "tests/test_availability.py:SLF001:file": 1,
    "tests/test_command_errors.py:SLF001:file": 1,
    "tests/test_commands.py:SLF001": 1,
    "tests/test_coordinator.py:SLF001:file": 1,
    "tests/test_coordinator_d3.py:SLF001:file": 1,
    "tests/test_services.py:SLF001": 3,
}


def _comments(path: Path) -> list[str]:
    with path.open("rb") as handle:
        return [
            tok.string
            for tok in tokenize.tokenize(handle.readline)
            if tok.type == tokenize.COMMENT
        ]


def _noqa_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in [*_files(SOURCE), *_test_modules()]:
        for comment in _comments(path):
            for match in _NOQA.finditer(comment):
                listed = (match.group(2) or "").strip()
                codes = set(re.split(r"[\s,]+", listed.upper()))
                for code in WATCHED:
                    if not listed or code in codes:
                        key = f"{_rel(path)}:{code}" + (
                            ":file" if match.group(1) else ""
                        )
                        counts[key] = counts.get(key, 0) + 1
    return counts


def test_no_new_noqa_for_private_access_or_broad_except() -> None:
    """SLF001/BLE001 escapes only shrink (repeat review finding)."""
    assert _noqa_counts() == NOQA_CEILING, (
        "Drive tests through public calls instead of silencing SLF001, and catch "
        "specific exceptions instead of silencing BLE001. If you removed an "
        "escape, lower NOQA_CEILING."
    )


# Private imports/reflection per test file, counted per private name. May only
# shrink: lower or drop an entry when you remove one.
LEGACY_PRIVATE_IMPORTS: dict[str, int] = {
    "tests/test_area_devices.py": 1,
    "tests/test_arming.py": 1,
    "tests/test_entities.py": 1,
    "tests/test_init.py": 1,
}


def test_tests_reach_no_private_library_members() -> None:
    """Private access ruff SLF001 cannot see: imports and getattr("_x")."""
    counts: dict[str, int] = {}
    for path in _test_modules():
        for node in ast.walk(_tree(path)):
            hits = 0
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                ("elke27_lib", "custom_components")
            ):
                hits = sum(1 for alias in node.names if _is_private(alias.name))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "setattr", "hasattr", "delattr"}
                and _is_private(_literal_name(node) or "")
            ):
                hits = 1
            if hits:
                counts[_rel(path)] = counts.get(_rel(path), 0) + hits
    assert counts == LEGACY_PRIVATE_IMPORTS, (
        "Use the public API instead of private imports/reflection. If you removed "
        "one, lower LEGACY_PRIVATE_IMPORTS."
    )


# --- helpers imported from other test modules -------------------------------------


# (importer, imported test module). Move these to conftest.py and drop the entry.
LEGACY_TEST_MODULE_IMPORTS = {
    ("tests/test_services.py", "test_commands"),
    ("tests/test_services.py", "test_entities"),
}


_TEST_PACKAGES = {"tests"}


def _is_own_test_module(module: str, *, relative: bool = False) -> bool:
    """Return True for ``test_x``, ``tests.test_x`` or a relative ``.test_x``."""
    parts = module.split(".")
    return parts[-1].startswith("test_") and (
        relative or len(parts) == 1 or parts[0] in _TEST_PACKAGES
    )


def _imported_test_modules(path: Path) -> set[str]:
    """
    Return every test module of this repo imported, in any import form.

    Covers import tests.test_x, import test_x, from tests.test_x import y,
    from tests import test_x and from . import test_x. A ``test_`` module of
    another package (``third_party.test_utils``) is not one of ours.
    """
    found: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if _is_own_test_module(a.name)}
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module and _is_own_test_module(module, relative=bool(node.level)):
                found.add(module)
            elif node.level or module in _TEST_PACKAGES:
                prefix = f"{module}." if module else "." * node.level
                found |= {
                    f"{prefix}{a.name}"
                    for a in node.names
                    if a.name.startswith("test_")
                }
    return found


def test_imported_test_modules_counts_only_this_repos_tests(tmp_path: Path) -> None:
    """Our own test modules count in every import form; another package's do not."""
    module = tmp_path / "test_sample.py"
    module.write_text(
        "import tests.test_a\n"
        "import test_b\n"
        "from tests.test_c import helper\n"
        "from tests import test_d\n"
        "from . import test_e\n"
        "from .test_f import helper\n"
        "import third_party.test_utils\n"
        "from third_party.test_utils import helper\n"
        "from third_party import test_utils\n"
        "import tests.helpers\n",
        encoding="utf-8",
    )
    assert _imported_test_modules(module) == {
        "tests.test_a",
        "test_b",
        "tests.test_c",
        "tests.test_d",
        ".test_e",
        "test_f",
    }


def test_no_helper_imports_between_test_modules() -> None:
    """Shared fakes and fixtures live in conftest.py, not in another test module."""
    found = {
        (_rel(path), module)
        for path in _test_modules()
        for module in _imported_test_modules(path)
    }
    assert found - LEGACY_TEST_MODULE_IMPORTS == set(), (
        "Move shared helpers to conftest.py"
    )
    assert LEGACY_TEST_MODULE_IMPORTS - found == set(), (
        "Drop fixed LEGACY_TEST_MODULE_IMPORTS"
    )


# --- xfail pairing ---------------------------------------------------------------

_ISSUE = re.compile(r"#\d+|/issues/\d+")


def _xfail_problems(path: Path) -> list[str]:
    tree = _tree(path)
    called = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}
    problems: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Attribute) and node.attr == "xfail"):
            continue
        where = f"{_rel(path)}:{node.lineno}"
        if isinstance(node.value, ast.Name) and node.value.id == "pytest":
            problems.append(f"{where}: imperative pytest.xfail(); use a marker")
            continue
        call = called.get(id(node))
        if call is None:
            problems.append(f"{where}: bare xfail; add raises= and reason='#<issue>'")
            continue
        keywords = {k.arg: k.value for k in call.keywords if k.arg}
        reason = keywords.get("reason")
        strict = keywords.get("strict")
        if "raises" not in keywords:
            problems.append(f"{where}: xfail without raises=")
        if strict is not None and not (
            isinstance(strict, ast.Constant) and strict.value is True
        ):
            problems.append(f"{where}: non-strict xfail")
        if not (
            isinstance(reason, ast.Constant)
            and isinstance(reason.value, str)
            and _ISSUE.search(reason.value)
        ):
            problems.append(f"{where}: xfail reason must link the open issue (#<n>)")
    return problems


def test_xfails_are_strict_and_paired_with_an_issue() -> None:
    """xfail_strict is on; every xfail names the exception and the issue it tracks."""
    config = configparser.ConfigParser()
    config.read(ROOT / "pytest.ini")
    assert config.getboolean("pytest", "xfail_strict", fallback=False)
    problems = [p for path in _test_modules() for p in _xfail_problems(path)]
    assert problems == []


# --- docstring retry claims --------------------------------------------------------

_CLAIM = re.compile(
    r"\b(resen[dt]|resend(?:s|ing)?|retr(?:y|ies|ied|ying))\b", re.IGNORECASE
)

# Public docstring that talks about retry/resend -> the behaviour tests that pin it,
# or "n/a: <why>" when the sentence is advice, not a behaviour claim.
DOCSTRING_CLAIMS: dict[str, tuple[str, ...] | str] = {
    "custom_components/elke27/coordinator.py::Elke27DataUpdateCoordinator"
    ".async_bypass_faulted_zones": (
        "tests/test_commands.py::test_partial_failure_names_zones_already_bypassed",
    ),
    "custom_components/elke27/coordinator.py::Elke27DataUpdateCoordinator"
    ".async_rollback_bypasses": (
        "tests/test_commands.py::test_rollback_failures_are_not_retried",
    ),
    "custom_components/elke27/migration.py::blocking_entities": (
        "tests/test_legacy_migration.py::test_blocked_flow_rechecks_targets_at_submit",
    ),
    "custom_components/elke27/repairs.py::RetryFlow": (
        "tests/test_legacy_migration.py::test_retry_flows_reload",
    ),
    "custom_components/elke27/repairs.py::BlockedUpgradeFlow": (
        "tests/test_legacy_migration.py::test_blocked_flow_deletes_nothing_until_confirm_submitted",
    ),
    "custom_components/elke27/repairs.py::BlockedUpgradeFlow.async_step_init": (
        "tests/test_legacy_migration.py::test_blocked_flow_deletes_nothing_until_confirm_submitted",
    ),
    "custom_components/elke27/repairs.py::BlockedUpgradeFlow.async_step_retry": (
        "tests/test_legacy_migration.py::test_retry_flows_reload",
    ),
    "custom_components/elke27/repairs.py::BlockedUpgradeFlow.async_step_retry_manual": (
        "tests/test_legacy_migration.py::test_blocked_flow_with_only_unowned_lists_them_and_retries",
    ),
    "custom_components/elke27/errors.py::is_reconnect_retryable": (
        "tests/test_reconnect.py::test_transport_failures_never_raise_issue",
        "tests/test_reconnect.py::test_non_transport_issue_on_third_failure",
    ),
}


def _claims(path: Path) -> set[str]:
    found: set[str] = set()

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                qualname = f"{prefix}{child.name}"
                doc = ast.get_docstring(child)
                if doc and not child.name.startswith("_") and _CLAIM.search(doc):
                    found.add(f"{_rel(path)}::{qualname}")
                visit(child, f"{qualname}.")

    visit(_tree(path), "")
    return found


def _test_exists(node_id: str) -> bool:
    file, _, name = node_id.partition("::")
    path = ROOT / file
    return path.exists() and any(
        isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
        for n in ast.walk(_tree(path))
    )


def test_retry_docstrings_are_pinned_by_tests() -> None:
    """A public docstring promising (no) retry has a behaviour test behind it."""
    found = {claim for path in _files(SOURCE) for claim in _claims(path)}
    assert found - DOCSTRING_CLAIMS.keys() == set(), (
        "New retry/resend wording in a public docstring: add a behaviour test and "
        "register it in DOCSTRING_CLAIMS (or 'n/a: <why>')."
    )
    assert DOCSTRING_CLAIMS.keys() - found == set(), (
        "Drop stale DOCSTRING_CLAIMS entries"
    )
    missing = [
        node_id
        for tests in DOCSTRING_CLAIMS.values()
        if not isinstance(tests, str)
        for node_id in tests
        if not _test_exists(node_id)
    ]
    assert missing == []


# --- getattr/hasattr ----------------------------------------------------------------

GETATTR_ALLOWED: dict[str, int] = {
    "custom_components/elke27/diagnostics.py": 1,
}
"""
Exact getattr/hasattr call counts per file, literal name or not.

A getattr or hasattr on a library object hides a renamed or missing field from
mypy, so read typed members instead. The one allowed call is the
diagnostics.py _to_jsonable walk over dataclasses.fields, which reads every
field of any dataclass by its declared name and so cannot drift. A new call
anywhere, or a second one in diagnostics.py, fails this count.
"""


def test_getattr_and_hasattr_calls_are_allowlisted() -> None:
    """Typed members instead of getattr/hasattr probes (repeat review finding)."""
    counts = {
        _rel(path): n
        for path in _files(SOURCE)
        if (
            n := sum(
                1
                for node in ast.walk(_tree(path))
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "hasattr"}
            )
        )
    }
    assert counts == GETATTR_ALLOWED


HAND_BUILT_STATE_BUILDERS = frozenset(
    {"AreaState", "ZoneState", "PanelSnapshot", "snapshot_with"}
)

HAND_BUILT_STATE_CEILING: dict[str, int] = {
    "tests/conftest.py": 3,
    "tests/test_alarm_services.py": 3,
    "tests/test_area_devices.py": 9,
    "tests/test_arm_automatic_issue_events.py": 30,
    "tests/test_arm_automatic_targets.py": 5,
    "tests/test_arm_automatic_trim_placeholders.py": 6,
    "tests/test_arm_night.py": 4,
    "tests/test_arm_outcome_unknown.py": 5,
    "tests/test_binary_sensor.py": 1,
    "tests/test_climate_native_temperature.py": 1,
    "tests/test_climate_services.py": 1,
    "tests/test_code_rejected_arming.py": 4,
    "tests/test_command_errors.py": 1,
    "tests/test_commands.py": 12,
    "tests/test_coordinator_fallback_races.py": 3,
    "tests/test_empty_snapshot.py": 3,
    "tests/test_entities.py": 16,
    "tests/test_entity_id_stability.py": 3,
    "tests/test_exception_translations.py": 8,
    "tests/test_init.py": 2,
    "tests/test_legacy_migration.py": 2,
    "tests/test_light_services.py": 4,
    "tests/test_services.py": 10,
    "tests/test_user_condition_errors.py": 9,
    "tests/test_wording_215.py": 25,
    "tests/test_zone_bypass_service.py": 37,
    "tests/test_zone_notifications.py": 9,
}


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_empty_snapshot(call: ast.Call) -> bool:
    func = call.func
    if not (isinstance(func, ast.Attribute) and func.attr == "empty"):
        return False
    owner = func.value
    if isinstance(owner, ast.Name):
        return owner.id == "PanelSnapshot"
    return isinstance(owner, ast.Attribute) and owner.attr == "PanelSnapshot"


def _hand_built_state_sites(path: Path) -> int:
    """Count the calls that build panel state by hand in one test file."""
    return sum(
        1
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.Call)
        and (_call_name(node) in HAND_BUILT_STATE_BUILDERS or _is_empty_snapshot(node))
    )


def test_hand_built_panel_state_does_not_grow() -> None:
    """
    Tests build panel state through the library, so hand-built sites only shrink.

    Counts calls to ``AreaState``, ``ZoneState``, ``PanelSnapshot``,
    ``PanelSnapshot.empty`` and ``snapshot_with`` per test file by AST call name
    (#249). The count must equal ``HAND_BUILT_STATE_CEILING`` exactly, so it fails
    when a file gains a site and when it loses one without the ceiling being
    lowered. ``dataclasses.replace`` on a snapshot always starts from one of these
    calls, so it is not counted.
    """
    counts = {
        _rel(path): n
        for path in _test_modules()
        if (n := _hand_built_state_sites(path))
    }
    assert counts == HAND_BUILT_STATE_CEILING, (
        "Build panel state through the elke27 library, not by hand. If you "
        "removed a hand-built site, lower HAND_BUILT_STATE_CEILING."
    )


def test_hand_built_state_counts_every_builder_form(tmp_path: Path) -> None:
    """Direct, qualified and ``empty()`` calls count; other calls do not."""
    module = tmp_path / "test_sample.py"
    module.write_text(
        "AreaState(id=1)\n"
        "models.ZoneState(id=1)\n"
        "PanelSnapshot(areas={})\n"
        "PanelSnapshot.empty()\n"
        "lib.PanelSnapshot.empty()\n"
        "snapshot_with(snap, areas={})\n"
        "_snapshot_with_zone_status(snap, 'x')\n"
        "Other.empty()\n"
        "replace(snap, areas={})\n"
        "state = AreaState\n",
        encoding="utf-8",
    )
    expected = 6
    assert _hand_built_state_sites(module) == expected


WORKFLOWS = ROOT / ".github" / "workflows"
WORKFLOW_SUFFIXES = {".yml", ".yaml"}
GATE_WORKFLOWS = {
    "lint.yml": "scripts/gate.sh lint",
    "tests.yml": "scripts/gate.sh tests",
    "validate.yml": "scripts/gate.sh validate",
}
_DIRECT_CHECK = re.compile(r"\b(ruff|mypy|pytest|loopcheck|hassfest)\b")
ALLOWED_ACTIONS = ("actions/checkout@", "actions/setup-python@", "hacs/action@")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_ELKE27_INSTALL = re.compile(r"elke27|manifest\.json", re.IGNORECASE)


def _load_workflow(path: Path) -> object:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _job_problems(where: str, job: object) -> tuple[list[str], list[str]]:
    """Return ``(problems, run lines)`` for one workflow job."""
    if not isinstance(job, dict):
        return [f"{where}: job is not a mapping"], []
    problems: list[str] = []
    if "uses" in job:
        problems.append(f"{where}: job-level uses {job['uses']} (reusable workflow)")
    steps = job.get("steps")
    if not isinstance(steps, list) or not steps:
        return [*problems, f"{where}: job has no steps"], []
    runs: list[str] = []
    for index, step in enumerate(steps):
        at = f"{where}: step {index}"
        if not isinstance(step, dict):
            problems.append(f"{at} is not a mapping")
            continue
        uses = step.get("uses")
        if uses is not None and not str(uses).startswith(ALLOWED_ACTIONS):
            problems.append(f"{at} uses {uses}, which is not allowlisted")
        elif uses is not None and not _FULL_SHA.fullmatch(str(uses).partition("@")[2]):
            problems.append(
                f"{at} uses {uses}, which is not pinned to a full commit SHA"
            )
        if "run" in step:
            run = str(step["run"])
            runs.append(run)
            if _DIRECT_CHECK.search(run) and "gate.sh" not in run:
                problems.append(f"{at} runs a check outside scripts/gate.sh")
            if _ELKE27_INSTALL.search(run):
                problems.append(
                    f"{at} names elke27 or reads manifest.json; "
                    "requirements_test.txt and the gate deps step own the pin"
                )
    return problems, runs


def _workflow_problems(name: str, workflow: object, command: str | None) -> list[str]:
    """Every per-job problem in one workflow, plus its gate-entry checks."""
    if not isinstance(workflow, dict):
        return [f"{name}: not a mapping"]
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return [f"{name}: no jobs"]
    problems: list[str] = []
    runs: list[str] = []
    for job_id, job in jobs.items():
        job_problems, job_runs = _job_problems(f"{name}:{job_id}", job)
        problems += job_problems
        runs += job_runs
    if command is not None and command not in runs:
        problems.append(f"{name}: must run `{command}`")
    triggers = workflow.get("on", workflow.get(True))
    pull_request = triggers.get("pull_request") if isinstance(triggers, dict) else None
    if command is not None and not (
        isinstance(triggers, dict) and "pull_request" in triggers
    ):
        problems.append(f"{name}: must run on pull_request")
    if isinstance(pull_request, dict) and "branches" in pull_request:
        problems.append(f"{name}: pull_request must not filter on branches")
    return problems


def _workflow_dir_problems(directory: Path) -> list[str]:
    """Check every *.yml / *.yaml workflow in ``directory``, job by job."""
    names = sorted(p.name for p in directory.iterdir() if p.suffix in WORKFLOW_SUFFIXES)
    problems = [
        f"{n}: workflow has no gate entry" for n in names if n not in GATE_WORKFLOWS
    ]
    problems += [
        f"{n}: gate workflow is missing" for n in GATE_WORKFLOWS if n not in names
    ]
    for name in names:
        problems += _workflow_problems(
            name, _load_workflow(directory / name), GATE_WORKFLOWS.get(name)
        )
    return problems


def test_ci_runs_checks_only_through_the_gate_script() -> None:
    """
    CI and the local gate are one script, so they cannot drift (repeat CI miss).

    Checked per job in every workflow file: no job-level ``uses`` (a reusable
    workflow would run checks the gate never sees), at least one step, every
    step action allowlisted (Tester F1), no check run outside ``gate.sh``, each
    gate workflow runs its gate group, and ``pull_request`` has no branch filter.
    """
    assert _workflow_dir_problems(WORKFLOWS) == []


GATE = ROOT / "scripts" / "gate.sh"
DIFFCOV_FLAGS = (
    "--cov-branch",
    "--branch-coverage",
    '--include "$PACKAGE/**"',
    "--include-untracked",
)


def test_gate_diffcov_contract_is_pinned() -> None:
    """The diff-coverage step keeps its threshold, scope and CI history (#195)."""
    text = GATE.read_text(encoding="utf-8")
    for flag in DIFFCOV_FLAGS:
        assert flag in text, flag
    assert re.search(r"--fail-under=100$", text, re.MULTILINE)
    order = re.search(r"^ORDER=\((.*)\)$", text, re.MULTILINE)
    assert order is not None
    steps = order.group(1).split()
    assert steps.index("pytest") + 1 == steps.index("diffcov")
    assert 'tests) echo "deps pytest diffcov"' in text
    workflow = _load_workflow(WORKFLOWS / "tests.yml")
    assert isinstance(workflow, dict)
    steps_in_job = workflow["jobs"]["pytest"]["steps"]
    checkout = next(
        step
        for step in steps_in_job
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0


_REUSABLE_JOB = {
    "uses": "org/repo/.github/workflows/lint.yml@v1",
    "permissions": {},
}


def test_reusable_workflow_job_fails_the_guard(tmp_path: Path) -> None:
    """A job-level reusable workflow fails in a gate workflow and in any other."""
    for path in WORKFLOWS.iterdir():
        if path.suffix in WORKFLOW_SUFFIXES:
            (tmp_path / path.name).write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8"
            )
    assert _workflow_dir_problems(tmp_path) == []

    lint = _load_workflow(tmp_path / "lint.yml")
    assert isinstance(lint, dict)
    lint["jobs"]["shadow"] = _REUSABLE_JOB
    assert _workflow_problems("lint.yml", lint, GATE_WORKFLOWS["lint.yml"]) == [
        (
            "lint.yml:shadow: job-level uses "
            "org/repo/.github/workflows/lint.yml@v1 (reusable workflow)"
        ),
        "lint.yml:shadow: job has no steps",
    ]

    for name in ("extra.yml", "extra.yaml"):
        (tmp_path / name).write_text(
            yaml.safe_dump(
                {"on": {"pull_request": None}, "jobs": {"x": _REUSABLE_JOB}}
            ),
            encoding="utf-8",
        )
    problems = _workflow_dir_problems(tmp_path)
    for name in ("extra.yml", "extra.yaml"):
        assert f"{name}: workflow has no gate entry" in problems
        assert (
            f"{name}:x: job-level uses org/repo/.github/workflows/lint.yml@v1 "
            "(reusable workflow)"
        ) in problems
        assert f"{name}:x: job has no steps" in problems


_PINNED = "3d3c42e5aac5ba805825da76410c181273ba90b1"


def test_unlisted_step_action_fails_the_guard() -> None:
    """A step action outside the allowlist fails (Tester F1)."""
    workflow = {
        "on": {"pull_request": None},
        "jobs": {
            "lint": {
                "steps": [
                    {"uses": f"actions/checkout@{_PINNED}"},
                    {"uses": "home-assistant/actions/hassfest@abc"},
                    {"run": "scripts/gate.sh lint"},
                ]
            }
        },
    }
    assert _workflow_problems("lint.yml", workflow, "scripts/gate.sh lint") == [
        (
            "lint.yml:lint: step 1 uses home-assistant/actions/hassfest@abc, "
            "which is not allowlisted"
        )
    ]


def _load_script(name: str) -> ModuleType:
    """Load ``scripts/<name>.py`` by path (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


commentcheck = _load_script("commentcheck")

_PY_SAMPLE = """\
#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# https://github.com/mitchmitchell/Elk-E27
import os  # noqa: F401 -- kept for the public re-export
import re  # noqa: F401
import sys  # noqa
x: int = "a"  # type: ignore[assignment] -- fixture for the type checker
y: int = "b"  # type: ignore
if os:  # pragma: no cover -- only on a real panel
    pass
# guard-exception: sleep - waits on real timer - expires 2999-01-01 - approved by Mitch
# Explain the next line.
z = 1  # trailing explanation
"""

_TOML_SAMPLE = """\
ignore = [
    "ANN401", # typing.Any is allowed at the HA boundary
]
# reason for the per-file entry below
"tests/test_x.py" = ["S101"]
# a plain explanation
key = "value # not a comment"
extend-exclude = [
    "scripts/vendored.py", # vendored upstream file, kept verbatim
    "tests/fixtures", # why
]
other = [
    "x", # not an exclusion list entry
]
"""


def test_commentcheck_allows_only_the_listed_forms(tmp_path: Path) -> None:
    """Explanations and reasonless suppressions are findings; the rest pass."""
    sample = tmp_path / "sample.py"
    sample.write_text(_PY_SAMPLE, encoding="utf-8")
    lines = [f.line for f in commentcheck.check_file(sample, "sample.py")]
    assert lines == [5, 6, 8, 11, 12, 13]

    config = tmp_path / "sample.toml"
    config.write_text(_TOML_SAMPLE, encoding="utf-8")
    lines = [f.line for f in commentcheck.check_file(config, "sample.toml")]
    assert lines == [6, 10, 13]


@pytest.mark.parametrize(
    "line",
    [
        "x = 1  # noqa -- blanket without any codes",
        "x = 1  # type: ignore -- no error code given",
        "x = 1  # fmt: skip",
        "x = 1  # fmt: skip -- keeps the aligned table",
        "# fmt: off -- keeps the aligned table",
        "# fmt: on -- closes the aligned table",
    ],
)
def test_commentcheck_rejects_suppression_edges(tmp_path: Path, line: str) -> None:
    """A reason never rescues a codeless noqa or ignore, or any fmt: directive."""
    sample = tmp_path / "sample.py"
    sample.write_text(f"{line}\n", encoding="utf-8")
    assert [f.line for f in commentcheck.check_file(sample, "sample.py")] == [1]


def test_commentcheck_shebang_only_on_first_line(tmp_path: Path) -> None:
    """A shebang is allowed on line 1 only (D55)."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        "#!/usr/bin/env python3\nx = 1\n#!/usr/bin/env python3\n", encoding="utf-8"
    )
    assert [f.line for f in commentcheck.check_file(sample, "sample.py")] == [3]


def test_commentcheck_shell_gets_no_rule_reason_allowance(tmp_path: Path) -> None:
    """The config rule-reason form does not apply to shell scripts (D55)."""
    sample = tmp_path / "sample.sh"
    sample.write_text(
        '#!/bin/sh\n# explains the next line\nruff --select "S101" .\n',
        encoding="utf-8",
    )
    assert [f.line for f in commentcheck.check_file(sample, "sample.sh")] == [2]


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        ("x = 1#c\n", [1]),
        ("x = 1 # c\n", [1]),
        ('x = "v"#c\n', [1]),
        ("x = ''#c\n", [1]),
        ('x = ""#c\n', [1]),
        ('x = """"""#c\n', [1]),
        ('x = ["a",#c\n    "b"]\n', [1]),
        ('x = "a#b"\n', []),
        ("x = 'a#b'\n", []),
        ('x = "a\\"#b"\n', []),
        ("x = 'a\"#b'\n", []),
        ('x = """\n# in a string\nmore#\n"""\n', []),
        ("x = '''\n# in a string\n'''\n", []),
        ('x = """\nline \\\n# still the string\n"""\n', []),
        ('x = """\n# in a string\n""" # after\n', [3]),
        ('x = """a"""" # after\n', [1]),
        ('x = """a""""\ny = 1#c\n', [2]),
        ('x = """a""#b"""\n', []),
    ],
)
def test_commentcheck_reads_toml_comments_with_a_toml_tokenizer(
    tmp_path: Path, source: str, lines: list[int]
) -> None:
    """A ``#`` outside a TOML string is a comment even without a space before it."""
    sample = tmp_path / "sample.toml"
    sample.write_text(source, encoding="utf-8")
    assert [f.line for f in commentcheck.check_file(sample, "sample.toml")] == lines


def test_commentcheck_keeps_the_yaml_hash_rule_for_yaml(tmp_path: Path) -> None:
    """YAML still needs whitespace before ``#``; the same text is a comment in TOML."""
    text = "x = 1#c\ny = 2 # c\n"
    yaml_file = tmp_path / "sample.yml"
    yaml_file.write_text(text, encoding="utf-8")
    toml_file = tmp_path / "sample.toml"
    toml_file.write_text(text, encoding="utf-8")
    assert [f.line for f in commentcheck.check_file(yaml_file, "sample.yml")] == [2]
    assert [f.line for f in commentcheck.check_file(toml_file, "sample.toml")] == [1, 2]


def test_commentcheck_toml_exclusion_reason_needs_no_space(tmp_path: Path) -> None:
    """A reasoned exclude entry stays allowed when its ``#`` touches the comma."""
    sample = tmp_path / "sample.toml"
    sample.write_text(
        'extend-exclude = [\n    "scripts/vendored.py",# vendored upstream file\n'
        '    "tests/fixtures",# why\n]\n',
        encoding="utf-8",
    )
    assert [f.line for f in commentcheck.check_file(sample, "sample.toml")] == [3]


def test_exclusion_entry_lines_need_toml_comment_columns() -> None:
    """A TOML exclude entry whose ``#`` touches the comma needs TOML comment columns."""
    source = (
        'extend-exclude = [\n    "scripts/vendored.py",# vendored upstream file\n'
        '    "tests/fixtures",# why\n]\n'
    )
    lines = source.splitlines()
    toml_hashes = commentcheck.hash_indexes(source, syntax="toml")
    yaml_hashes = commentcheck.hash_indexes(source, syntax="yaml")
    assert commentcheck.exclusion_entry_lines(lines, toml_hashes) == {2, 3}
    assert commentcheck.exclusion_entry_lines(lines, yaml_hashes) == set()


def test_commentcheck_flags_a_new_comment_in_the_dev_ha_config(tmp_path: Path) -> None:
    """The dev Home Assistant config keeps its URL comments and gains no others."""
    config = ROOT / "config" / "configuration.yaml"
    text = config.read_text(encoding="utf-8")
    assert commentcheck.check_file(config, "config/configuration.yaml") == []
    sample = tmp_path / "configuration.yaml"
    sample.write_text(f"{text}# turn on debug logging\n", encoding="utf-8")
    lines = [f.line for f in commentcheck.check_file(sample, "configuration.yaml")]
    assert lines == [len(text.splitlines()) + 1]


def test_commentcheck_ceiling_must_match_exactly(tmp_path: Path) -> None:
    """A file above its ceiling fails with its lines; below it asks to lower it."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x = 1  # why\n", encoding="utf-8")
    (tmp_path / "pkg" / "b.py").write_text("y = 2\n", encoding="utf-8")
    cfg = tmp_path / "commentcheck.toml"
    cfg.write_text(
        '[tool.elke27.commentcheck]\npaths = ["pkg"]\n'
        '[tool.elke27.commentcheck.ceiling]\n"pkg/b.py" = 1\n',
        encoding="utf-8",
    )
    config = commentcheck.Config.load(cfg)
    found, unparsed = commentcheck.collect(config)
    assert unparsed == {}
    report = commentcheck.compare(config, found)
    assert report == [
        "pkg/a.py: 1 disallowed comments, ceiling 0",
        "  pkg/a.py:1 # why",
        "pkg/b.py: 0 disallowed comments; lower the ceiling to 0",
    ]
    assert commentcheck.main(["--config", str(cfg)]) == 1


def test_commentcheck_scope_covers_code_tests_scripts_and_config() -> None:
    """The repo config reads the integration, tests, scripts and config files."""
    config = commentcheck.Config.load(ROOT / "commentcheck.toml")
    scanned = {p.relative_to(ROOT).as_posix() for p in commentcheck.iter_files(config)}
    for expected in (
        "custom_components/elke27/diagnostics.py",
        "tests/conftest.py",
        "scripts/gate.sh",
        "scripts/commentcheck.py",
        ".github/workflows/lint.yml",
        ".ruff.toml",
        "pytest.ini",
        "config/configuration.yaml",
        ".gitignore",
        ".gitattributes",
    ):
        assert expected in scanned
    assert "scripts/loopcheck.py" not in scanned
    assert not any(p.startswith("tests/loopcheck/") for p in scanned)


@pytest.mark.parametrize(
    ("name", "source", "lines"),
    [
        ("sample.py", "x = 1  # SPDX-License-Identifier: MIT\n", [1]),
        ("sample.py", "x = 1  # Copyright 2026 Mitch Mitchell\n", [1]),
        ("sample.py", "# see SPDX-License-Identifier: MIT for the terms\n", [1]),
        ("sample.py", "# SPDX-License-Identifier: MIT\n", []),
        ("sample.py", "# Copyright 2026 Mitch Mitchell\n", []),
        ("sample.py", "x = 1  #!/usr/bin/env python3\n", [1]),
        ("sample.yml", "x: 1  # SPDX-License-Identifier: MIT\n", [1]),
        ("sample.yml", "# note SPDX-License-Identifier: MIT\n", [1]),
        ("sample.yml", "# SPDX-License-Identifier: MIT\n", []),
        ("sample.toml", "x = 1  # SPDX-License-Identifier: MIT\n", [1]),
    ],
)
def test_commentcheck_license_comment_stands_alone_and_leads(
    tmp_path: Path, name: str, source: str, lines: list[int]
) -> None:
    """A license comment is allowed only on its own line, starting with the tag (S1)."""
    sample = tmp_path / name
    sample.write_text(source, encoding="utf-8")
    assert [f.line for f in commentcheck.check_file(sample, name)] == lines


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        ("name: Mitch's job  # x\n", [1]),
        ("- Mitch's job  # x\n", [1]),
        ("run: echo don't  # x\n", [1]),
        ("a:'b  # x\n", [1]),
        ("name: 'a # b'\n", []),
        ("name: 'it''s # b'\n", []),
        ("name: 'it''s'  # x\n", [1]),
        ('name: "a \\" # b"\n', []),
        ('name: "a"  # x\n', [1]),
        ("- 'a # b'\n", []),
        ("'a # b': 1\n", []),
        ('x: [a, "b # c"]\n', []),
        ("x: {a: 'b # c'}  # x\n", [1]),
        ("msg: one,'two  # c\n", [1]),
        ("k: a ['b  # c\n", [1]),
        ("k: a {'b  # c\n", [1]),
        ("k: a - 'b  # c\n", [1]),
        ("k: a ? 'b  # c\n", [1]),
        ("- a - 'b  # c\n", [1]),
        ("k: one\n  'two  # c\n", [2]),
        ('k: "a\n  # in the string"\n', []),
        ("k: >- # c\n  text # not a comment\n", [1]),
        ("k: |\n  # inside the block\nz: 1  # d\n", [3]),
        ("k: 'a'#c\n", [1]),
        ('k: "a"#c\n', [1]),
        ("k: [a]#c\n", [1]),
        ("k: {a: b}#c\n", [1]),
        ("k: [a,#c\n]\n", [1]),
        ("\ufeff# c\nk: v\n", [1]),
        ("\ufeffk: 'a'#c\n", [1]),
        ("k: a#b\n", []),
        ("k: http://x/#frag\n", []),
    ],
)
def test_commentcheck_yaml_apostrophe_in_plain_text_is_not_a_quote(
    tmp_path: Path, source: str, lines: list[int]
) -> None:
    """In YAML a quote opens a string only where a scalar can start (S2)."""
    sample = tmp_path / "sample.yml"
    sample.write_text(source, encoding="utf-8")
    assert [f.line for f in commentcheck.check_file(sample, "sample.yml")] == lines


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        ('exclude = ["a.py"]  # vendored upstream file kept\n', []),
        ('extend-exclude = [ "a.py", ]# vendored upstream file kept\n', []),
        ('exclude = ["a.py"]  # why\n', [1]),
        ('exclude = ["a.py", "b.py"]  # vendored upstream files kept\n', [1]),
        ('other = ["a.py"]  # vendored upstream file kept\n', [1]),
        ("exclude = []  # nothing excluded here yet\n", [1]),
    ],
)
def test_commentcheck_one_line_exclusion_takes_its_reason(
    tmp_path: Path, source: str, lines: list[int]
) -> None:
    """A one-entry exclude list on one line may carry its reason on that line."""
    sample = tmp_path / "sample.toml"
    sample.write_text(source, encoding="utf-8")
    assert [f.line for f in commentcheck.check_file(sample, "sample.toml")] == lines


@pytest.mark.parametrize(
    ("name", "source", "lines"),
    [
        (".gitignore", "# artifacts\n__pycache__\nfoo #bar\n", [1]),
        (".gitignore", " # a pattern, not a comment\n\\#literal\n", []),
        (".gitattributes", '# why\n* text=auto eol=lf\n"S101" text\n', [1]),
        (".gitattributes", "# vendored upstream file kept\nexclude = [\n", [1]),
        (".gitattributes", "  # indented comment here\n* text\n", [1]),
        (".gitattributes", "\t#x foo\n", [1]),
        (".gitignore", "  # indented comment here\n*.tmp\n", []),
        (".gitignore", "\ufeff# c\n*.tmp\n", [1]),
        (".gitattributes", "\ufeff# c\n* text\n", [1]),
    ],
)
def test_commentcheck_reads_git_dotfiles(
    tmp_path: Path, name: str, source: str, lines: list[int]
) -> None:
    """``.gitignore`` and ``.gitattributes`` are scanned, with no allowances."""
    sample = tmp_path / name
    sample.write_text(source, encoding="utf-8")
    assert commentcheck.in_scope(sample)
    assert [f.line for f in commentcheck.check_file(sample, name)] == lines


@pytest.mark.parametrize("source", ["x: 'unterminated # b\n", "a: [\n", "a: b: c\n"])
def test_commentcheck_fails_closed_on_yaml_that_does_not_parse(
    tmp_path: Path, source: str
) -> None:
    """An unparseable YAML file fails the check instead of hiding its comments."""
    bad = tmp_path / "bad.yml"
    bad.write_text(source, encoding="utf-8")
    with pytest.raises(commentcheck.YamlError, match=r"^bad\.yml does not parse"):
        commentcheck.check_file(bad, "bad.yml")
    cfg = tmp_path / "commentcheck.toml"
    cfg.write_text(
        '[tool.elke27.commentcheck]\npaths = ["bad.yml"]\n'
        '[tool.elke27.commentcheck.ceiling]\n"bad.yml" = 1\n',
        encoding="utf-8",
    )
    assert commentcheck.main(["--config", str(cfg)]) == 1


def test_commentcheck_reports_every_unparsed_yaml_file_and_keeps_going(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each YAML file that does not parse is reported, and the scan goes on."""
    (tmp_path / "a.yml").write_text("a: [\n", encoding="utf-8")
    (tmp_path / "b.yml").write_text("b: 'open\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("x = 1  # why\n", encoding="utf-8")
    cfg = tmp_path / "commentcheck.toml"
    cfg.write_text(
        '[tool.elke27.commentcheck]\npaths = ["a.yml", "b.yml", "c.py"]\n'
        '[tool.elke27.commentcheck.ceiling]\n"a.yml" = 2\n',
        encoding="utf-8",
    )
    found, unparsed = commentcheck.collect(commentcheck.Config.load(cfg))
    assert sorted(unparsed) == ["a.yml", "b.yml"]
    assert [f.render() for f in found["c.py"]] == ["c.py:1 # why"]
    assert commentcheck.main(["--config", str(cfg)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("commentcheck: a.yml does not parse as YAML")
    assert out[1].startswith("commentcheck: b.yml does not parse as YAML")
    assert out[2:] == ["c.py: 1 disallowed comments, ceiling 0", "  c.py:1 # why"]
    assert commentcheck.main(["--config", str(cfg), "--counts"]) == 1
    captured = capsys.readouterr()
    assert '"c.py" = 1' in captured.out
    assert "a.yml does not parse" in captured.err


def test_commentcheck_base_without_git_raises_instead_of_blaming_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no git binary the base check errors out; it never says to fetch."""
    cfg = tmp_path / "commentcheck.toml"
    cfg.write_text("[tool.elke27.commentcheck]\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        commentcheck.base_config(cfg, "HEAD")


def test_lint_workflow_fetches_full_history() -> None:
    """Lint CI checks out full history, so the comments step finds a merge base."""
    workflow = _load_workflow(WORKFLOWS / "lint.yml")
    assert isinstance(workflow, dict)
    assert set(workflow[True]) == {
        "push",
        "pull_request",
    }
    checkout = next(
        step
        for step in workflow["jobs"]["ruff"]["steps"]
        if str(step.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0


def _one_job(job: object, triggers: object = None) -> list[str]:
    """Run the workflow guard on a lint.yml holding just ``job``."""
    on = {"pull_request": None} if triggers is None else triggers
    workflow = {"on": on, "jobs": {"lint": job}}
    return _workflow_problems("lint.yml", workflow, "scripts/gate.sh lint")


_GATE_STEP = {"run": "scripts/gate.sh lint"}


def test_empty_steps_fail_the_guard() -> None:
    """A job with an empty or missing ``steps`` list fails."""
    assert _one_job({"steps": []}) == [
        "lint.yml:lint: job has no steps",
        "lint.yml: must run `scripts/gate.sh lint`",
    ]
    missing = _one_job({"runs-on": "ubuntu-latest"})
    assert missing[0] == "lint.yml:lint: job has no steps"


_LOOKALIKES = (
    "actions/checkout-evil@v4",
    "actions/checkoutx@v4",
    "evil/actions/checkout@v4",
    "evil/hacs/action@v1",
    "actions/evil@v4",
    "actions/setup-python-evil@v5",
    "hacs/actionx@v1",
    "./.github/actions/lint",
    "docker://alpine:3",
)


def test_lookalike_actions_fail_the_guard() -> None:
    """Prefix, suffix, fork-owner and local or docker actions are not allowlisted."""
    for uses in _LOOKALIKES:
        assert _one_job({"steps": [{"uses": uses}, _GATE_STEP]}) == [
            f"lint.yml:lint: step 0 uses {uses}, which is not allowlisted"
        ], uses


def test_each_allowlisted_action_passes_the_guard() -> None:
    """Every allowlisted action passes on its own."""
    for action in ("actions/checkout", "actions/setup-python", "hacs/action"):
        uses = f"{action}@{_PINNED}"
        assert _one_job({"steps": [{"uses": uses}, _GATE_STEP]}) == [], uses


_NOT_PINNED = "which is not pinned to a full commit SHA"
_UNPINNED = (
    "actions/checkout@v4",
    "actions/setup-python@v5.1.0",
    "hacs/action@main",
    "actions/checkout@3d3c42e",
    f"actions/checkout@{_PINNED[:-1]}",
    f"actions/checkout@{_PINNED}0",
    f"actions/checkout@{_PINNED.upper()}",
    f"actions/checkout@{_PINNED[:-1]}g",
    "actions/checkout@",
)


def test_unpinned_action_fails_the_guard() -> None:
    """An allowlisted action must be pinned to a full 40-character commit SHA."""
    for uses in _UNPINNED:
        expected = f"lint.yml:lint: step 0 uses {uses}, {_NOT_PINNED}"
        assert _one_job({"steps": [{"uses": uses}, _GATE_STEP]}) == [expected], uses


def test_tag_pinned_workflow_file_fails_the_directory_guard(tmp_path: Path) -> None:
    """Swapping a pinned SHA for a tag in a real workflow file is caught."""
    for path in WORKFLOWS.iterdir():
        if path.suffix in WORKFLOW_SUFFIXES:
            text = path.read_text(encoding="utf-8")
            if path.name == "lint.yml":
                text, swapped = re.subn(
                    r"actions/checkout@[0-9a-f]{40}",
                    "actions/checkout@v7",
                    text,
                    count=1,
                )
                assert swapped == 1
            (tmp_path / path.name).write_text(text, encoding="utf-8")
    assert _workflow_dir_problems(tmp_path) == [
        f"lint.yml:ruff: step 0 uses actions/checkout@v7, {_NOT_PINNED}"
    ]


_INLINE_INSTALLS = (
    "pip install elke27==0.5.0",
    "python3 -m pip install -U elke27",
    "pip install ELKE27==0.6.0",
    "python3 -c \"import json; print(json.load(open('manifest.json')))\"",
    "jq -r '.requirements[0]' manifest.json | xargs pip install",
    "scripts/gate.sh lint && pip install elke27==0.5.0",
)


_INLINE_PROBLEM = (
    "names elke27 or reads manifest.json; "
    "requirements_test.txt and the gate deps step own the pin"
)


def test_inline_elke27_install_fails_the_guard() -> None:
    """A run step that names elke27 or reads manifest.json fails."""
    for run in _INLINE_INSTALLS:
        problems = _one_job({"steps": [{"run": run}, _GATE_STEP]})
        assert problems == [f"lint.yml:lint: step 0 {_INLINE_PROBLEM}"], run


def test_requirements_install_and_gate_steps_pass_the_guard() -> None:
    """The one sanctioned install path, requirements_test.txt, is not flagged."""
    steps = [
        {"run": "python3 -m pip install -r requirements_test.txt"},
        {"run": "python3 -m pip install uv==0.13.5"},
        _GATE_STEP,
    ]
    assert _one_job({"steps": steps}) == []


def test_direct_checks_fail_and_gate_steps_pass() -> None:
    """A bare check fails; naming gate steps on ``gate.sh`` is fine."""
    assert _one_job({"steps": [{"run": "ruff check ."}, _GATE_STEP]}) == [
        "lint.yml:lint: step 0 runs a check outside scripts/gate.sh"
    ]
    assert _one_job({"steps": [{"run": "scripts/gate.sh ruff mypy"}, _GATE_STEP]}) == []


def test_non_mapping_step_fails_the_guard() -> None:
    """A step that is not a mapping fails."""
    assert _one_job({"steps": ["oops", _GATE_STEP]}) == [
        "lint.yml:lint: step 0 is not a mapping"
    ]


def test_gate_entry_and_trigger_rules_fail_the_guard() -> None:
    """Missing gate command, no ``pull_request`` and a branch filter each fail."""
    assert _one_job({"steps": [{"run": "scripts/gate.sh tests"}]}) == [
        "lint.yml: must run `scripts/gate.sh lint`"
    ]
    assert _one_job({"steps": [_GATE_STEP]}, {"push": None}) == [
        "lint.yml: must run on pull_request"
    ]
    assert _one_job(
        {"steps": [_GATE_STEP]}, {"pull_request": {"branches": ["main"]}}
    ) == ["lint.yml: pull_request must not filter on branches"]
    assert _workflow_problems("x.yml", {"on": {}, "jobs": {}}, None) == [
        "x.yml: no jobs"
    ]


def test_missing_gate_workflow_fails_the_guard(tmp_path: Path) -> None:
    """Dropping a gate workflow file fails."""
    (tmp_path / "lint.yml").write_text(
        (WORKFLOWS / "lint.yml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    problems = _workflow_dir_problems(tmp_path)
    assert "tests.yml: gate workflow is missing" in problems
    assert "validate.yml: gate workflow is missing" in problems


GUARD_EXCEPTION = re.compile(
    r"#\s*guard-exception:\s*(?P<guard>[a-z][a-z-]*)\s+-\s+(?P<reason>\S.*?\S)"
    r"\s+-\s+expires\s+(?P<expires>\d{4}-\d{2}-\d{2})"
    r"\s+-\s+approved by\s+(?P<approver>\S.*?)\s*$"
)
_GUARD_EXCEPTION_START = re.compile(r"#\s*guard-exception\b")
_MIN_REASON_WORDS = 3
GUARD_APPROVERS = frozenset({"Mitch", "Architect"})
_APPROVER_KEYS = frozenset(name.casefold() for name in GUARD_APPROVERS)


def _approved(match: re.Match[str]) -> bool:
    return match["approver"].casefold() in _APPROVER_KEYS


def _first_line(node: ast.stmt) -> int:
    """Return the first line of ``node``, counting its decorators."""
    decorators = (
        node.decorator_list
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        else []
    )
    return min([node.lineno, *(d.lineno for d in decorators)])


def _statement_spans(tree: ast.Module) -> list[tuple[int, int]]:
    """
    Return ``(first, last)`` lines of every statement in ``tree``.

    A decorated statement starts at its first decorator. A compound statement
    (``with``, ``if``, ``def``, ``class``, ``match`` ...) spans only its header,
    ending before the first body statement and that statement's decorators, so
    an exception on it never covers its body.
    """
    spans: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt):
            continue
        first = _first_line(node)
        last = node.end_lineno or node.lineno
        body = getattr(node, "body", None)
        if isinstance(node, ast.Match):
            last = node.cases[0].pattern.lineno - 1
        elif isinstance(body, list) and body:
            last = _first_line(body[0]) - 1
        spans.append((first, max(node.lineno, last)))
    return spans


def _statement_lines(spans: list[tuple[int, int]], line: int) -> range:
    """Return the lines of the innermost statement on ``line``, or just ``line``."""
    holding = [(first, last) for first, last in spans if first <= line <= last]
    if not holding:
        return range(line, line + 1)
    first, last = min(holding, key=lambda span: span[1] - span[0])
    return range(first, last + 1)


def _comment_tokens(path: Path) -> list[tokenize.TokenInfo]:
    with path.open("rb") as handle:
        return [
            tok
            for tok in tokenize.tokenize(handle.readline)
            if tok.type == tokenize.COMMENT
        ]


def _guard_exception_lines(path: Path, guard: str) -> set[int]:
    """
    Return the lines a valid, unexpired, approved exception for ``guard`` covers.

    An exception covers every line of the statement it sits on, from its first
    decorator or ``lineno`` to ``end_lineno`` (only the header of a compound one).
    """
    today = dt.datetime.now(tz=dt.UTC).date()
    spans: list[tuple[int, int]] | None = None
    lines: set[int] = set()
    for tok in _comment_tokens(path):
        match = GUARD_EXCEPTION.search(tok.string)
        if (
            match
            and match["guard"] == guard
            and len(match["reason"].split()) >= _MIN_REASON_WORDS
            and dt.date.fromisoformat(match["expires"]) >= today
            and _approved(match)
        ):
            if spans is None:
                spans = _statement_spans(_tree(path))
            lines.update(_statement_lines(spans, tok.start[0]))
    return lines


def _guard_exception_problems(path: Path, today: dt.date) -> list[tuple[int, str]]:
    """Return ``(line, problem)`` for each malformed or expired guard exception."""
    problems: list[tuple[int, str]] = []
    for tok in _comment_tokens(path):
        if not _GUARD_EXCEPTION_START.search(tok.string):
            continue
        match = GUARD_EXCEPTION.search(tok.string)
        if match is None or len(match["reason"].split()) < _MIN_REASON_WORDS:
            problems.append((tok.start[0], "malformed guard exception"))
        elif dt.date.fromisoformat(match["expires"]) < today:
            expired = f"guard exception expired {match['expires']}"
            problems.append((tok.start[0], expired))
        elif not _approved(match):
            unknown = f"guard exception approver {match['approver']!r} is not allowed"
            problems.append((tok.start[0], unknown))
    return problems


def test_guard_exceptions_are_well_formed_and_unexpired() -> None:
    """
    A guard exception sits on the offending line in one exact form.

    ``# guard-exception: <guard> - <reason, 3+ words> - expires YYYY-MM-DD -
    approved by <approver>``, where the approver is one of ``GUARD_APPROVERS``
    (case-folded). An expired, malformed or unapproved one fails here, so an
    exception cannot outlive its approval.
    """
    today = dt.datetime.now(tz=dt.UTC).date()
    problems = [
        f"{_rel(path)}:{line}: {problem}"
        for path in [*_files(SOURCE), *_files(TESTS)]
        for line, problem in _guard_exception_problems(path, today)
    ]
    assert problems == []


def test_guard_exception_check_flags_malformed_and_expired(tmp_path: Path) -> None:
    """The form check reports an expired, a short-reason and a bare exception."""
    head = "  # guard-exception: private-access - "
    tail = " - approved by Mitch\n"
    module = tmp_path / "test_sample.py"
    module.write_text(
        f"a = 1{head}seam lands in #999 - expires 2999-01-01{tail}"
        f"b = 2{head}seam lands in #999 - expires 2000-01-01{tail}"
        f"c = 3{head}too short - expires 2999-01-01{tail}"
        "d = 4  # guard-exception: private-access\n",
        encoding="utf-8",
    )
    assert _guard_exception_problems(module, dt.date(2026, 11, 26)) == [
        (2, "guard exception expired 2000-01-01"),
        (3, "malformed guard exception"),
        (4, "malformed guard exception"),
    ]


_EXCEPTION_HEAD = "  # guard-exception: private-access - seam lands in #999"


def _approved_by(tmp_path: Path, approver: str) -> Path:
    module = tmp_path / "test_sample.py"
    module.write_text(
        f"patch.object(m, '_a'){_EXCEPTION_HEAD} - expires 2999-01-01"
        f" - approved by {approver}\n",
        encoding="utf-8",
    )
    return module


@pytest.mark.parametrize("approver", ["Mitch", "Architect", "mitch", "ARCHITECT"])
def test_guard_exception_approved_by_mitch_or_architect_counts(
    tmp_path: Path, approver: str
) -> None:
    """Mitch or Architect, in any case, can approve an exception."""
    module = _approved_by(tmp_path, approver)
    assert _guard_exception_problems(module, dt.date(2026, 11, 26)) == []
    assert _guard_exception_lines(module, "private-access") == {1}


@pytest.mark.parametrize(
    ("approver", "problem"),
    [
        ("mitch's friend", 'guard exception approver "mitch\'s friend" is not allowed'),
        ("Mitch Mitchell", "guard exception approver 'Mitch Mitchell' is not allowed"),
        ("Claude", "guard exception approver 'Claude' is not allowed"),
        ("", "malformed guard exception"),
    ],
)
def test_guard_exception_by_anyone_else_fails_and_does_not_count(
    tmp_path: Path, approver: str, problem: str
) -> None:
    """Any other approver, or none, fails on its line and exempts nothing."""
    module = _approved_by(tmp_path, approver)
    assert _guard_exception_problems(module, dt.date(2026, 11, 26)) == [(1, problem)]
    assert _guard_exception_lines(module, "private-access") == set()


def test_guard_exception_covers_its_whole_statement(tmp_path: Path) -> None:
    """An exception covers each line of its statement, and only that statement."""
    tail = " - expires 2999-01-01 - approved by Architect\n"
    module = tmp_path / "test_sample.py"
    module.write_text(
        "def f(m):\n"
        f"    patch.object({_EXCEPTION_HEAD}{tail}"
        "        m,\n"
        "        '_a',\n"
        "    )\n"
        "    patch.multiple(\n"
        "        m,\n"
        f"        _b=1,\n"
        f"    ){_EXCEPTION_HEAD}{tail}"
        f"    with patch.object(m, '_c'):{_EXCEPTION_HEAD}{tail}"
        "        patch.object(m, '_d')\n"
        "    patch.object(m, '_e')\n",
        encoding="utf-8",
    )
    assert _guard_exception_lines(module, "private-access") == {
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
    }
    assert _private_reach_lines(module, in_tests=True) == [11, 12]


def test_guard_exception_header_stops_before_a_decorated_body(tmp_path: Path) -> None:
    """An exception on a header never covers the decorators of its first member."""
    tail = " - expires 2999-01-01 - approved by Mitch\n"
    module = tmp_path / "test_sample.py"
    module.write_text(
        f"class TestA:{_EXCEPTION_HEAD}{tail}"
        "    @patch.object(m, '_a')\n"
        "    def test(self):\n"
        "        pass\n"
        f"if True:{_EXCEPTION_HEAD}{tail}"
        "    @patch.object(\n"
        "        m, '_b'\n"
        "    )\n"
        "    def f():\n"
        "        pass\n",
        encoding="utf-8",
    )
    assert _guard_exception_lines(module, "private-access") == {1, 5}


def test_guard_exception_covers_a_whole_decorated_statement(tmp_path: Path) -> None:
    """An exception on a multi-line decorator covers the decorator and its def."""
    tail = " - expires 2999-01-01 - approved by Mitch\n"
    module = tmp_path / "test_sample.py"
    module.write_text(
        f"@patch.object({_EXCEPTION_HEAD}{tail}"
        "    m,\n"
        "    '_a',\n"
        ")\n"
        "def test_one():\n"
        "    patch.object(m, '_b')\n"
        "class TestB:\n"
        "    def test_first(self):\n"
        "        pass\n"
        f"    @patch.object(m, '_c'){_EXCEPTION_HEAD}{tail}"
        "    @patch.object(\n"
        "        m, '_d'\n"
        "    )\n"
        "    def test_second(self):\n"
        "        pass\n",
        encoding="utf-8",
    )
    assert _guard_exception_lines(module, "private-access") == {
        1,
        2,
        3,
        4,
        5,
        10,
        11,
        12,
        13,
        14,
    }


privacc = _load_script("privacc")
privacc_probes = _load_script("privacc_probes")

_PACKAGES = ("custom_components", "elke27_lib", "homeassistant")
_SOURCE_PACKAGES = ("elke27_lib",)


def test_vendored_privacc_counts_every_shared_probe() -> None:
    """The vendored counter passes elke27's shared probe set unchanged."""
    assert set(_PACKAGES) == set(privacc_probes.PACKAGES)
    wrong = {
        probe.source: got
        for probe in privacc_probes.PROBES
        if (got := tuple(h.form for h in privacc.reach(probe.module(), _PACKAGES)))
        != probe.forms
    }
    assert wrong == {}


def _private_reach_lines(path: Path, *, in_tests: bool | None = None) -> list[int]:
    """
    Lines with private reach, minus valid ``private-access`` guard exceptions.

    Tests watch elke27, the integration and Home Assistant. Integration modules
    watch only elke27: their ``_attr_*`` class attributes and own helpers on HA
    entity and flow subclasses are the HA pattern, not private reach.
    ``in_tests`` defaults to whether ``path`` is under ``tests/``. A subclass
    override is reported on its ``class`` line, so an exception there covers
    every private member of that class.
    """
    if in_tests is None:
        in_tests = path.is_relative_to(TESTS)
    packages = _PACKAGES if in_tests else _SOURCE_PACKAGES
    allowed = _guard_exception_lines(path, "private-access")
    return [
        hit.line
        for hit in privacc.reach_in_file(path, packages)
        if hit.line not in allowed
    ]


PRIVATE_REACH_CEILING: dict[str, int] = {
    "tests/test_area_devices.py": 1,
    "tests/test_arming.py": 1,
    "tests/test_config_flow.py": 1,
    "tests/test_coordinator_d3.py": 4,
    "tests/test_entities.py": 1,
    "tests/test_init.py": 1,
    "tests/test_panel_mac.py": 1,
}


def test_no_new_private_reach_through_strings_or_subclasses() -> None:
    """
    Private reach the import/getattr counter misses (repeat review finding).

    Counted per file by ``scripts/privacc.py`` (vendored from elke27) with the
    elke27, integration and Home Assistant packages watched: string patch targets
    with a private part (``patch``, ``patch.dict``, keyword ``target=``), private
    attribute names given as strings (``patch.object``, ``patch.multiple``,
    ``monkeypatch.setattr``, reflection, positional or keyword), ``__dict__`` and
    ``vars()`` keys, imports of private names or modules, and private methods or
    class attributes on a subclass of a watched class (integration modules watch
    only elke27, see ``_private_reach_lines``). Private imports from
    elke27 or the integration in tests are also counted by
    ``LEGACY_PRIVATE_IMPORTS``. ``PRIVATE_REACH_CEILING`` was frozen on
    2026-11-25 and may only shrink. A one-off goes on the line as a
    ``private-access`` guard exception.
    """
    counts = {
        _rel(path): len(lines)
        for path in [*_files(SOURCE), *_test_modules()]
        if (lines := _private_reach_lines(path))
    }
    assert counts == PRIVATE_REACH_CEILING, (
        "Use a public seam instead of patching or overriding a private name. If you "
        "removed one, lower PRIVATE_REACH_CEILING."
    )


def _src_private_imports(path: Path) -> list[str]:
    """Private names and modules imported relatively or from a watched package."""
    allowed = _guard_exception_lines(path, "private-access")
    found: list[str] = []
    for node in ast.walk(_tree(path)):
        if not isinstance(node, ast.ImportFrom) or node.lineno in allowed:
            continue
        module = node.module or ""
        if not (node.level or module.startswith(_PACKAGES)):
            continue
        if any(_is_private(part) for part in module.split(".")):
            found.append("." * node.level + module)
        found += [alias.name for alias in node.names if _is_private(alias.name)]
    return found


SRC_PRIVATE_IMPORT_CEILING: dict[str, list[str]] = {
    "custom_components/elke27/__init__.py": [
        "_area_id_from_unique_id",
        "_async_handle_alarm_arm_automatic",
        "_async_handle_zone_bypass",
        "_numeric_id_from_unique_id",
        "_service_mode_to_arm_mode",
    ],
    "custom_components/elke27/coordinator.py": ["_library_arm_mode"],
}


def test_src_modules_import_no_private_names() -> None:
    """
    One integration module never imports another module's ``_name``.

    ruff's PLC2701 is preview-only, so this is the check. The existing imports
    were frozen in ``SRC_PRIVATE_IMPORT_CEILING`` on 2026-11-24 and may only be
    removed.
    """
    found = {
        _rel(path): names
        for path in _files(SOURCE)
        if (names := sorted(_src_private_imports(path)))
    }
    assert found == SRC_PRIVATE_IMPORT_CEILING, (
        "Do not import a private name from another module; make it public. If you "
        "removed one, drop it from SRC_PRIVATE_IMPORT_CEILING."
    )


def test_src_private_imports_count_private_modules(tmp_path: Path) -> None:
    """A private module counts as well as a private name (B2, #194)."""
    module = tmp_path / "mod.py"
    module.write_text(
        "from elke27_lib._session import Session\n"
        "from ._util import helper\n"
        "from .const import _secret, PUBLIC\n"
        "from homeassistant.core import HomeAssistant\n",
        encoding="utf-8",
    )
    assert _src_private_imports(module) == ["elke27_lib._session", "._util", "_secret"]


def test_private_reach_watches_ha_only_in_tests(tmp_path: Path) -> None:
    """An HA subclass's private members count in tests, not in integration code."""
    snippet = (
        "from homeassistant.components.light import LightEntity\n"
        "class Light(LightEntity):\n"
        "    _attr_has_entity_name = True\n"
    )
    module = tmp_path / "light.py"
    module.write_text(snippet, encoding="utf-8")
    assert _private_reach_lines(module) == []
    assert _private_reach_lines(module, in_tests=True) == [2]


def test_guard_exception_exempts_only_its_own_line(tmp_path: Path) -> None:
    """A valid exception on the line exempts it; an expired one does not."""
    module = tmp_path / "test_sample.py"
    module.write_text(
        "patch.object(m, '_a')  # guard-exception: private-access - seam lands "
        "in #999 - expires 2999-01-01 - approved by Mitch\n"
        "patch.object(m, '_b')  # guard-exception: private-access - seam lands "
        "in #999 - expires 2000-01-01 - approved by Mitch\n"
        "patch.object(m, '_c')\n",
        encoding="utf-8",
    )
    assert _guard_exception_lines(module, "private-access") == {1}
    assert _guard_exception_lines(module, "sleep") == set()
    assert _private_reach_lines(module) == [2, 3]
