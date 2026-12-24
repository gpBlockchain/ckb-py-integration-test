#!/usr/bin/env python3
"""Validate test-design artifacts, atomic test IDs, and test_cases/ coverage.

Zero third-party dependencies (Python 3 stdlib only). Checks:
1. `docs/test-design/decisions.tsv` (if present): valid 6-column TSV with
   non-empty `ts` on every data row.
2. `docs/test-design/rpc/*.md` and `docs/test-design/domains/*.md` (if present):
   - extracts atomic test point IDs (`<ABBR>-(IN|OUT|SC|ST|CFG)-<NN>`, supporting
     multi-layer markdown such as `` `ID` ``, `**ID**`, ``**`ID`**``),
   - validates cross-interface invariants (`INV-<DOMAIN>-<NN>`),
   - detects malformed ID formats (e.g. `GT-IN-1`) in table first cells,
     headings, and list bullets,
   - detects duplicate definitions, dangling cross-references, and both
     per-section count and whole-document total mismatches (even when markdown
     bold wraps the unit, e.g. `共 **999 个** 原子测试点`).
3. `test_cases/**/*.py`: extracts ONLY explicit, structured coverage annotations:
   - `@pytest.mark.atomic_ids("GT-IN-01", ...)` decorators on functions,
     async functions, or classes (parsed via `ast` `decorator_list` only,
     ignoring arbitrary `.atomic_ids(...)` method calls), or
   - `# atomic-ids: GT-IN-01, GT-IN-02` (parsed via `tokenize` on real comments).
   Plain string constants, arbitrary calls, or legacy comments are never counted
   as coverage or dangling references; dangling explicit annotations are always
   checked even when zero IDs are defined.

Exit code:
- 0: clean (or warnings only when `--strict` is not enabled)
- 1: validation errors found (or any warning under `--strict`, or missing
  `decisions.tsv` / uncovered atomic IDs under `--require-full-coverage`)
"""

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass, field
import io
from pathlib import Path
import re
import sys
import tokenize
from typing import Dict, Iterable, List, Optional, Set, Tuple

DECISIONS_COLUMNS = 6

ATOMIC_CATEGORIES = r"(?:IN|OUT|SC|ST|CFG)"
_NON_ATOMIC_PREFIXES = r"(?!(?:INV|FIND|FG)-)"
ATOMIC_ID_EXACT = re.compile(
    rf"^{_NON_ATOMIC_PREFIXES}[A-Z][A-Z0-9]{{1,7}}-{ATOMIC_CATEGORIES}-\d{{2,3}}$"
)
ATOMIC_ID_SEARCH = re.compile(
    rf"\b({_NON_ATOMIC_PREFIXES}[A-Z][A-Z0-9]{{1,7}}-{ATOMIC_CATEGORIES}-\d{{2,3}})\b"
)
ATOMIC_ID_LOOSE = re.compile(
    rf"^{_NON_ATOMIC_PREFIXES}[A-Za-z][A-Za-z0-9]{{1,7}}-{ATOMIC_CATEGORIES}-[A-Za-z0-9]+$",
    re.IGNORECASE,
)

INVARIANT_ID_EXACT = re.compile(r"^INV-[A-Z][A-Z0-9]{1,7}-\d{2,3}$")
INVARIANT_ID_SEARCH = re.compile(r"\b(INV-[A-Z][A-Z0-9]{1,7}-\d{2,3})\b")
INVARIANT_ID_LOOSE = re.compile(r"^INV-[A-Za-z0-9]+-[A-Za-z0-9]+$", re.IGNORECASE)

TABLE_FIRST_CELL_PATTERN = re.compile(r"^\s*\|\s*([^|]+?)\s*\|")
HEADING_OR_BULLET_PREFIX = re.compile(r"^\s*(?:#{1,6}\s+|[-*]\s+)(.+)$")
HEADING_LINE_PATTERN = re.compile(r"^\s*#{1,6}\s+")
COMMENT_ANNOTATION_PATTERN = re.compile(r"^#\s*atomic-ids\s*:\s*(.+)$", re.IGNORECASE)

