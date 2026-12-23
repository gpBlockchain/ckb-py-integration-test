#!/usr/bin/env python3
"""Validate test-design artifacts, atomic test IDs, and test_cases/ coverage.

Zero third-party dependencies (Python 3 stdlib only). Checks:
1. `docs/test-design/decisions.tsv` (if present): valid 6-column TSV with
   non-empty `ts` on every data row.
2. `docs/test-design/rpc/*.md` and `docs/test-design/domains/*.md` (if present):
   - extracts atomic test point IDs (`<ABBR>-(IN|OUT|SC|ST|CFG)-<NN>`, supporting
     multi-layer markdown such as `` `ID` ``, `**ID**`, ``**`ID`**``),
   - validates cross-interface invariants (`INV-<DOMAIN>-<NN>`),
   - detects malformed ID formats (e.g. `GT-IN-1`), duplicate definitions,
     dangling cross-references, and declared-total vs actual-count mismatches.
3. `test_cases/**/*.py`: extracts ONLY explicit, structured coverage annotations:
   - `@pytest.mark.atomic_ids("GT-IN-01", ...)` (parsed via `ast`), or
   - `# atomic-ids: GT-IN-01, GT-IN-02` (parsed via `tokenize` on real comments).
   Plain string constants or legacy comments are never counted as coverage or
   dangling references; dangling explicit annotations are always checked even
   when zero IDs are defined.

Exit code:
- 0: clean (or warnings only when `--strict` is not enabled)
- 1: validation errors found (or any warning under `--strict`)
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
ATOMIC_ID_EXACT = re.compile(rf"^[A-Z][A-Z0-9]{{1,7}}-{ATOMIC_CATEGORIES}-\d{{2,3}}$")
ATOMIC_ID_SEARCH = re.compile(
    rf"\b([A-Z][A-Z0-9]{{1,7}}-{ATOMIC_CATEGORIES}-\d{{2,3}})\b"
)
ATOMIC_ID_LOOSE = re.compile(
    rf"^[A-Za-z][A-Za-z0-9]{{1,7}}-{ATOMIC_CATEGORIES}-[A-Za-z0-9]+$",
    re.IGNORECASE,
)

INVARIANT_ID_EXACT = re.compile(r"^INV-[A-Z][A-Z0-9]{1,7}-\d{2,3}$")
INVARIANT_ID_SEARCH = re.compile(r"\b(INV-[A-Z][A-Z0-9]{1,7}-\d{2,3})\b")
INVARIANT_ID_LOOSE = re.compile(r"^INV-[A-Za-z0-9]+-[A-Za-z0-9]+$", re.IGNORECASE)

TABLE_FIRST_CELL_PATTERN = re.compile(r"^\s*\|\s*([^|]+?)\s*\|")
HEADING_OR_BULLET_PREFIX = re.compile(r"^\s*(?:#{1,6}\s+|[-*]\s+)(.+)$")
COMMENT_ANNOTATION_PATTERN = re.compile(r"^#\s*atomic-ids\s*:\s*(.+)$", re.IGNORECASE)

DECLARED_TOTAL_PATTERNS = (
    re.compile(r"共\s*(?:\*\*|`)?(\d+)(?:\*\*|`)?\s*个\s*原子测试点"),
    re.compile(r"(?:汇总|总计|合计)[^\n]*?共\s*(?:\*\*|`)?(\d+)(?:\*\*|`)?\s*个"),
    re.compile(
        r"^\s*\|?\s*(?:\*\*|`)?(?:合计|总计)(?:\*\*|`)?\s*\|"
        r"(?:[^|\n]*\|)*\s*(?:\*\*|`)?(\d+)(?:\*\*|`)?\s*\|?\s*$"
    ),
    re.compile(r"(?:合计|总计)\s*[：:]\s*[\d\s+]+\=\s*(?:\*\*|`)?(\d+)(?:\*\*|`)?"),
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


def _extract_leading_candidate(line: str) -> Tuple[str, bool]:
    """Return `(candidate_token, is_table_cell)` for a definition line."""
    table_match = TABLE_FIRST_CELL_PATTERN.match(line)
    if table_match:
        return _strip_md_decorations(table_match.group(1)), True

    hb_match = HEADING_OR_BULLET_PREFIX.match(line)
    if hb_match:
        body = hb_match.group(1).strip()
        token = re.split(r"[\s:：|\u2014]+", body, maxsplit=1)[0]
        return _strip_md_decorations(token), False

    return "", False


def _collect_methodology_invariants(root: Path, report: ValidationReport) -> None:
    """Collect canonical `INV-*` invariant IDs declared in methodology/domain docs."""
    design_root = root / "docs" / "test-design"
    methodology = design_root / "methodology.md"
    if methodology.is_file():
        text = methodology.read_text(encoding="utf-8")
        for match in INVARIANT_ID_SEARCH.finditer(text):
            report.defined_invariants.add(match.group(1))


def _match_declared_total(line: str) -> Optional[int]:
    for pattern in DECLARED_TOTAL_PATTERNS:
        total_match = pattern.search(line)
        if total_match:
            return int(total_match.group(1))
    return None


def _record_design_line(
    line: str,
    loc: str,
    doc_defined_ids: Set[str],
    report: ValidationReport,
) -> None:
    defined_on_line: Set[str] = set()
    candidate, is_table_cell = _extract_leading_candidate(line)

    if candidate:
        if ATOMIC_ID_EXACT.match(candidate):
            report.defined_ids[candidate].append(loc)
            doc_defined_ids.add(candidate)
            defined_on_line.add(candidate)
        elif INVARIANT_ID_EXACT.match(candidate):
            report.defined_invariants.add(candidate)
            defined_on_line.add(candidate)
        elif is_table_cell and (
            ATOMIC_ID_LOOSE.match(candidate) or INVARIANT_ID_LOOSE.match(candidate)
        ):
            report.errors.append(f"Invalid atomic ID format '{candidate}' at {loc}")

    for match in ATOMIC_ID_SEARCH.finditer(line):
        atomic_id = match.group(1)
        if atomic_id not in defined_on_line:
            report.doc_refs[atomic_id].append(loc)

    for match in INVARIANT_ID_SEARCH.finditer(line):
        inv_id = match.group(1)
        if inv_id not in defined_on_line:
            report.doc_inv_refs[inv_id].append(loc)


def _scan_design_file(md_path: Path, root: Path, report: ValidationReport) -> None:
    rel_path = md_path.relative_to(root).as_posix()
    report.design_files_scanned += 1
    in_code_fence = False
    doc_defined_ids: Set[str] = set()
    declared_totals: List[Tuple[int, str]] = []

    for lineno, line in enumerate(
        md_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue

        loc = f"{rel_path}:{lineno}"
        _record_design_line(line, loc, doc_defined_ids, report)
        declared = _match_declared_total(line)
        if declared is not None:
            declared_totals.append((declared, loc))

    actual_count = len(doc_defined_ids)
    for declared, loc in declared_totals:
        if declared != actual_count:
            report.errors.append(
                f"Declared atomic ID total ({declared}) does not match actual "
                f"defined count ({actual_count}) at {loc}"
            )


def scan_design_docs(root: Path, report: ValidationReport) -> None:
    """Scan `docs/test-design/rpc/*.md` and `docs/test-design/domains/*.md`."""
    _collect_methodology_invariants(root, report)
    design_root = root / "docs" / "test-design"
    for subdir in ("rpc", "domains"):
        target_dir = design_root / subdir
        if not target_dir.is_dir():
            continue
        for md_path in sorted(target_dir.glob("*.md")):
            _scan_design_file(md_path, root, report)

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


def _extract_marker_atomic_ids(source: str) -> Iterable[Tuple[str, int]]:
    """Parse `@pytest.mark.atomic_ids(...)` arguments via Python AST."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    found: List[Tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_atomic_marker = (
            isinstance(func, ast.Attribute) and func.attr == "atomic_ids"
        ) or (isinstance(func, ast.Name) and func.id == "atomic_ids")
        if not is_atomic_marker:
            continue
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.append((arg.value.strip(), getattr(arg, "lineno", node.lineno)))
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


def run_validation(root: Path) -> ValidationReport:
    """Run all test-design matrix checks rooted at `root`."""
    report = ValidationReport()
    validate_decisions_tsv(root / "docs" / "test-design" / "decisions.tsv", report)
    scan_design_docs(root, report)
    scan_test_cases(root, report)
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
    return parser.parse_args(argv)


def main(argv: List[str] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    report = run_validation(args.root.resolve())
    print(format_report(report))

    if report.errors:
        return 1
    if args.strict and report.warnings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
