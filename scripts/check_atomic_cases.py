"""Pytest collection gate for the V2 design cards (make test-v2-matrix).

An edge is (atomic ID, collected nodeid), not a file or a test count. Check
that the named assertion exists in that test or one of its local helpers.
This is structural validation, not a substitute for executing the test or
reviewing the oracle.
"""

import ast
from collections import Counter
from functools import lru_cache
from pathlib import Path
import re

import pytest

from scripts.check_test_design_matrix import (
    ValidationReport,
    scan_design_docs,
    scan_test_cases,
)


def documented_edges(root, definitions):
    """Expand the last column of each definition row, including each [parameter]."""
    edges = {}
    documents = {}
    for point, locations in definitions.items():
        path, line = locations[0].rsplit(":", 1)
        if path not in documents:
            documents[path] = (root / path).read_text(encoding="utf-8").splitlines()
        row = documents[path][int(line) - 1]
        for nodeid, checks in _row_cases(row, point, locations[0]):
            edge = (point, nodeid)
            if edge in edges:
                raise ValueError(f"duplicate mapping: {edge}")
            edges[edge] = checks
    return edges


def _row_cases(row, point, location):
    """Yield the fully qualified nodeids grouped by shared assertion(s)."""
    cell = row.rstrip(" |").rsplit("|", 1)[-1].strip()
    for link in cell.split("<br>"):
        target, _, witness = link.partition(" → ")
        parts = re.findall(r"`([^`]+)`", target)
        checks = re.findall(r"`([^`]+)`", witness)
        if not target.startswith("- [x] ") or not parts or not checks:
            raise ValueError(f"{location}: {point} missing case or assertion")
        for suffix in parts[1:] or [""]:
            yield parts[0] + suffix, checks


@lru_cache(maxsize=None)
def source_index(path):
    """Index the test and local assertion helpers without importing them."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    functions = {}
    tests = {}
    for node in ast.walk(ast.parse("\n".join(lines))):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[node.name] = node
            # pytest locations are zero-based and include the first decorator.
            start = min(part.lineno for part in [node, *node.decorator_list]) - 1
            tests[start] = node
    return lines, functions, tests


def assertion_names(test, functions):
    """Local helper names count only if the helper itself leads to a check."""
    visiting = set()

    def walk(func):
        if func in visiting:
            return set()
        visiting.add(func)
        names = set()
        for node in ast.walk(func):
            if isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant):
                names.add(ast.unparse(node.test))
            if not isinstance(node, ast.Call):
                continue
            callee = ast.unparse(node.func)
            name = callee.rsplit(".", maxsplit=1)[-1]
            if name in functions:
                nested = walk(functions[name])
                if nested:
                    names.update(nested)
                    names.add(callee)
            elif (
                name.startswith(("assert_", "reconcile_", "expect_"))
                or name == "raises"
            ):
                names.add(callee)
                if name == "assert_jsonrpc_error":
                    codes = list(node.args[1:2])
                    codes.extend(
                        k.value for k in node.keywords if k.arg == "expected_code"
                    )
                    names.update(f"{callee}({ast.unparse(code)})" for code in codes)
        visiting.remove(func)
        return names

    return walk(test)


def source_maps(path, pos):
    """TEST-MAP comments belong immediately above the outermost decorator."""
    lines, functions, tests = source_index(path)
    test = tests[pos]
    points = []
    while pos and lines[pos - 1].strip().startswith("#"):
        pos -= 1
        match = re.fullmatch(r"# TEST-MAP: (\S+)", lines[pos].strip())
        if match:
            points.append(match[1])
    return points, assertion_names(test, functions)


def check_items(items, edges, refs):
    """Compare both directions. Helper-only regressions have no atomic edges."""
    errors = []
    collected = set()
    sources = {}
    counted = Counter()
    for item in items:
        points = [
            point
            for mark in item.iter_markers("atomic_ids")
            for point in mark.args
            if not point.startswith("INV-")
        ]
        if not points and not (
            item.get_closest_marker("foundation")
            and item.originalname.startswith("test_unit_")
        ):
            errors.append(f"{item.nodeid}: unmarked V2 test")
        key = (item.path, item.location[1])
        if key not in sources:
            sources[key] = source_maps(*key)
            counted.update(sources[key][0])
        comments, checks = sources[key]
        if sorted(points) != sorted(comments) or len(points) != len(set(points)):
            errors.append(f"{item.nodeid}: TEST-MAP {comments} != atomic_ids {points}")
        for point in points:
            edge = (point, item.nodeid)
            collected.add(edge)
            if edge not in edges:
                errors.append(f"{edge}: undocumented case")
            for anchor in edges.get(edge, []):
                if anchor not in checks:
                    errors.append(f"{edge}: missing assertion {anchor}")
    for edge in sorted(set(edges) - collected):
        errors.append(f"{edge}: not collected with this marker")
    errors.extend(_annotation_errors(refs, counted))
    return errors


def _annotation_errors(refs, counted):
    """Reject markers on uncollected functions or standalone comments."""
    for point, locations in refs.items():
        if len(locations) != counted[point]:
            yield f"{point}: unattached or duplicate source annotation: {locations}"


def pytest_collection_finish(session):
    """Load only as an explicit plugin on a complete collection, never on -k runs."""
    root = session.config.rootpath
    report = ValidationReport()
    scan_design_docs(root, report)
    scan_test_cases(root, report)
    try:
        edges = documented_edges(root, report.defined_ids)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from error
    errors = check_items(session.items, edges, report.test_refs)
    if errors:
        raise pytest.UsageError("\n".join(errors[:20]))
    print(
        f"V2: {len(report.defined_ids)} points, {len(edges)} case links, "
        f"{len(set(node for _,node in edges))} mapped pytest items"
    )