SECTION_RANGE_COUNT_PATTERN = re.compile(
    rf"共\s*(\d+)\s*个\s*原子测试点\s*[（(]\s*"
    rf"([A-Z][A-Z0-9]{{1,7}}-{ATOMIC_CATEGORIES})-\d{{2,3}}\s*[~～-]\s*"
    rf"([A-Z][A-Z0-9]{{1,7}}-{ATOMIC_CATEGORIES})-\d{{2,3}}"
)
DOC_TOTAL_SUMMARY_PATTERNS = (
    re.compile(r"(?:汇总|总计|合计|全文|全部)[^\n]*?共\s*(\d+)\s*个"),
    re.compile(r"^\s*\|?\s*(?:合计|总计)\s*\|(?:[^|\n]*\|)*\s*(\d+)\s*\|?\s*$"),
    re.compile(r"(?:合计|总计)\s*[：:]\s*[\d\s+]+\=\s*(\d+)"),
)
BARE_ATOMIC_COUNT_PATTERN = re.compile(r"共\s*(\d+)\s*个\s*原子测试点")
RPC_DOC_LINK_PATTERN = re.compile(
    r"(?:docs/test-design/rpc/|\.\./rpc/)([A-Za-z0-9_.-]+\.md)"
)


@dataclass
class ValidationReport:  # pylint: disable=too-many-instance-attributes
    """Structured result of matrix and coverage validation."""

    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    defined_ids: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    defined_invariants: Set[str] = field(default_factory=set)
    doc_refs: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    doc_inv_refs: Dict[str, List[str]] = field(
        default_factory=lambda: defaultdict(list)
    )
    test_refs: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    decisions_checked: bool = False
    decisions_rows: int = 0
    design_files_scanned: int = 0
    test_files_scanned: int = 0


def _strip_md_decorations(text: str) -> str:
    """Iteratively unwrap nested markdown wrappers such as ``**`ID`**``."""
    cleaned = text.strip()
    while cleaned:
        updated = cleaned
        for prefix, suffix in (("**", "**"), ("__", "__"), ("`", "`"), ("*", "*")):
            if (
                len(updated) > len(prefix) + len(suffix)
                and updated.startswith(prefix)
                and updated.endswith(suffix)
            ):
                updated = updated[len(prefix) : -len(suffix)].strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _strip_inline_md(line: str) -> str:
    """Strip inline markdown formatting tokens (`**`, `__`, `` ` ``) from a line."""
    return line.replace("**", "").replace("__", "").replace("`", "")


def validate_decisions_tsv(tsv_path: Path, report: ValidationReport) -> None:
    """Validate that `decisions.tsv` is a well-formed 6-column TSV."""
    if not tsv_path.is_file():
        return

    report.decisions_checked = True
    content = tsv_path.read_text(encoding="utf-8")
    lines = [line for line in content.splitlines() if line.strip()]
    if not lines:
        report.errors.append(f"{tsv_path}: file is empty (expected 6-column header)")
        return

    header_cols = lines[0].split("\t")
    if len(header_cols) != DECISIONS_COLUMNS:
        report.errors.append(
            f"{tsv_path}:1: expected {DECISIONS_COLUMNS} header columns, "
            f"found {len(header_cols)}"
        )

    for lineno, raw_line in enumerate(lines[1:], start=2):
        cols = raw_line.split("\t")
        report.decisions_rows += 1
        if len(cols) != DECISIONS_COLUMNS:
            report.errors.append(
                f"{tsv_path}:{lineno}: expected {DECISIONS_COLUMNS} columns, "
                f"found {len(cols)}"
            )
            continue
        if not cols[0].strip():
            report.errors.append(f"{tsv_path}:{lineno}: empty 'ts' (column 1)")


def _extract_leading_candidate(line: str) -> str:
    """Return the normalized leading ID candidate for a table/heading/bullet line."""
    table_match = TABLE_FIRST_CELL_PATTERN.match(line)
    if table_match:
        return _strip_md_decorations(table_match.group(1))

    hb_match = HEADING_OR_BULLET_PREFIX.match(line)
    if hb_match:
        body = hb_match.group(1).strip()
        token = re.split(r"[\s:：|\u2014]+", body, maxsplit=1)[0]
        return _strip_md_decorations(token)

    return ""


def _collect_methodology_invariants(root: Path, report: ValidationReport) -> None:
    """Collect canonical `INV-*` invariant IDs declared in methodology docs."""
    methodology = root / "docs" / "test-design" / "methodology.md"
    if methodology.is_file():
        text = methodology.read_text(encoding="utf-8")
        for match in INVARIANT_ID_SEARCH.finditer(text):
            report.defined_invariants.add(match.group(1))


