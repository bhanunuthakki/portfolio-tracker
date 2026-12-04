"""Repository conventions as executable checks.

Each test replaces a rule that was prose in AGENTS.md, README.md, or a doc.
A failure names the file, the line, and the fix.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from portfolio_tracker.services.positioning import AssetType, TaxTreatment
from portfolio_tracker.services.positions_v1 import TAX_TREATMENTS

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "portfolio_tracker"

# The always-loaded agent rulebook. Raise this only with a reason that a check cannot carry.
ROOT_RULEBOOK_BYTE_BUDGET = 2600

# Files a document may name that stay on the owner's machine (gitignored).
LOCAL_ONLY_PATHS = {
    ".env",
    "portfolio.db",
    "credentials.json",
    "token.json",
    "data/plaid_short_calls.json",
}

# Dated decision records. They describe other repositories and code that was later removed,
# so they are not held to the current tree. Do not add a living document here.
DECISION_RECORDS = {
    "docs/design/cross_project_execution_plan.md",
    "docs/design/headless_capability_layer_scope.md",
    "docs/design/phase0_decision_addendum.md",
    "docs/design/portfolio_data_service_prd.md",
}

_PATH_SUFFIXES = (
    "py|md|json|sh|ps1|bat|cmd|ts|tsx|css|js|toml|ini|yml|yaml"  # file kinds this repo tracks
)
_PATH_TOKEN = re.compile(rf"^[\w./-]+\.(?:{_PATH_SUFFIXES})$")
_BACKTICKED = re.compile(r"`([^`\n]+)`")
_MODULE = re.compile(r"\bportfolio_tracker((?:\.[a-z_][a-z0-9_]*)+)")
_SHORT_JOB = re.compile(r"^jobs\.([a-z_][a-z0-9_]*)")
_ROUTE = re.compile(r"^(?:(?:GET|POST|PUT|PATCH|DELETE) )?(/api/[\w/{}.-]*)")


def _tracked(*patterns: str) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "--", *patterns],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [ROOT / line for line in out.splitlines() if line]


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


# --- Documents may only name things that exist ------------------------------------------


def _route_shape(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.rstrip("/"))


def _served_routes() -> set[str]:
    from portfolio_tracker.api.main import app

    return {_route_shape(path) for path in app.openapi()["paths"]}


def _path_resolves(token: str, document: Path, tracked_names: set[str]) -> bool:
    if token in LOCAL_ONLY_PATHS:
        return True
    if "/" not in token:
        return token in tracked_names
    bases = (ROOT, PACKAGE, ROOT / "frontend", document.parent)
    return any((base / token).exists() for base in bases)


def _module_resolves(dotted: str) -> bool:
    parts = dotted.strip(".").split(".")
    target = PACKAGE.joinpath(*parts)
    if target.with_suffix(".py").exists() or target.is_dir():
        return True
    # One trailing name may be an attribute of a module, never a missing module of a package.
    return len(parts) > 1 and PACKAGE.joinpath(*parts[:-1]).with_suffix(".py").exists()


def test_documents_name_only_paths_modules_and_routes_that_exist() -> None:
    """Replaces prose that restated the layout, the job list, and the route list.

    A document that names a missing file, module, or route is stale: fix the name,
    or delete the sentence when the code no longer has the thing.
    """
    documents = [
        path
        for path in _tracked("*.md", "scripts")
        if path.relative_to(ROOT).as_posix() not in DECISION_RECORDS
        and path.suffix in {".md", ".bat", ".cmd", ".ps1", ".sh"}
    ]
    tracked_names = {path.name for path in _tracked()}
    routes = _served_routes()
    stale: list[str] = []

    for document in documents:
        text = document.read_text(encoding="utf-8")
        where = document.relative_to(ROOT).as_posix()

        for match in _MODULE.finditer(text):
            if not _module_resolves(match.group(1)):
                stale.append(f"{where}:{_line_of(text, match.start())} module {match.group(0)}")

        for match in _BACKTICKED.finditer(text):
            line = _line_of(text, match.start())
            raw = match.group(1).strip()
            token = raw.split(" ")[0].rstrip(".,:;")

            if _PATH_TOKEN.match(token) and not _path_resolves(token, document, tracked_names):
                stale.append(f"{where}:{line} path {token}")

            job = _SHORT_JOB.match(raw)
            if job and not (PACKAGE / "jobs" / f"{job.group(1)}.py").exists():
                stale.append(f"{where}:{line} module {job.group(0)}")

            route = _ROUTE.match(raw)
            if route:
                shape = _route_shape(route.group(1))
                served = shape in routes or any(known.startswith(shape + "/") for known in routes)
                if not served:
                    stale.append(f"{where}:{line} route {route.group(1)}")

    assert not stale, "Documents name things the code does not have:\n" + "\n".join(stale)


# --- DEFINITIONS.md canonical values equal the code's ------------------------------------


def _definition_values(pattern: str) -> set[str]:
    text = (ROOT / "DEFINITIONS.md").read_text(encoding="utf-8")
    match = re.search(pattern, text, flags=re.DOTALL)
    assert match, f"DEFINITIONS.md no longer has the passage matched by {pattern!r}"
    return set(_BACKTICKED.findall(match.group(1)))


def test_definitions_canonical_values_equal_the_code() -> None:
    """Replaces "use DEFINITIONS.md terms verbatim" for the enumerated values."""
    asset_types = _definition_values(r"\*\*Asset type\*\*.*?Canonical values:(.*?)\.\s")
    assert asset_types == {member.value for member in AssetType}

    tax_treatments = _definition_values(r"\*\*Tax treatment\*\* —.*?Canonical values:(.*?)\.\s")
    assert tax_treatments == {member.value for member in TaxTreatment}

    detailed = _definition_values(r"preserves distinctly:(.*?)\(field")
    assert detailed == set(TAX_TREATMENTS)


# --- Every data table sorts on every column -----------------------------------------------

_TABLE_OPEN = re.compile(r"<table\b[^>]*>")
_LABELED_PLAIN_HEADER = re.compile(r"<(?:th|Th)\b[^>]*>\s*[^<{\s][^<{]*</(?:th|Th)>")


def test_labeled_table_headers_are_sortable() -> None:
    """Replaces the README "Table convention" and the UI contract's sortable-header rule.

    A header cell with a text label must be `<SortableTh>` (frontend/src/components/ui.tsx).
    A table that is not a sortable data table says why on its own tag:
    `<table data-sort-exempt="reason">`.
    """
    violations: list[str] = []
    for source in _tracked("frontend/src/*.tsx", "frontend/src/**/*.tsx"):
        if source.name == "ui.tsx":
            continue
        text = source.read_text(encoding="utf-8")
        for header in _LABELED_PLAIN_HEADER.finditer(text):
            opening_tags = [tag for tag in _TABLE_OPEN.finditer(text) if tag.end() <= header.start()]
            exempt = bool(opening_tags) and "data-sort-exempt=" in opening_tags[-1].group(0)
            if not exempt:
                where = source.relative_to(ROOT).as_posix()
                violations.append(f"{where}:{_line_of(text, header.start())} {header.group(0)}")

    assert not violations, (
        "Use <SortableTh> for these headers, or mark the table "
        'data-sort-exempt="reason":\n' + "\n".join(violations)
    )


# --- The API listens on loopback only -----------------------------------------------------


def test_api_launchers_bind_loopback_only() -> None:
    """Replaces "the API stays bound to 127.0.0.1:8000; do not expose port 8000"."""
    problems: list[str] = []
    for source in _tracked("scripts", "src"):
        if source.suffix not in {".py", ".bat", ".cmd", ".ps1", ".sh"}:
            continue
        where = source.relative_to(ROOT).as_posix()
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
            if "0.0.0.0" in line:
                problems.append(f"{where}:{number} binds every interface")
            if "-m uvicorn" in line and "--host 127.0.0.1" not in line:
                problems.append(f"{where}:{number} uvicorn launch without --host 127.0.0.1")
            if "uvicorn.run(" in line and 'host="127.0.0.1"' not in line:
                problems.append(f'{where}:{number} uvicorn.run without host="127.0.0.1"')

    assert not problems, "API launchers must bind 127.0.0.1:\n" + "\n".join(problems)


# --- The always-loaded rulebook stays small -----------------------------------------------


def test_root_rulebook_stays_within_its_byte_budget() -> None:
    """Every session pays for AGENTS.md. Put a new rule in a check, not in the rulebook."""
    size = (ROOT / "AGENTS.md").stat().st_size
    assert size <= ROOT_RULEBOOK_BYTE_BUDGET, (
        f"AGENTS.md is {size} bytes (budget {ROOT_RULEBOOK_BYTE_BUDGET}). Encode the new rule "
        "as a test, lint, or type; keep prose only for judgment a check cannot make."
    )
