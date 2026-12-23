#!/usr/bin/env python3
"""Validate test-design artifacts, atomic test IDs, and test_cases/ coverage.

Zero third-party dependencies (Python 3 stdlib only). Checks:
1. `docs/test-design/decisions.tsv` (if present): valid 6-column TSV with
   non-empty `ts` on every data row.
2. `docs/test-design/rpc/*.md` and `docs/test-design/domains/*.md` (if present):
   extracts atomic test point IDs (e.g. `GT-IN-01`, `STX-OUT-02`, `INV-POOL-01`),
   detects duplicate definitions and dangling cross-references.
3. `test_cases/**/*.py`: extracts referenced atomic test point IDs and reports
   per-ID coverage plus dangling references.

Exit code:
- 0: clean (or warnings only when `--strict` is not enabled)
- 1: validation errors found (or any warning under `--strict`)
"""

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
import re
import sys
from typing import Dict, List, Set, Tuple

DECISIONS_COLUMNS = 6
ATOMIC_ID_PATTERN = re.compile(r"\b([A-Z][A-Z0-9]{1,7}-[A-Z][A-Z0-9]{1,7}-\d{2,3})\b")
TABLE_DEF_PATTERN = re.compile(
    r"^\s*\|\s*(?:\*\*|`)?([A-Z][A-Z0-9]{1,7}-[A-Z][A-Z0-9]{1,7}-\d{2,3})(?:\*\*|`)?\s*\|"
)
HEADING_OR_BULLET_DEF_PATTERN = re.compile(
    r"^\s*(?:#{1,6}\s+|[-*]\s+)(?:\*\*|`)?"
    r"([A-Z][A-Z0-9]{1,7}-[A-Z][A-Z0-9]{1,7}-\d{2,3})"
    r"(?:\*\*|`)?(?:\s*[:：|\u2014-]|\s|$)"
)


@dataclass
class ValidationReport:  # pylint: disable=too-many-instance-attributes
    """Structured result of matrix and coverage validation."""

    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    defined_ids: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    doc_refs: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    test_refs: Dict[str, List[str]] = field(default_factory=lambda: defaultdict(list))
    decisions_checked: bool = False
    decisions_rows: int = 0
    design_files_scanned: int = 0
    test_files_scanned: int = 0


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


def _scan_design_file(md_path: Path, root: Path, report: ValidationReport) -> None:
    rel_path = md_path.relative_to(root).as_posix()
    report.design_files_scanned += 1
    in_code_fence = False

    for lineno, line in enumerate(
        md_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue

        loc = f"{rel_path}:{lineno}"
        defined_on_line: Set[str] = set()
        for pattern in (TABLE_DEF_PATTERN, HEADING_OR_BULLET_DEF_PATTERN):
            match = pattern.match(line)
            if match:
                atomic_id = match.group(1)
                report.defined_ids[atomic_id].append(loc)
                defined_on_line.add(atomic_id)
                break

        for match in ATOMIC_ID_PATTERN.finditer(line):
            atomic_id = match.group(1)
            if atomic_id not in defined_on_line:
                report.doc_refs[atomic_id].append(loc)


def scan_design_docs(root: Path, report: ValidationReport) -> None:
    """Scan `docs/test-design/rpc/*.md` and `docs/test-design/domains/*.md`."""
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


def scan_test_cases(root: Path, report: ValidationReport) -> None:
    """Scan `test_cases/**/*.py` for atomic test point ID annotations."""
    test_root = root / "test_cases"
    if not test_root.is_dir():
        return

    for py_path in sorted(test_root.rglob("*.py")):
        report.test_files_scanned += 1
        rel_path = py_path.relative_to(root).as_posix()
        text = py_path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in ATOMIC_ID_PATTERN.finditer(line):
                atomic_id = match.group(1)
                report.test_refs[atomic_id].append(f"{rel_path}:{lineno}")

    if report.defined_ids:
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