def _record_design_line(
    line: str,
    loc: str,
    section_ids: Set[str],
    report: ValidationReport,
) -> Optional[str]:
    defined_on_line: Set[str] = set()
    defined_atomic: Optional[str] = None
    candidate = _extract_leading_candidate(line)

    if candidate:
        if ATOMIC_ID_EXACT.match(candidate):
            report.defined_ids[candidate].append(loc)
            section_ids.add(candidate)
            defined_on_line.add(candidate)
            defined_atomic = candidate
        elif INVARIANT_ID_EXACT.match(candidate):
            report.defined_invariants.add(candidate)
            defined_on_line.add(candidate)
        elif ATOMIC_ID_LOOSE.match(candidate) or INVARIANT_ID_LOOSE.match(candidate):
            report.errors.append(f"Invalid atomic ID format '{candidate}' at {loc}")

    for match in ATOMIC_ID_SEARCH.finditer(line):
        atomic_id = match.group(1)
        if atomic_id not in defined_on_line:
            report.doc_refs[atomic_id].append(loc)

    for match in INVARIANT_ID_SEARCH.finditer(line):
        inv_id = match.group(1)
        if inv_id not in defined_on_line:
            report.doc_inv_refs[inv_id].append(loc)

    return defined_atomic


def _extract_count_claim(line: str) -> Optional[Tuple[str, int, str]]:
    """Classify a count declaration as `range`, `total`, or `bare`.

    Returns `(kind, declared_count, prefix)` or `None`.
    """
    plain = _strip_inline_md(line)
    range_match = SECTION_RANGE_COUNT_PATTERN.search(plain)
    if range_match and range_match.group(2) == range_match.group(3):
        return ("range", int(range_match.group(1)), f"{range_match.group(2)}-")

    for pattern in DOC_TOTAL_SUMMARY_PATTERNS:
        total_match = pattern.search(plain)
        if total_match:
            return ("total", int(total_match.group(1)), "")

    bare_match = BARE_ATOMIC_COUNT_PATTERN.search(plain)
    if bare_match:
        return ("bare", int(bare_match.group(1)), "")

    return None


@dataclass
class _DocScanResult:
    """Internal scan result for a single RPC or domain design document."""

    rel_path: str
    is_domain_doc: bool
    defined_ids: Set[str]
    section_defs: Dict[int, Set[str]]
    claims: List[Tuple[str, int, str, int, str]]
    referenced_rpc_docs: Set[str]


def _validate_doc_counts(
    scan: _DocScanResult,
    expected_ids: Set[str],
    report: ValidationReport,
) -> None:
    actual_total = len(expected_ids)
    scope_label = "rollup" if scan.is_domain_doc else "defined"
    for kind, declared, prefix, sec_idx, loc in scan.claims:
        if kind == "range":
            actual_range = sum(1 for item in expected_ids if item.startswith(prefix))
            if declared != actual_range:
                report.errors.append(
                    f"Declared section count ({declared}) for '{prefix}*' does not "
                    f"match actual {scope_label} count ({actual_range}) at {loc}"
                )
        elif kind == "total":
            if declared != actual_total:
                report.errors.append(
                    f"Declared atomic ID total ({declared}) does not match actual "
                    f"{scope_label} count ({actual_total}) at {loc}"
                )
        else:
            sec_count = len(scan.section_defs.get(sec_idx, set()))
            expected = (
                sec_count
                if (not scan.is_domain_doc and 0 < sec_count < actual_total)
                else actual_total
            )
            if declared != expected:
                report.errors.append(
                    f"Declared atomic ID count ({declared}) does not match actual "
                    f"{scope_label} count ({expected}) at {loc}"
                )


def _scan_design_file(
    md_path: Path, root: Path, report: ValidationReport
) -> _DocScanResult:
    rel_path = md_path.relative_to(root).as_posix()
    is_domain_doc = md_path.parent.name == "domains"
    report.design_files_scanned += 1
    in_code_fence = False
    section_idx = 0
    result = _DocScanResult(
        rel_path=rel_path,
        is_domain_doc=is_domain_doc,
        defined_ids=set(),
        section_defs=defaultdict(set),
        claims=[],
        referenced_rpc_docs=set(),
    )

    for lineno, line in enumerate(
        md_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        if HEADING_LINE_PATTERN.match(line):
            section_idx += 1

        loc = f"{rel_path}:{lineno}"
        defined = _record_design_line(
            line, loc, result.section_defs[section_idx], report
        )
        if defined is not None:
            result.defined_ids.add(defined)
        if is_domain_doc:
            result.referenced_rpc_docs.update(RPC_DOC_LINK_PATTERN.findall(line))

        claim = _extract_count_claim(line)
        if claim is not None:
            result.claims.append((claim[0], claim[1], claim[2], section_idx, loc))

    return result


def _validate_domain_doc(
    scan: _DocScanResult,
    rpc_ids_by_name: Dict[str, Set[str]],
    report: ValidationReport,
) -> None:
    rollup_ids = set(scan.defined_ids)
    for rpc_name in sorted(scan.referenced_rpc_docs):
        if rpc_name not in rpc_ids_by_name:
            report.errors.append(
                f"Referenced RPC design doc 'docs/test-design/rpc/{rpc_name}' "
                f"not found (referenced by {scan.rel_path})"
            )
            continue
        rollup_ids.update(rpc_ids_by_name[rpc_name])
    _validate_doc_counts(scan, rollup_ids, report)


def scan_design_docs(root: Path, report: ValidationReport) -> None:
    """Scan `docs/test-design/rpc/*.md` and `docs/test-design/domains/*.md`."""
    _collect_methodology_invariants(root, report)
    design_root = root / "docs" / "test-design"

    rpc_ids_by_name: Dict[str, Set[str]] = {}
    rpc_dir = design_root / "rpc"
    if rpc_dir.is_dir():
        for md_path in sorted(rpc_dir.glob("*.md")):
            scan = _scan_design_file(md_path, root, report)
            rpc_ids_by_name[md_path.name] = scan.defined_ids
            _validate_doc_counts(scan, scan.defined_ids, report)

    domains_dir = design_root / "domains"
    if domains_dir.is_dir():
        for md_path in sorted(domains_dir.glob("*.md")):
            scan = _scan_design_file(md_path, root, report)
            _validate_domain_doc(scan, rpc_ids_by_name, report)

    for atomic_id, locations in sorted(report.defined_ids.items()):
        if len(locations) > 1:
            joined = ", ".join(locations)
            report.errors.append(
                f"Duplicate atomic ID definition '{atomic_id}' at: {joined}"
            )

    for atomic_id, locations in sorted(report.doc_refs.items()):
        if atomic_id not in report.defined_ids:
            joined = ", ".join(locations)
            report.warnings.append(
                f"Dangling atomic ID reference '{atomic_id}' in design docs at: {joined}"
            )

    for inv_id, locations in sorted(report.doc_inv_refs.items()):
        if inv_id not in report.defined_invariants:
            joined = ", ".join(locations)
            report.warnings.append(
                f"Dangling invariant reference '{inv_id}' in design docs at: {joined}"
            )


def _collect_pytest_aliases(tree: ast.AST) -> Tuple[Set[str], Set[str]]:
    """Collect local aliases imported for `pytest` and `pytest.mark`."""
    pytest_aliases: Set[str] = set()
    mark_aliases: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pytest":
                    pytest_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "pytest":
            for alias in node.names:
                if alias.name == "mark":
                    mark_aliases.add(alias.asname or alias.name)
    return pytest_aliases, mark_aliases


def _is_pytest_atomic_ids_call(
    node: ast.AST,
    pytest_aliases: Set[str],
    mark_aliases: Set[str],
) -> bool:
    """Return True only for `pytest.mark.atomic_ids(...)` or `mark.atomic_ids(...)`."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "atomic_ids"):
        return False
    owner = func.value
    if isinstance(owner, ast.Name) and owner.id in mark_aliases:
        return True
    if (
        isinstance(owner, ast.Attribute)
        and owner.attr == "mark"
        and isinstance(owner.value, ast.Name)
        and owner.value.id in pytest_aliases
    ):
        return True
    return False


def _extract_marker_atomic_ids(source: str) -> Iterable[Tuple[str, int]]:
    """Parse `@pytest.mark.atomic_ids(...)` decorators on functions and classes only."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    pytest_aliases, mark_aliases = _collect_pytest_aliases(tree)
    if not (pytest_aliases or mark_aliases):
        return []

    found: List[Tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for decorator in node.decorator_list:
            if not _is_pytest_atomic_ids_call(decorator, pytest_aliases, mark_aliases):
                continue
            for arg in decorator.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    found.append(
                        (arg.value.strip(), getattr(arg, "lineno", decorator.lineno))
                    )
    return found


def _extract_comment_atomic_ids(source: str) -> Iterable[Tuple[str, int]]:
    """Parse explicit `# atomic-ids: ID1, ID2` annotations on real comments."""
    found: List[Tuple[str, int]] = []
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for tok_type, tok_str, start, _, _ in tokens:
            if tok_type != tokenize.COMMENT:
                continue
            match = COMMENT_ANNOTATION_PATTERN.match(tok_str.strip())
            if not match:
                continue
            lineno = start[0]
            for raw_item in re.split(r"[\s,;]+", match.group(1).strip()):
                cleaned = raw_item.strip()
                if cleaned:
                    found.append((cleaned, lineno))
    except tokenize.TokenError:
        return found
    return found


def scan_test_cases(root: Path, report: ValidationReport) -> None:
    """Scan `test_cases/**/*.py` for explicit atomic test point annotations."""
    test_root = root / "test_cases"
    if not test_root.is_dir():
        return

    for py_path in sorted(test_root.rglob("*.py")):
        report.test_files_scanned += 1
        rel_path = py_path.relative_to(root).as_posix()
        text = py_path.read_text(encoding="utf-8", errors="ignore")

        annotations = list(_extract_marker_atomic_ids(text)) + list(
            _extract_comment_atomic_ids(text)
        )
        for raw_id, lineno in annotations:
            loc = f"{rel_path}:{lineno}"
            if ATOMIC_ID_EXACT.match(raw_id):
                report.test_refs[raw_id].append(loc)
            elif INVARIANT_ID_EXACT.match(raw_id):
                if raw_id not in report.defined_invariants:
                    report.warnings.append(
                        f"Dangling invariant '{raw_id}' in test_cases at: {loc}"
                    )
            else:
                report.errors.append(
                    f"Invalid atomic ID format '{raw_id}' in test annotation at {loc}"
                )

    for atomic_id, locations in sorted(report.test_refs.items()):
        if atomic_id not in report.defined_ids:
            joined = ", ".join(locations[:3])
            report.warnings.append(
                f"Dangling atomic ID '{atomic_id}' in test_cases at: {joined}"
            )


def run_validation(root: Path, require_full_coverage: bool = False) -> ValidationReport:
    """Run all test-design matrix checks rooted at `root`."""
    report = ValidationReport()
    decisions_path = root / "docs" / "test-design" / "decisions.tsv"
    validate_decisions_tsv(decisions_path, report)
    scan_design_docs(root, report)
    scan_test_cases(root, report)

    if require_full_coverage:
        if not report.decisions_checked:
            report.errors.append(f"Missing required decisions ledger: {decisions_path}")
        elif report.decisions_rows < 1:
            report.errors.append(f"Decisions ledger has 0 data rows: {decisions_path}")
        _, total, uncovered = summarize_coverage(report)
        if total == 0:
            report.errors.append(
                "Full coverage required: 0 atomic IDs defined in docs/test-design/"
            )
        elif uncovered:
            preview = ", ".join(uncovered[:20])
            suffix = f" (+{len(uncovered) - 20} more)" if len(uncovered) > 20 else ""
            report.errors.append(
                f"Full coverage required: {len(uncovered)}/{total} atomic ID(s) "
                f"uncovered: {preview}{suffix}"
            )
    return report


def summarize_coverage(report: ValidationReport) -> Tuple[int, int, List[str]]:
    """Return `(covered_count, total_defined, sorted_uncovered_ids)`."""
    defined = set(report.defined_ids.keys())
    covered = defined & set(report.test_refs.keys())
    uncovered = sorted(defined - covered)
    return len(covered), len(defined), uncovered


def format_report(report: ValidationReport) -> str:
    """Format a human-readable validation and coverage summary."""
    covered, total, uncovered = summarize_coverage(report)
    pct = (covered / total * 100.0) if total else 0.0
    lines = [
        "=== Test Design Matrix Check ===",
        f"decisions.tsv checked : {report.decisions_checked} (rows={report.decisions_rows})",
        f"design docs scanned   : {report.design_files_scanned}",
        f"test files scanned    : {report.test_files_scanned}",
        f"atomic IDs defined    : {total}",
        f"atomic IDs covered    : {covered}/{total} ({pct:.1f}%)",
    ]
    if uncovered:
        preview = ", ".join(uncovered[:20])
        suffix = f" (+{len(uncovered) - 20} more)" if len(uncovered) > 20 else ""
        lines.append(f"uncovered IDs         : {preview}{suffix}")
    if report.warnings:
        lines.append(f"warnings ({len(report.warnings)}):")
        lines.extend(f"  [WARN] {item}" for item in report.warnings)
    if report.errors:
        lines.append(f"errors ({len(report.errors)}):")
        lines.extend(f"  [ERROR] {item}" for item in report.errors)
    return "\n".join(lines)


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate docs/test-design/ matrices and test_cases/ atomic ID mappings."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory (defaults to parent of scripts/).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings (such as dangling atomic ID references) as failures.",
    )
    parser.add_argument(
        "--require-full-coverage",
        action="store_true",
        help=(
            "Fail (exit 1) if docs/test-design/decisions.tsv is missing or any "
            "defined atomic ID is uncovered."
        ),
    )
    return parser.parse_args(argv)


def main(argv: List[str] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    report = run_validation(
        args.root.resolve(), require_full_coverage=args.require_full_coverage
    )
    print(format_report(report))

    if report.errors:
        return 1
    if args.strict and report.warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
