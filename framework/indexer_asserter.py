# pylint: disable=too-many-lines
"""Domain 3 (IDX) multi-view reconciler & independent UTXO/history oracles.

Implements strict wire-format validation, independent Chain Oracle evaluation,
dual-backend parity reconciliation with explicit `FIND-IDX-*` divergence rules,
pagination anti-loop checks, and `INV-IDX-01` .. `INV-IDX-07` verifiers.
Adheres strictly to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from collections import Counter
from dataclasses import dataclass
import re
import struct
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from framework.helper.indexer_builder import (
    ChainOracleState,
    OutPointKey,
    TxHistoryRecord,
    scan_chain_oracle,
)

_WIRE_HEX_UINT_RE = re.compile(r"\A0x(?:0|[1-9a-f][0-9a-f]*)\Z")
_WIRE_HEX_BYTES_RE = re.compile(r"\A0x(?:[0-9a-f]{2})*\Z")
_WIRE_H256_RE = re.compile(r"\A0x[0-9a-f]{64}\Z")
_DATA_HASH_TYPE_RE = re.compile(r"\Adata(?:[1-9]|[1-9][0-9]|1[01][0-9]|12[0-7])\Z")

VALID_HASH_TYPES = frozenset(("data", "type", "data1", "data2"))
VALID_IO_TYPES = frozenset(("input", "output"))
VALID_BACKENDS = frozenset(("indexer", "rich_indexer"))

SCRIPT_KEYS = frozenset(("code_hash", "hash_type", "args"))
OUT_POINT_KEYS = frozenset(("tx_hash", "index"))
CELL_OUTPUT_KEYS = frozenset(("capacity", "lock", "type"))
INDEXER_TIP_KEYS = frozenset(("block_hash", "block_number"))
INDEXER_CELL_KEYS = frozenset(
    ("output", "output_data", "out_point", "block_number", "tx_index")
)
PAGINATION_KEYS = frozenset(("objects", "last_cursor"))
TX_UNGROUPED_KEYS = frozenset(
    ("tx_hash", "block_number", "tx_index", "io_index", "io_type")
)
TX_GROUPED_KEYS = frozenset(("tx_hash", "block_number", "tx_index", "cells"))
CAPACITY_KEYS = frozenset(("capacity", "block_hash", "block_number"))

KNOWN_FIND_DIVERGENCES = frozenset(
    (
        "FIND-IDX-01",  # Empty capacity: RocksDB "0x0" vs RichIndexer null
        "FIND-IDX-02",  # RocksDB grouped=true filtered empty returns non-empty cursor
        "FIND-IDX-03",  # get_transactions 4 extra filters & filter.script exact vs prefix
        "FIND-IDX-04",  # RichIndexer ungrouped multi-page same-tx cursor loop
        "FIND-IDX-05",  # RichIndexer prefix upper-bound truncation on 0xff*
        "FIND-IDX-06",  # Empty tx cursor: RocksDB "0x" vs RichIndexer 12B/8B zero
        "FIND-IDX-07",  # RocksDB get_cells_capacity script_len_range closed upper bound
        "FIND-IDX-08",  # RocksDB 65535B args desc miss
        "FIND-IDX-14",  # Multi-args prefix sort order & same-tx io order difference
    )
)

__all__ = [
    "OutPointKey",
    "ChainOracleState",
    "TxHistoryRecord",
    "IndexerQuerySpec",
    "PaginationCheckOptions",
    "KNOWN_FIND_DIVERGENCES",
    "calc_script_raw_len",
    "match_bytes_mode",
    "in_half_open",
    "match_script",
    "oracle_query_cells",
    "oracle_query_capacity",
    "oracle_query_transactions",
    "assert_wire_hex_uint",
    "assert_wire_hex_bytes",
    "assert_wire_h256",
    "assert_wire_cursor",
    "assert_script_schema",
    "assert_out_point_schema",
    "assert_cell_output_schema",
    "assert_indexer_tip_schema",
    "assert_indexer_cell_schema",
    "assert_cells_page_schema",
    "assert_tx_entry_schema",
    "assert_transactions_page_schema",
    "assert_cells_capacity_schema",
    "assert_indexer_tip_synced",
    "assert_cells_match_oracle",
    "assert_capacity_equals_sum",
    "assert_dual_backend_parity",
    "assert_pagination_complete",
    "IndexerAsserter",
]


@dataclass(frozen=True)
class IndexerQuerySpec:
    """Normalized query specification for independent oracle & RPC execution."""

    search_key: Dict[str, Any]
    order: str = "asc"
    limit: int = 100
    backend: str = "indexer"


@dataclass(frozen=True)
class PaginationCheckOptions:
    """Optional strict page-level checks for `assert_pagination_complete`."""

    limit: Optional[int] = None
    backend: Optional[str] = None
    method: Optional[str] = None
    grouped: bool = False
    ordered: bool = True


def _sorted_repr(items: Iterable[Any]) -> List[str]:
    return sorted(repr(item) for item in items)


# ---------------------------------------------------------------------------
# 1. Strict Wire Encoding & Schema Validators (always raise AssertionError)
# ---------------------------------------------------------------------------


def assert_wire_hex_uint(value: Any, field_name: str, max_bits: int = 64) -> int:
    """Validate strict CKB `Uint32`/`Uint64` wire encoding (`\\A0x(0|[1-9a-f][0-9a-f]*)\\Z`)."""
    assert isinstance(value, str) and _WIRE_HEX_UINT_RE.fullmatch(
        value
    ), f"{field_name}: invalid strict hex uint: {value!r}"
    parsed = int(value, 16)
    max_val = (1 << max_bits) - 1
    assert parsed <= max_val, f"{field_name}: {value!r} exceeds u{max_bits}::MAX"
    return parsed


def assert_wire_hex_bytes(value: Any, field_name: str) -> bytes:
    """Validate strict CKB `JsonBytes` wire encoding (`\\A0x([0-9a-f]{2})*\\Z`)."""
    assert isinstance(value, str) and _WIRE_HEX_BYTES_RE.fullmatch(
        value
    ), f"{field_name}: invalid lowercase even-length hex bytes: {value!r}"
    return bytes.fromhex(value[2:])


def assert_wire_h256(value: Any, field_name: str) -> str:
    """Validate strict CKB `H256` wire encoding (`\\A0x[0-9a-f]{64}\\Z`)."""
    assert isinstance(value, str) and _WIRE_H256_RE.fullmatch(
        value
    ), f"{field_name}: invalid lowercase H256: {value!r}"
    return value


def assert_wire_cursor(
    value: Any,
    field_name: str = "last_cursor",
    backend: Optional[str] = None,
    expected_rich_len: Optional[int] = None,
) -> bytes:
    """Validate `JsonBytes` cursor and optional RichIndexer fixed byte length."""
    raw = assert_wire_hex_bytes(value, field_name)
    if backend == "rich_indexer" and expected_rich_len is not None and raw:
        assert len(raw) == expected_rich_len, (
            f"{field_name}: RichIndexer cursor expected {expected_rich_len} bytes, "
            f"got {len(raw)} ({value!r})"
        )
    return raw


def _assert_exact_dict_keys(
    obj: Any, expected_keys: frozenset, label: str
) -> Dict[str, Any]:
    assert isinstance(
        obj, dict
    ), f"{label}: expected dict, got {type(obj).__name__}: {obj!r}"
    actual_keys = set(obj.keys())
    assert actual_keys == expected_keys, (
        f"{label}: keys mismatch: actual={sorted(actual_keys, key=repr)}, "
        f"expected={sorted(expected_keys, key=repr)}"
    )
    return obj


def _assert_hash_type(value: Any, field_name: str) -> str:
    assert isinstance(
        value, str
    ), f"{field_name}: expected str hash_type, got {type(value).__name__}: {value!r}"
    assert value in VALID_HASH_TYPES or _DATA_HASH_TYPE_RE.fullmatch(
        value
    ), f"{field_name}: invalid ScriptHashType: {value!r}"
    return value


def assert_script_schema(script: Any, field_name: str = "script") -> Dict[str, Any]:
    """Validate exact 3-key CKB `Script` dict."""
    obj = _assert_exact_dict_keys(script, SCRIPT_KEYS, field_name)
    assert_wire_h256(obj["code_hash"], f"{field_name}.code_hash")
    _assert_hash_type(obj["hash_type"], f"{field_name}.hash_type")
    assert_wire_hex_bytes(obj["args"], f"{field_name}.args")
    return obj


def assert_out_point_schema(
    out_point: Any, field_name: str = "out_point"
) -> Dict[str, Any]:
    """Validate exact 2-key CKB `OutPoint` dict."""
    obj = _assert_exact_dict_keys(out_point, OUT_POINT_KEYS, field_name)
    assert_wire_h256(obj["tx_hash"], f"{field_name}.tx_hash")
    assert_wire_hex_uint(obj["index"], f"{field_name}.index", max_bits=32)
    return obj


def assert_cell_output_schema(
    output: Any, field_name: str = "output"
) -> Dict[str, Any]:
    """Validate exact 3-key CKB `CellOutput` dict."""
    obj = _assert_exact_dict_keys(output, CELL_OUTPUT_KEYS, field_name)
    assert_wire_hex_uint(obj["capacity"], f"{field_name}.capacity", max_bits=64)
    assert_script_schema(obj["lock"], f"{field_name}.lock")
    if obj["type"] is not None:
        assert_script_schema(obj["type"], f"{field_name}.type")
    return obj


def assert_indexer_tip_schema(
    tip: Any, allow_null: bool = False
) -> Optional[Dict[str, Any]]:
    """Validate `get_indexer_tip` response (`None` or exact 2-key `IndexerTip`)."""
    if tip is None:
        assert allow_null, "get_indexer_tip returned None unexpectedly"
        return None
    obj = _assert_exact_dict_keys(tip, INDEXER_TIP_KEYS, "IndexerTip")
    assert_wire_h256(obj["block_hash"], "IndexerTip.block_hash")
    assert_wire_hex_uint(obj["block_number"], "IndexerTip.block_number", max_bits=64)
    return obj


def assert_indexer_cell_schema(cell: Any, with_data: bool = True) -> Dict[str, Any]:
    """Validate exact 5-key `IndexerCell` dict and `with_data` nullability."""
    obj = _assert_exact_dict_keys(cell, INDEXER_CELL_KEYS, "IndexerCell")
    assert_cell_output_schema(obj["output"], "IndexerCell.output")
    if with_data:
        assert_wire_hex_bytes(obj["output_data"], "IndexerCell.output_data")
    else:
        assert (
            obj["output_data"] is None
        ), f"IndexerCell.output_data must be None when with_data=False, got {obj['output_data']!r}"
    assert_out_point_schema(obj["out_point"], "IndexerCell.out_point")
    assert_wire_hex_uint(obj["block_number"], "IndexerCell.block_number", max_bits=64)
    assert_wire_hex_uint(obj["tx_index"], "IndexerCell.tx_index", max_bits=32)
    return obj


def assert_cells_page_schema(
    page: Any, with_data: bool = True, backend: Optional[str] = None
) -> Dict[str, Any]:
    """Validate `IndexerPagination<IndexerCell>` response."""
    obj = _assert_exact_dict_keys(page, PAGINATION_KEYS, "get_cells page")
    assert isinstance(
        obj["objects"], list
    ), f"get_cells.objects must be list, got {type(obj['objects']).__name__}"
    for item in obj["objects"]:
        assert_indexer_cell_schema(item, with_data=with_data)
    if obj["objects"]:
        assert (
            obj["last_cursor"] != "0x"
        ), "Non-empty get_cells page must not return empty last_cursor '0x'"
    assert_wire_cursor(
        obj["last_cursor"],
        "get_cells.last_cursor",
        backend=backend,
        expected_rich_len=8,
    )
    return obj


def assert_tx_entry_schema(entry: Any, grouped: bool = False) -> Dict[str, Any]:
    """Validate `IndexerTxWithCell` (5 keys) or `IndexerTxWithCells` (4 keys)."""
    if not grouped:
        obj = _assert_exact_dict_keys(entry, TX_UNGROUPED_KEYS, "IndexerTxWithCell")
        assert_wire_h256(obj["tx_hash"], "IndexerTxWithCell.tx_hash")
        assert_wire_hex_uint(obj["block_number"], "IndexerTxWithCell.block_number", 64)
        assert_wire_hex_uint(obj["tx_index"], "IndexerTxWithCell.tx_index", 32)
        assert_wire_hex_uint(obj["io_index"], "IndexerTxWithCell.io_index", 32)
        io_type = obj["io_type"]
        assert (
            isinstance(io_type, str) and io_type in VALID_IO_TYPES
        ), f"IndexerTxWithCell.io_type invalid: {io_type!r}"
        return obj

    obj = _assert_exact_dict_keys(entry, TX_GROUPED_KEYS, "IndexerTxWithCells")
    assert_wire_h256(obj["tx_hash"], "IndexerTxWithCells.tx_hash")
    assert_wire_hex_uint(obj["block_number"], "IndexerTxWithCells.block_number", 64)
    assert_wire_hex_uint(obj["tx_index"], "IndexerTxWithCells.tx_index", 32)
    cells = obj["cells"]
    assert (
        isinstance(cells, list) and cells
    ), f"IndexerTxWithCells.cells must be non-empty list: {cells!r}"
    for pair in cells:
        assert (
            isinstance(pair, (list, tuple)) and len(pair) == 2
        ), f"IndexerTxWithCells.cells entry must be 2-element pair: {pair!r}"
        io_type, io_index = pair[0], pair[1]
        assert (
            isinstance(io_type, str) and io_type in VALID_IO_TYPES
        ), f"IndexerTxWithCells io_type invalid: {io_type!r}"
        assert_wire_hex_uint(io_index, "IndexerTxWithCells.io_index", 32)
    return obj


def assert_transactions_page_schema(
    page: Any, grouped: bool = False, backend: Optional[str] = None
) -> Dict[str, Any]:
    """Validate `IndexerPagination<IndexerTx>` response."""
    obj = _assert_exact_dict_keys(page, PAGINATION_KEYS, "get_transactions page")
    assert isinstance(
        obj["objects"], list
    ), f"get_transactions.objects must be list, got {type(obj['objects']).__name__}"
    for item in obj["objects"]:
        assert_tx_entry_schema(item, grouped=grouped)
    if obj["objects"]:
        assert (
            obj["last_cursor"] != "0x"
        ), "Non-empty get_transactions page must not return empty last_cursor '0x'"
    assert_wire_cursor(
        obj["last_cursor"],
        "get_transactions.last_cursor",
        backend=backend,
        expected_rich_len=8 if grouped else 12,
    )
    return obj


def assert_cells_capacity_schema(
    resp: Any, allow_null: bool = False
) -> Optional[Dict[str, Any]]:
    """Validate `get_cells_capacity` response (`None` or exact 3-key dict)."""
    if resp is None:
        assert allow_null, "get_cells_capacity returned None unexpectedly"
        return None
    obj = _assert_exact_dict_keys(resp, CAPACITY_KEYS, "IndexerCellsCapacity")
    assert_wire_hex_uint(obj["capacity"], "IndexerCellsCapacity.capacity", 64)
    assert_wire_h256(obj["block_hash"], "IndexerCellsCapacity.block_hash")
    assert_wire_hex_uint(obj["block_number"], "IndexerCellsCapacity.block_number", 64)
    return obj


# ---------------------------------------------------------------------------
# 2. Independent Pure-Python Filter Predicates & Oracle Evaluators
# ---------------------------------------------------------------------------


def calc_script_raw_len(script: Optional[Dict[str, Any]]) -> int:
    """Independent CKB indexer script_len formula: `0` if None else `32 + 1 + len(args)`."""
    if script is None:
        return 0
    assert isinstance(
        script, dict
    ), f"script must be dict or None, got {type(script).__name__}: {script!r}"
    args_bytes = assert_wire_hex_bytes(script.get("args"), "script.args")
    return 33 + len(args_bytes)


def match_bytes_mode(actual: bytes, target: bytes, mode: str = "prefix") -> bool:
    """Independent byte matcher for `prefix` / `exact` / `partial` modes."""
    if mode == "exact":
        return actual == target
    if mode == "partial":
        return target in actual
    if mode == "prefix":
        return actual.startswith(target)
    raise AssertionError(f"Unsupported byte match mode: {mode!r}")


def in_half_open(val: int, range_pair: Sequence[str]) -> bool:
    """Independent `[start, end)` half-open uint64 range predicate."""
    assert (
        isinstance(range_pair, (list, tuple)) and len(range_pair) == 2
    ), f"Invalid range_pair: {range_pair!r}"
    low_val = int(range_pair[0], 16)
    high_val = int(range_pair[1], 16)
    return low_val <= val < high_val


def match_script(
    actual: Optional[Dict[str, Any]],
    target: Dict[str, Any],
    mode: str = "prefix",
) -> bool:
    """Independent CKB Script predicate (`code_hash`, `hash_type`, `args` mode)."""
    if actual is None:
        return False
    assert_script_schema(actual, "actual_script")
    assert_script_schema(target, "target_script")
    if actual["code_hash"].lower() != target["code_hash"].lower():
        return False
    if actual["hash_type"] != target["hash_type"]:
        return False
    actual_args = assert_wire_hex_bytes(actual["args"], "actual_script.args")
    target_args = assert_wire_hex_bytes(target["args"], "target_script.args")
    return match_bytes_mode(actual_args, target_args, mode)


def _matches_output_filters(
    output: Dict[str, Any],
    output_data: str,
    block_number: int,
    search_key: Dict[str, Any],
    dual_mode: str = "prefix",
) -> bool:
    """Apply all 7 `search_key.filter` subfields to an output & block height."""
    assert_cell_output_schema(output, "oracle.output")
    flt = search_key.get("filter") or {}
    script_type = search_key["script_type"]
    dual_script = output["type"] if script_type == "lock" else output["lock"]
    data_bytes = assert_wire_hex_bytes(output_data, "oracle.output_data")

    checks = [
        flt.get("script") is None
        or match_script(dual_script, flt["script"], mode=dual_mode),
        flt.get("script_len_range") is None
        or in_half_open(calc_script_raw_len(dual_script), flt["script_len_range"]),
        flt.get("output_data") is None
        or match_bytes_mode(
            data_bytes,
            assert_wire_hex_bytes(flt["output_data"], "filter.output_data"),
            flt.get("output_data_filter_mode") or "prefix",
        ),
        flt.get("output_data_len_range") is None
        or in_half_open(len(data_bytes), flt["output_data_len_range"]),
        flt.get("output_capacity_range") is None
        or in_half_open(int(output["capacity"], 16), flt["output_capacity_range"]),
        flt.get("block_range") is None
        or in_half_open(block_number, flt["block_range"]),
    ]
    return all(checks)


def _cell_sort_key(cell: Dict[str, Any], script_type: str, backend: str) -> Any:
    block_num = int(cell["block_number"], 16)
    tx_idx = int(cell["tx_index"], 16)
    out_idx = int(cell["out_point"]["index"], 16)
    if backend == "indexer":
        primary = (
            cell["output"]["lock"] if script_type == "lock" else cell["output"]["type"]
        )
        args_bytes = bytes.fromhex(primary["args"][2:])
        return args_bytes + struct.pack(">QII", block_num, tx_idx, out_idx)
    return (block_num, tx_idx, out_idx)


def oracle_query_cells(
    oracle: ChainOracleState,
    search_key: Dict[str, Any],
    apply_pool_overlay: bool = False,
    order: str = "asc",
    backend: str = "indexer",
) -> List[Dict[str, Any]]:
    """Independently evaluate `get_cells(search_key, order)` against `ChainOracleState`."""
    assert order in ("asc", "desc"), f"Unsupported order: {order!r}"
    assert backend in VALID_BACKENDS, f"Unsupported backend: {backend!r}"
    script_type = search_key["script_type"]
    search_mode = search_key.get("script_search_mode") or "prefix"
    with_data = search_key.get("with_data", True)
    if with_data is None:
        with_data = True
    consumed = set(oracle.pool_consumed) if apply_pool_overlay else set()

    matched: List[Dict[str, Any]] = []
    for op_key, cell in oracle.live_cells.items():
        if op_key in consumed:
            continue
        primary = (
            cell["output"]["lock"] if script_type == "lock" else cell["output"]["type"]
        )
        if not match_script(primary, search_key["script"], mode=search_mode):
            continue
        block_num = int(cell["block_number"], 16)
        if not _matches_output_filters(
            cell["output"], cell["output_data"], block_num, search_key
        ):
            continue
        projected = dict(cell)
        if not with_data:
            projected["output_data"] = None
        matched.append(projected)
    matched.sort(
        key=lambda cell: _cell_sort_key(cell, script_type, backend),
        reverse=(order == "desc"),
    )
    return matched


def oracle_query_capacity(
    oracle: ChainOracleState,
    search_key: Dict[str, Any],
    apply_pool_overlay: bool = False,
) -> int:
    """Independently compute exact Shannon capacity sum for `search_key`."""
    cells = oracle_query_cells(
        oracle, search_key, apply_pool_overlay=apply_pool_overlay
    )
    return sum(int(cell["output"]["capacity"], 16) for cell in cells)


def _tx_record_matches(
    rec: TxHistoryRecord, search_key: Dict[str, Any], backend: str
) -> bool:
    script_type = search_key["script_type"]
    search_mode = search_key.get("script_search_mode") or "prefix"
    primary = rec.output["lock"] if script_type == "lock" else rec.output["type"]
    if not match_script(primary, search_key["script"], mode=search_mode):
        return False
    flt = search_key.get("filter") or {}
    if backend == "indexer":
        dual = rec.output["type"] if script_type == "lock" else rec.output["lock"]
        if flt.get("script") is not None and not match_script(
            dual, flt["script"], mode="exact"
        ):
            return False
        if flt.get("block_range") is not None and not in_half_open(
            rec.block_number, flt["block_range"]
        ):
            return False
        return True
    return _matches_output_filters(
        rec.output, rec.output_data, rec.block_number, search_key, dual_mode="prefix"
    )


def _tx_record_sort_key(rec: TxHistoryRecord, script_type: str, backend: str) -> Any:
    io_rank = 0 if rec.io_type == "input" else 1
    if backend == "indexer":
        primary = rec.output["lock"] if script_type == "lock" else rec.output["type"]
        args_bytes = bytes.fromhex(primary["args"][2:])
        return args_bytes + struct.pack(
            ">QIIB", rec.block_number, rec.tx_index, rec.io_index, io_rank
        )
    return (rec.block_number, rec.tx_index, io_rank, rec.io_index)


def oracle_query_transactions(
    oracle: ChainOracleState,
    search_key: Dict[str, Any],
    backend: str = "indexer",
    order: str = "asc",
) -> List[Dict[str, Any]]:
    """Independently evaluate `get_transactions(search_key, order)` against `ChainOracleState`."""
    assert order in ("asc", "desc"), f"Unsupported order: {order!r}"
    assert backend in VALID_BACKENDS, f"Unsupported backend: {backend!r}"
    grouped = bool(search_key.get("group_by_transaction", False))
    script_type = search_key["script_type"]
    matched = [
        rec for rec in oracle.tx_history if _tx_record_matches(rec, search_key, backend)
    ]
    matched.sort(
        key=lambda rec: _tx_record_sort_key(rec, script_type, backend),
        reverse=(order == "desc"),
    )
    if not grouped:
        return [
            {
                "tx_hash": rec.tx_hash,
                "block_number": hex(rec.block_number),
                "tx_index": hex(rec.tx_index),
                "io_index": hex(rec.io_index),
                "io_type": rec.io_type,
            }
            for rec in matched
        ]
    grouped_map: Dict[Tuple[str, int, int], List[List[str]]] = {}
    for rec in matched:
        key = (rec.tx_hash, rec.block_number, rec.tx_index)
        grouped_map.setdefault(key, []).append([rec.io_type, hex(rec.io_index)])
    items = [
        {
            "tx_hash": tx_hash,
            "block_number": hex(block_num),
            "tx_index": hex(tx_idx),
            "cells": cells,
        }
        for (tx_hash, block_num, tx_idx), cells in grouped_map.items()
    ]
    if backend == "rich_indexer" or search_key.get("script_search_mode") == "exact":
        items.sort(
            key=lambda item: (
                int(item["block_number"], 16),
                int(item["tx_index"], 16),
            ),
            reverse=(order == "desc"),
        )
    return items


# ---------------------------------------------------------------------------
# 3. Standalone Core Assertion Helpers (INV-IDX-01 .. INV-IDX-06)
# ---------------------------------------------------------------------------


def _normalize_uint(value: Any, label: str) -> int:
    assert not isinstance(value, bool), f"{label} must not be bool"
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str):
        return assert_wire_hex_uint(value, label, 64)
    raise AssertionError(
        f"{label}: expected non-negative int or hex str, got {value!r}"
    )


def assert_indexer_tip_synced(
    rpc: Any, expected_number: Any, expected_hash: str
) -> Dict[str, Any]:
    """Verify `get_indexer_tip` matches `(expected_number, expected_hash)` and chain tip."""
    exp_num = _normalize_uint(expected_number, "expected_number")
    exp_hash = assert_wire_h256(
        expected_hash.lower() if isinstance(expected_hash, str) else expected_hash,
        "expected_hash",
    )
    tip = assert_indexer_tip_schema(rpc.get_indexer_tip(), allow_null=False)
    assert tip is not None
    actual_num = int(tip["block_number"], 16)
    assert (
        actual_num == exp_num
    ), f"INV-IDX-01 tip number mismatch: indexer={actual_num} != expected={exp_num}"
    assert (
        tip["block_hash"] == exp_hash
    ), f"INV-IDX-01 tip hash mismatch: indexer={tip['block_hash']} != expected={exp_hash}"
    chain_hash = rpc.get_block_hash(hex(exp_num))
    assert (
        chain_hash == exp_hash
    ), f"INV-IDX-01 get_block_hash({hex(exp_num)})={chain_hash!r} != {exp_hash!r}"
    return tip


def _index_cells_by_out_point(
    cells: Any, with_data: bool, label: str
) -> Dict[OutPointKey, Dict[str, Any]]:
    assert isinstance(
        cells, (list, tuple)
    ), f"{label}: expected list/tuple of cells, got {type(cells).__name__}"
    by_op: Dict[OutPointKey, Dict[str, Any]] = {}
    for cell in cells:
        validated = assert_indexer_cell_schema(cell, with_data=with_data)
        out_point = validated["out_point"]
        key: OutPointKey = (out_point["tx_hash"], int(out_point["index"], 16))
        assert key not in by_op, f"{label}: duplicate out_point {key} in cells"
        by_op[key] = validated
    return by_op


def assert_cells_match_oracle(
    rpc_cells: Sequence[Dict[str, Any]],
    expected_cells: Sequence[Dict[str, Any]],
    with_data: bool = True,
    ordered: bool = False,
) -> None:
    """Assert `rpc_cells` matches `expected_cells` field-for-field with zero dups/omissions."""
    actual_map = _index_cells_by_out_point(rpc_cells, with_data, "rpc_cells")
    expected_map = _index_cells_by_out_point(
        expected_cells, with_data, "expected_cells"
    )
    assert set(actual_map.keys()) == set(expected_map.keys()), (
        f"INV-IDX-02 out_point set mismatch: "
        f"extra={_sorted_repr(set(actual_map) - set(expected_map))}, "
        f"missing={_sorted_repr(set(expected_map) - set(actual_map))}"
    )
    for op_key, expected_cell in expected_map.items():
        actual_cell = actual_map[op_key]
        assert actual_cell == expected_cell, (
            f"INV-IDX-02 cell mismatch at {op_key}: "
            f"actual={actual_cell!r} != expected={expected_cell!r}"
        )
    if ordered:
        actual_order = [cell["out_point"] for cell in rpc_cells]
        expected_order = [cell["out_point"] for cell in expected_cells]
        assert actual_order == expected_order, (
            f"INV-IDX-02 cell ordering mismatch: "
            f"actual={actual_order!r} != expected={expected_order!r}"
        )


def assert_capacity_equals_sum(
    cells: Sequence[Dict[str, Any]],
    capacity_resp: Any,
    allow_null_on_empty: bool = False,
    require_null_on_empty: bool = False,
) -> int:
    """Assert `get_cells_capacity` equals exact Shannon sum of `cells` (handling `FIND-IDX-01`)."""
    assert isinstance(
        cells, (list, tuple)
    ), f"cells must be list/tuple, got {type(cells).__name__}"
    total = 0
    for idx, cell in enumerate(cells):
        assert isinstance(cell, dict) and isinstance(
            cell.get("output"), dict
        ), f"cells[{idx}] missing valid output dict: {cell!r}"
        total += assert_wire_hex_uint(
            cell["output"].get("capacity"), f"cells[{idx}].output.capacity", 64
        )

    if not cells:
        if require_null_on_empty:
            assert capacity_resp is None, (
                "INV-IDX-02: synced RichIndexer empty match must return null "
                f"(FIND-IDX-01), got {capacity_resp!r}"
            )
            return 0
        if capacity_resp is None:
            assert allow_null_on_empty, (
                "INV-IDX-02: got null capacity on empty cells; set "
                "allow_null_on_empty=True only for RichIndexer (FIND-IDX-01)"
            )
            return 0
        validated = assert_cells_capacity_schema(capacity_resp, allow_null=False)
        assert validated is not None
        actual = int(validated["capacity"], 16)
        assert (
            actual == 0
        ), f"INV-IDX-02: expected 0x0 capacity for empty cells, got {actual}"
        return 0

    validated = assert_cells_capacity_schema(capacity_resp, allow_null=False)
    assert validated is not None
    actual = int(validated["capacity"], 16)
    assert (
        actual == total
    ), f"INV-IDX-02 capacity sum mismatch: rpc={actual} != sum(cells)={total}"
    return total


def _extract_page_objects(
    resp: Any, expected_rich_len: Optional[int], backend: str, label: str
) -> Tuple[List[Any], Optional[str]]:
    if isinstance(resp, dict):
        obj = _assert_exact_dict_keys(resp, PAGINATION_KEYS, label)
        assert isinstance(
            obj["objects"], list
        ), f"{label}.objects must be list, got {type(obj['objects']).__name__}"
        assert_wire_cursor(
            obj["last_cursor"],
            f"{label}.last_cursor",
            backend=backend,
            expected_rich_len=expected_rich_len,
        )
        return obj["objects"], obj["last_cursor"]
    assert isinstance(
        resp, (list, tuple)
    ), f"{label}: expected pagination dict or list, got {type(resp).__name__}"
    return list(resp), None


def _flatten_tx_multiset(entries: Sequence[Dict[str, Any]], grouped: bool) -> Counter:
    counts: Counter = Counter()
    for entry in entries:
        validated = assert_tx_entry_schema(entry, grouped=grouped)
        if not grouped:
            counts[
                (
                    validated["tx_hash"],
                    int(validated["block_number"], 16),
                    int(validated["tx_index"], 16),
                    validated["io_type"],
                    int(validated["io_index"], 16),
                )
            ] += 1
        else:
            for io_type, io_idx in validated["cells"]:
                counts[
                    (
                        validated["tx_hash"],
                        int(validated["block_number"], 16),
                        int(validated["tx_index"], 16),
                        io_type,
                        int(io_idx, 16),
                    )
                ] += 1
    return counts


def _validate_allowed_divergences(allowed_divergences: Sequence[str]) -> Set[str]:
    allowed = set(allowed_divergences)
    unknown = allowed - KNOWN_FIND_DIVERGENCES
    assert not unknown, f"Unknown FIND-IDX divergence codes: {_sorted_repr(unknown)}"
    return allowed


def _assert_parity_capacity(
    rocksdb_resp: Any, rich_resp: Any, allowed: Set[str]
) -> None:
    if rocksdb_resp is None and rich_resp is None:
        return
    if rocksdb_resp is not None and rich_resp is None:
        r_cap = assert_cells_capacity_schema(rocksdb_resp, allow_null=False)
        assert r_cap is not None
        assert r_cap["capacity"] == "0x0" and "FIND-IDX-01" in allowed, (
            "INV-IDX-05 parity mismatch: RocksDB returned "
            f"{r_cap!r} while RichIndexer returned None "
            "(declare 'FIND-IDX-01' explicitly for empty-match divergence)"
        )
        return
    r_cap = assert_cells_capacity_schema(rocksdb_resp, allow_null=False)
    rich_cap = assert_cells_capacity_schema(rich_resp, allow_null=False)
    assert (
        r_cap == rich_cap
    ), f"INV-IDX-05 capacity mismatch: indexer={r_cap!r} != rich_indexer={rich_cap!r}"


def _assert_parity_cells(
    rocksdb_resp: Any,
    rich_resp: Any,
    mode: str,
    allowed: Set[str],
) -> None:
    with_data = mode != "cells_no_data"
    if isinstance(rocksdb_resp, dict):
        assert_cells_page_schema(rocksdb_resp, with_data=with_data, backend="indexer")
    if isinstance(rich_resp, dict):
        assert_cells_page_schema(rich_resp, with_data=with_data, backend="rich_indexer")
    r_objs, r_cur = _extract_page_objects(
        rocksdb_resp, None, "indexer", "indexer.cells"
    )
    rich_objs, rich_cur = _extract_page_objects(
        rich_resp, 8, "rich_indexer", "rich_indexer.cells"
    )
    assert_cells_match_oracle(r_objs, rich_objs, with_data=with_data)
    if mode == "cells_ordered" and "FIND-IDX-14" not in allowed:
        assert r_objs == rich_objs, (
            "INV-IDX-05 cell ordering differs between backends "
            "(declare 'FIND-IDX-14' if multi-args prefix ordering divergence is expected)"
        )
    if r_cur is not None and rich_cur is not None and not r_objs:
        assert (
            r_cur == "0x" and rich_cur == "0x"
        ), f"Empty get_cells last_cursor mismatch: indexer={r_cur!r}, rich={rich_cur!r}"


def _assert_parity_transactions(
    rocksdb_resp: Any,
    rich_resp: Any,
    grouped: bool,
    allowed: Set[str],
) -> None:
    expected_rich_len = 8 if grouped else 12
    if isinstance(rocksdb_resp, dict):
        assert_transactions_page_schema(
            rocksdb_resp, grouped=grouped, backend="indexer"
        )
    if isinstance(rich_resp, dict):
        assert_transactions_page_schema(
            rich_resp, grouped=grouped, backend="rich_indexer"
        )
    r_objs, r_cur = _extract_page_objects(
        rocksdb_resp, None, "indexer", "indexer.transactions"
    )
    rich_objs, rich_cur = _extract_page_objects(
        rich_resp, expected_rich_len, "rich_indexer", "rich_indexer.transactions"
    )
    r_multiset = _flatten_tx_multiset(r_objs, grouped=grouped)
    rich_multiset = _flatten_tx_multiset(rich_objs, grouped=grouped)
    if grouped:
        r_hashes = [item["tx_hash"] for item in r_objs]
        assert len(r_hashes) == len(
            set(r_hashes)
        ), f"INV-IDX-05 indexer grouped=true duplicate tx_hash: {r_hashes!r}"
        rich_hashes = [item["tx_hash"] for item in rich_objs]
        assert len(rich_hashes) == len(
            set(rich_hashes)
        ), f"INV-IDX-05 rich_indexer grouped=true duplicate tx_hash: {rich_hashes!r}"
    assert r_multiset == rich_multiset, (
        f"INV-IDX-05 transactions multiset mismatch: "
        f"indexer_only={r_multiset - rich_multiset}, "
        f"rich_only={rich_multiset - r_multiset}"
    )
    if r_cur is not None and rich_cur is not None and not r_objs:
        if r_cur != "0x":
            assert grouped and "FIND-IDX-02" in allowed, (
                f"RocksDB empty transactions returned non-empty cursor {r_cur!r} "
                "(declare 'FIND-IDX-02' explicitly if testing filtered grouped empty bug)"
            )
        zero_rich = "0x" + ("00" * expected_rich_len)
        if rich_cur != r_cur:
            assert rich_cur == zero_rich and "FIND-IDX-06" in allowed, (
                f"Empty tx cursor divergence: indexer={r_cur!r}, rich={rich_cur!r} "
                "(declare 'FIND-IDX-06' explicitly)"
            )


def assert_dual_backend_parity(
    rocksdb_resp: Any,
    rich_resp: Any,
    *,
    mode: str = "cells",
    allowed_divergences: Sequence[str] = (),
) -> None:
    """Compare RocksDB Indexer and RichIndexer responses with explicit `FIND-IDX-*` rules."""
    allowed = _validate_allowed_divergences(allowed_divergences)
    if mode == "tip":
        r_tip = assert_indexer_tip_schema(rocksdb_resp, allow_null=True)
        rich_tip = assert_indexer_tip_schema(rich_resp, allow_null=True)
        assert r_tip == rich_tip, f"INV-IDX-05 tip mismatch: {r_tip!r} != {rich_tip!r}"
        return
    if mode in ("cells", "cells_no_data", "cells_ordered"):
        _assert_parity_cells(rocksdb_resp, rich_resp, mode, allowed)
        return
    if mode == "capacity":
        _assert_parity_capacity(rocksdb_resp, rich_resp, allowed)
        return
    if mode in ("transactions", "transactions_grouped"):
        _assert_parity_transactions(
            rocksdb_resp, rich_resp, mode == "transactions_grouped", allowed
        )
        return
    raise AssertionError(f"Unsupported dual-backend parity mode: {mode!r}")


def _default_item_key(item: Any) -> Any:
    assert isinstance(item, dict), f"Pagination item must be dict, got {item!r}"
    if "out_point" in item:
        out_point = assert_out_point_schema(item["out_point"], "item.out_point")
        return (out_point["tx_hash"], int(out_point["index"], 16))
    if "io_type" in item:
        validated = assert_tx_entry_schema(item, grouped=False)
        return (
            validated["tx_hash"],
            int(validated["block_number"], 16),
            int(validated["tx_index"], 16),
            validated["io_type"],
            int(validated["io_index"], 16),
        )
    if "cells" in item:
        validated = assert_tx_entry_schema(item, grouped=True)
        return validated["tx_hash"]
    raise AssertionError(f"Cannot infer pagination identity key for item: {item!r}")


def _collect_pages_guarded(
    fetch_page_fn: Callable[[Optional[str]], Dict[str, Any]],
    max_pages: int,
    opts: PaginationCheckOptions,
) -> List[Any]:
    collected: List[Any] = []
    seen_cursors: Set[str] = set()
    after: Optional[str] = None
    saw_short_page = False
    expected_rich_len: Optional[int] = None
    if opts.backend == "rich_indexer":
        if opts.method == "get_cells":
            expected_rich_len = 8
        elif opts.method == "get_transactions":
            expected_rich_len = 8 if opts.grouped else 12

    for page_num in range(1, max_pages + 1):
        page = _assert_exact_dict_keys(
            fetch_page_fn(after), PAGINATION_KEYS, f"pagination page #{page_num}"
        )
        objects = page["objects"]
        cursor = page["last_cursor"]
        assert isinstance(objects, list), f"page #{page_num}.objects must be list"
        if opts.limit is not None:
            assert len(objects) <= opts.limit, (
                f"INV-IDX-06 page #{page_num} exceeded limit: "
                f"len={len(objects)} > limit={opts.limit}"
            )
        assert_wire_cursor(
            cursor,
            f"page #{page_num}.last_cursor",
            backend=opts.backend,
            expected_rich_len=expected_rich_len,
        )
        if not objects:
            return collected
        assert not saw_short_page, (
            f"INV-IDX-06 page #{page_num} returned {len(objects)} items "
            f"after a previous short page (< limit={opts.limit})"
        )
        assert cursor != "0x", f"Non-empty page #{page_num} returned empty cursor '0x'"
        assert cursor not in seen_cursors, (
            f"INV-IDX-06 cursor loop detected at page #{page_num}: "
            f"repeated cursor {cursor!r}"
        )
        if opts.limit is not None and len(objects) < opts.limit:
            saw_short_page = True
        seen_cursors.add(cursor)
        collected.extend(objects)
        after = cursor
    raise AssertionError(
        f"INV-IDX-06 pagination exceeded max_pages={max_pages} without termination"
    )


def _index_items_unique(
    items: Sequence[Any], identity: Callable[[Any], Any], label: str
) -> Dict[Any, Any]:
    assert isinstance(
        items, (list, tuple)
    ), f"{label}: expected list/tuple, got {type(items).__name__}"
    indexed: Dict[Any, Any] = {}
    for item in items:
        key = identity(item)
        assert key not in indexed, f"{label}: duplicate item {key!r}"
        indexed[key] = item
    return indexed


def _assert_grouped_tx_equal(act_val: Dict[str, Any], exp_val: Dict[str, Any]) -> None:
    assert (
        act_val["tx_hash"] == exp_val["tx_hash"]
        and act_val["block_number"] == exp_val["block_number"]
        and act_val["tx_index"] == exp_val["tx_index"]
        and Counter(tuple(cell) for cell in act_val["cells"])
        == Counter(tuple(cell) for cell in exp_val["cells"])
    ), f"Grouped tx mismatch: {act_val!r} != {exp_val!r}"


def assert_pagination_complete(
    fetch_page_fn: Callable[[Optional[str]], Dict[str, Any]],
    expected_items: Sequence[Any],
    *,
    max_pages: int = 200,
    key_fn: Optional[Callable[[Any], Any]] = None,
    page_options: Optional[PaginationCheckOptions] = None,
) -> List[Any]:
    """Paginate with anti-loop guardrails and assert order & zero dups/omissions."""
    assert max_pages >= 1, f"max_pages must be >= 1, got {max_pages}"
    opts = page_options or PaginationCheckOptions()
    identity = key_fn or _default_item_key
    collected = _collect_pages_guarded(fetch_page_fn, max_pages, opts)
    actual_by_key = _index_items_unique(
        collected, identity, "INV-IDX-06 duplicate item across pages"
    )
    expected_by_key = _index_items_unique(
        expected_items, identity, "Duplicate key in expected_items"
    )
    assert set(actual_by_key.keys()) == set(expected_by_key.keys()), (
        f"INV-IDX-06 pagination completeness mismatch: "
        f"extra={_sorted_repr(set(actual_by_key) - set(expected_by_key))}, "
        f"missing={_sorted_repr(set(expected_by_key) - set(actual_by_key))}"
    )
    if opts.ordered:
        actual_keys = [identity(item) for item in collected]
        expected_keys = [identity(item) for item in expected_items]
        assert actual_keys == expected_keys, (
            f"INV-IDX-06 pagination sequence order mismatch: "
            f"actual={actual_keys!r} != expected={expected_keys!r}"
        )
    for key, exp_val in expected_by_key.items():
        act_val = actual_by_key[key]
        if isinstance(act_val, dict) and "cells" in act_val and "cells" in exp_val:
            _assert_grouped_tx_equal(act_val, exp_val)
        else:
            assert (
                act_val == exp_val
            ), f"Paginated item mismatch at {key!r}: {act_val!r} != {exp_val!r}"
    return collected


# ---------------------------------------------------------------------------
# 4. Domain 3 Multi-View Reconciler Class (INV-IDX-01 .. INV-IDX-07)
# ---------------------------------------------------------------------------


class IndexerAsserter:
    """Domain 3 multi-view reconciler verifying `INV-IDX-01` .. `INV-IDX-07`."""

    def __init__(self, rpc_client: Any, backend: str = "indexer") -> None:
        assert (
            isinstance(backend, str) and backend in VALID_BACKENDS
        ), f"Unsupported backend: {backend!r}"
        self.rpc = rpc_client
        self.backend = backend

    def build_chain_oracle(
        self, max_height: Optional[int] = None, include_tx_pool: bool = False
    ) -> ChainOracleState:
        """Scan blocks `0..=tip` via Chain RPC only (zero circular self-proof)."""
        return scan_chain_oracle(
            self.rpc, max_height=max_height, include_tx_pool=include_tx_pool
        )

    def collect_all_pages_with_cursor(
        self, method: str, spec: IndexerQuerySpec, max_pages: int = 200
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Paginate `get_cells`/`get_transactions` and return `(items, terminal_cursor)`."""
        assert method in (
            "get_cells",
            "get_transactions",
        ), f"Invalid method: {method!r}"
        with_data = spec.search_key.get("with_data", True) is not False
        grouped = bool(spec.search_key.get("group_by_transaction", False))

        collected: List[Dict[str, Any]] = []
        seen_cursors: Set[str] = set()
        after: Optional[str] = None
        saw_short_page = False
        for page_num in range(1, max_pages + 1):
            raw_page = getattr(self.rpc, method)(
                spec.search_key, spec.order, hex(spec.limit), after
            )
            page = (
                assert_cells_page_schema(
                    raw_page, with_data=with_data, backend=self.backend
                )
                if method == "get_cells"
                else assert_transactions_page_schema(
                    raw_page, grouped=grouped, backend=self.backend
                )
            )
            objs = page["objects"]
            assert len(objs) <= spec.limit, (
                f"{method} page #{page_num} exceeded limit: "
                f"len={len(objs)} > limit={spec.limit}"
            )
            cursor = page["last_cursor"]
            if not objs:
                return collected, cursor
            assert not saw_short_page, (
                f"{method} page #{page_num} returned {len(objs)} items "
                f"after a previous short page (< limit={spec.limit})"
            )
            assert (
                cursor not in seen_cursors
            ), f"{method} cursor loop at page #{page_num}: {cursor!r}"
            if len(objs) < spec.limit:
                saw_short_page = True
            seen_cursors.add(cursor)
            collected.extend(objs)
            after = cursor
        raise AssertionError(f"{method} pagination exceeded max_pages={max_pages}")

    def collect_all_pages(
        self, method: str, spec: IndexerQuerySpec, max_pages: int = 200
    ) -> List[Dict[str, Any]]:
        """Paginate `get_cells` or `get_transactions` with anti-loop cursor checks."""
        collected, _ = self.collect_all_pages_with_cursor(
            method, spec, max_pages=max_pages
        )
        return collected

    def assert_inv_idx_01_tip(self) -> Dict[str, Any]:
        """Verify `INV-IDX-01`: `get_indexer_tip == get_tip_header == get_block_hash`."""
        header = self.rpc.get_tip_header()
        assert isinstance(header, dict), f"get_tip_header returned non-dict: {header!r}"
        exp_num = assert_wire_hex_uint(header.get("number"), "tip_header.number", 64)
        exp_hash = assert_wire_h256(header.get("hash"), "tip_header.hash")
        return assert_indexer_tip_synced(self.rpc, exp_num, exp_hash)

    def assert_inv_idx_02_cells_and_capacity(
        self,
        oracle: ChainOracleState,
        spec: IndexerQuerySpec,
        apply_pool_overlay: bool = False,
    ) -> List[Dict[str, Any]]:
        """Verify `INV-IDX-02`: `get_cells` & `get_cells_capacity` vs Chain Oracle."""
        with_data = spec.search_key.get("with_data", True)
        if with_data is None:
            with_data = True
        expected_cells = oracle_query_cells(
            oracle,
            spec.search_key,
            apply_pool_overlay=apply_pool_overlay,
            order=spec.order,
            backend=self.backend,
        )
        rpc_cells = self.collect_all_pages("get_cells", spec)
        assert_cells_match_oracle(
            rpc_cells, expected_cells, with_data=with_data, ordered=True
        )

        cap_resp = self.rpc.get_cells_capacity(spec.search_key)
        is_rich = self.backend == "rich_indexer"
        assert_capacity_equals_sum(
            expected_cells,
            cap_resp,
            allow_null_on_empty=is_rich,
            require_null_on_empty=is_rich,
        )
        if cap_resp is not None:
            assert int(cap_resp["block_number"], 16) == oracle.tip_number
            assert cap_resp["block_hash"] == oracle.tip_hash
        return rpc_cells

    def assert_inv_idx_03_transactions(
        self,
        oracle: ChainOracleState,
        spec: IndexerQuerySpec,
        check_ungrouped: bool = True,
    ) -> List[Dict[str, Any]]:
        """Verify `INV-IDX-03`: grouped & ungrouped `get_transactions` vs block history."""
        is_exact = spec.search_key.get("script_search_mode") == "exact"
        grouped_key = {**spec.search_key, "group_by_transaction": True}
        grouped_spec = IndexerQuerySpec(
            grouped_key, spec.order, spec.limit, self.backend
        )
        grouped_rpc = self.collect_all_pages("get_transactions", grouped_spec)
        grouped_exp = oracle_query_transactions(
            oracle, grouped_key, backend=self.backend, order=spec.order
        )
        assert _flatten_tx_multiset(grouped_rpc, True) == _flatten_tx_multiset(
            grouped_exp, True
        ), "INV-IDX-03 grouped transactions mismatch vs chain oracle"
        grouped_hashes = [item["tx_hash"] for item in grouped_rpc]
        assert len(grouped_hashes) == len(
            set(grouped_hashes)
        ), "INV-IDX-03 grouped=true returned duplicate tx_hash"
        if is_exact or self.backend == "rich_indexer":
            assert grouped_hashes == [
                item["tx_hash"] for item in grouped_exp
            ], f"INV-IDX-03 grouped tx order mismatch ({spec.order})"

        if check_ungrouped:
            ungrouped_key = {**spec.search_key, "group_by_transaction": False}
            ungrouped_spec = IndexerQuerySpec(
                ungrouped_key, spec.order, spec.limit, self.backend
            )
            ungrouped_rpc = self.collect_all_pages("get_transactions", ungrouped_spec)
            assert _flatten_tx_multiset(ungrouped_rpc, False) == _flatten_tx_multiset(
                grouped_exp, True
            ), "INV-IDX-03 ungrouped transactions mismatch vs chain oracle"
            if is_exact:
                tx_positions = [
                    (int(item["block_number"], 16), int(item["tx_index"], 16))
                    for item in ungrouped_rpc
                ]
                assert tx_positions == sorted(
                    tx_positions, reverse=(spec.order == "desc")
                ), f"INV-IDX-03 ungrouped tx order invalid for {spec.order}"
        return grouped_rpc

    def assert_inv_idx_04_live_cell_cross_check(
        self, cells: Sequence[Dict[str, Any]], include_tx_pool: bool = False
    ) -> None:
        """Verify `INV-IDX-04`: every indexed cell is `"live"` in `get_live_cell`."""
        assert isinstance(
            cells, (list, tuple)
        ), f"INV-IDX-04 cells must be list/tuple, got {type(cells).__name__}: {cells!r}"
        for idx, cell in enumerate(cells):
            assert isinstance(
                cell, dict
            ), f"INV-IDX-04 cells[{idx}] must be dict, got {type(cell).__name__}: {cell!r}"
            validated = assert_indexer_cell_schema(
                cell, with_data=cell.get("output_data") is not None
            )
            out_point = validated["out_point"]
            live = self.rpc.get_live_cell_with_include_tx_pool(
                out_point["index"], out_point["tx_hash"], True, include_tx_pool
            )
            assert isinstance(live, dict), f"get_live_cell returned non-dict: {live!r}"
            assert (
                live.get("status") == "live"
            ), f"INV-IDX-04 indexed cell {out_point} is not live: {live!r}"
            live_cell = live.get("cell")
            assert isinstance(live_cell, dict), f"Missing cell body in {live!r}"
            assert (
                live_cell.get("output") == validated["output"]
            ), f"INV-IDX-04 output mismatch for {out_point}"
            if validated["output_data"] is not None:
                data_obj = live_cell.get("data")
                assert (
                    isinstance(data_obj, dict)
                    and data_obj.get("content") == validated["output_data"]
                ), f"INV-IDX-04 data mismatch for {out_point}"

    def _assert_capacity_anchor(
        self,
        cells: Sequence[Dict[str, Any]],
        cap_resp: Any,
        tip: Optional[Dict[str, Any]],
        is_rich: bool,
    ) -> None:
        assert_capacity_equals_sum(
            cells,
            cap_resp,
            allow_null_on_empty=(is_rich or tip is None),
            require_null_on_empty=(is_rich and tip is not None),
        )
        if cap_resp is not None and tip is not None:
            assert (
                cap_resp["block_number"] == tip["block_number"]
                and cap_resp["block_hash"] == tip["block_hash"]
            ), f"INV-IDX-05 capacity anchor {cap_resp!r} != tip {tip!r}"

    def _assert_inv_idx_05_transactions(
        self,
        pair: Tuple["IndexerAsserter", "IndexerAsserter"],
        spec: IndexerQuerySpec,
        allowed_divergences: Sequence[str],
        tips_are_null: bool = False,
    ) -> None:
        indexer_a, rich_a = pair
        grouped_spec = IndexerQuerySpec(
            {**spec.search_key, "group_by_transaction": True},
            spec.order,
            spec.limit,
            "indexer",
        )
        txs_idx, tx_cur_idx = indexer_a.collect_all_pages_with_cursor(
            "get_transactions", grouped_spec
        )
        txs_rich, tx_cur_rich = rich_a.collect_all_pages_with_cursor(
            "get_transactions", grouped_spec
        )
        if tips_are_null:
            assert (
                not txs_idx and not txs_rich
            ), "INV-IDX-05 unindexed null tips must yield empty transactions"
        if not txs_idx and not txs_rich:
            assert_dual_backend_parity(
                {"objects": [], "last_cursor": tx_cur_idx},
                {"objects": [], "last_cursor": tx_cur_rich},
                mode="transactions_grouped",
                allowed_divergences=allowed_divergences,
            )
            return
        assert_dual_backend_parity(
            txs_idx,
            txs_rich,
            mode="transactions_grouped",
            allowed_divergences=allowed_divergences,
        )
        if tx_cur_idx != "0x":
            assert (
                "FIND-IDX-02" in allowed_divergences
            ), f"RocksDB terminal empty tx page returned non-empty cursor {tx_cur_idx!r}"
        zero_rich = "0x" + ("00" * 8)
        assert tx_cur_rich in (
            "0x",
            zero_rich,
        ), f"RichIndexer terminal empty grouped tx page returned invalid cursor {tx_cur_rich!r}"
        if spec.search_key.get("script_search_mode") == "exact":
            assert [t["tx_hash"] for t in txs_idx] == [
                t["tx_hash"] for t in txs_rich
            ], "INV-IDX-05 exact grouped tx order mismatch"

    def _assert_inv_idx_05_cells_and_capacity(
        self,
        indexer_a: "IndexerAsserter",
        rich_a: "IndexerAsserter",
        spec: IndexerQuerySpec,
        allowed_divergences: Sequence[str],
    ) -> bool:
        tips = (indexer_a.rpc.get_indexer_tip(), rich_a.rpc.get_indexer_tip())
        assert_dual_backend_parity(tips[0], tips[1], mode="tip")

        cells_idx, cur_idx = indexer_a.collect_all_pages_with_cursor("get_cells", spec)
        cells_rich, cur_rich = rich_a.collect_all_pages_with_cursor("get_cells", spec)
        with_data = spec.search_key.get("with_data", True)
        is_exact = spec.search_key.get("script_search_mode") == "exact"
        cell_mode = (
            "cells_no_data"
            if with_data is False
            else ("cells_ordered" if is_exact else "cells")
        )
        assert_dual_backend_parity(
            cells_idx,
            cells_rich,
            mode=cell_mode,
            allowed_divergences=allowed_divergences,
        )
        assert_dual_backend_parity(
            {"objects": [], "last_cursor": cur_idx},
            {"objects": [], "last_cursor": cur_rich},
            mode=cell_mode,
            allowed_divergences=allowed_divergences,
        )
        if is_exact and with_data is False and "FIND-IDX-14" not in allowed_divergences:
            assert (
                cells_idx == cells_rich
            ), "INV-IDX-05 exact with_data=False order mismatch"

        caps = (
            indexer_a.rpc.get_cells_capacity(spec.search_key),
            rich_a.rpc.get_cells_capacity(spec.search_key),
        )
        if tips[0] is None and tips[1] is None:
            assert (
                not cells_idx and not cells_rich
            ), "INV-IDX-05 unindexed null tips must yield empty cells"
            for cap_val in caps:
                assert cap_val is None or (
                    isinstance(cap_val, dict) and cap_val.get("capacity") == "0x0"
                ), f"INV-IDX-05 unindexed null tip must yield null/0x0 capacity: {cap_val!r}"
            return True
        self._assert_capacity_anchor(cells_idx, caps[0], tips[0], is_rich=False)
        self._assert_capacity_anchor(cells_rich, caps[1], tips[1], is_rich=True)
        assert_dual_backend_parity(
            caps[0],
            caps[1],
            mode="capacity",
            allowed_divergences=allowed_divergences,
        )
        return False

    def assert_inv_idx_05_dual_backend_parity(
        self,
        peer_asserter: "IndexerAsserter",
        spec: IndexerQuerySpec,
        allowed_divergences: Sequence[str] = (),
        check_transactions: bool = True,
    ) -> None:
        """Verify `INV-IDX-05`: RocksDB Indexer vs RichIndexer parity at same tip."""
        assert self.backend != peer_asserter.backend, "Expected distinct backends"
        indexer_a, rich_a = (
            (self, peer_asserter)
            if self.backend == "indexer"
            else (peer_asserter, self)
        )
        tips_are_null = self._assert_inv_idx_05_cells_and_capacity(
            indexer_a, rich_a, spec, allowed_divergences
        )
        if check_transactions:
            self._assert_inv_idx_05_transactions(
                (indexer_a, rich_a), spec, allowed_divergences, tips_are_null
            )

    def _assert_pagination_cells_order(
        self,
        spec: IndexerQuerySpec,
        full_by_order: Dict[str, List[Dict[str, Any]]],
        oracle: Optional[ChainOracleState],
    ) -> None:
        full_asc, full_desc = full_by_order["asc"], full_by_order["desc"]
        if oracle is not None:
            with_data = spec.search_key.get("with_data", True) is not False
            for order in ("asc", "desc"):
                exp = oracle_query_cells(
                    oracle, spec.search_key, order=order, backend=self.backend
                )
                assert_cells_match_oracle(
                    full_by_order[order], exp, with_data=with_data, ordered=True
                )
        if spec.search_key.get("script_search_mode") == "exact":
            asc_pos = [
                (
                    int(c["block_number"], 16),
                    int(c["tx_index"], 16),
                    int(c["out_point"]["index"], 16),
                )
                for c in full_asc
            ]
            assert asc_pos == sorted(
                asc_pos
            ), "INV-IDX-06 exact asc cells not ascending"
            assert full_desc == list(
                reversed(full_asc)
            ), "INV-IDX-06 exact get_cells desc order != reversed(asc)"

    def _assert_pagination_txs_order(
        self,
        spec: IndexerQuerySpec,
        full_by_order: Dict[str, List[Dict[str, Any]]],
        oracle: Optional[ChainOracleState],
    ) -> None:
        full_asc, full_desc = full_by_order["asc"], full_by_order["desc"]
        grouped = bool(spec.search_key.get("group_by_transaction", False))
        asc_ms = _flatten_tx_multiset(full_asc, grouped=grouped)
        desc_ms = _flatten_tx_multiset(full_desc, grouped=grouped)
        assert asc_ms == desc_ms, (
            f"INV-IDX-06 get_transactions asc/desc IO multiset mismatch: "
            f"asc_only={asc_ms - desc_ms}, desc_only={desc_ms - asc_ms}"
        )
        if oracle is not None:
            exp_ms = _flatten_tx_multiset(
                oracle_query_transactions(
                    oracle, spec.search_key, backend=self.backend, order="asc"
                ),
                grouped=grouped,
            )
            assert asc_ms == exp_ms, "INV-IDX-06 get_transactions mismatch vs oracle"
        if spec.search_key.get("script_search_mode") != "exact":
            return
        asc_pos = [
            (int(t["block_number"], 16), int(t["tx_index"], 16)) for t in full_asc
        ]
        desc_pos = [
            (int(t["block_number"], 16), int(t["tx_index"], 16)) for t in full_desc
        ]
        assert asc_pos == sorted(asc_pos), "INV-IDX-06 exact asc txs not ascending"
        assert desc_pos == sorted(
            desc_pos, reverse=True
        ), "INV-IDX-06 exact desc txs not descending"
        if grouped:
            assert len(full_desc) == len(
                full_asc
            ), "INV-IDX-06 grouped asc/desc len mismatch"
            for desc_item, asc_item in zip(full_desc, reversed(full_asc)):
                _assert_grouped_tx_equal(desc_item, asc_item)
        elif self.backend == "indexer":
            assert full_desc == list(
                reversed(full_asc)
            ), "INV-IDX-06 indexer ungrouped desc order != reversed(asc)"

    def assert_inv_idx_06_pagination_invariants(
        self,
        method: str,
        spec: IndexerQuerySpec,
        limits: Sequence[int] = (1, 2, 5),
        oracle: Optional[ChainOracleState] = None,
    ) -> None:
        """Verify `INV-IDX-06`: multi-limit `asc`/`desc` pagination, order, & reversal."""
        grouped = method == "get_transactions" and bool(
            spec.search_key.get("group_by_transaction", False)
        )
        full_by_order: Dict[str, List[Dict[str, Any]]] = {}
        for order in ("asc", "desc"):
            full_items = self.collect_all_pages(
                method, IndexerQuerySpec(spec.search_key, order, 1000, self.backend)
            )
            full_by_order[order] = full_items
            for page_limit in limits:
                limit_hex = hex(page_limit)
                assert_pagination_complete(
                    lambda cur, lim=limit_hex, ord_dir=order: getattr(self.rpc, method)(
                        spec.search_key, ord_dir, lim, cur
                    ),
                    full_items,
                    page_options=PaginationCheckOptions(
                        limit=page_limit,
                        backend=self.backend,
                        method=method,
                        grouped=grouped,
                        ordered=True,
                    ),
                )
        if method == "get_cells":
            self._assert_pagination_cells_order(spec, full_by_order, oracle)
        else:
            self._assert_pagination_txs_order(spec, full_by_order, oracle)

    def assert_inv_idx_07_recovery_matches_oracle(
        self,
        specs: Sequence[IndexerQuerySpec],
        expected_tip_number: Optional[int] = None,
    ) -> ChainOracleState:
        """Verify `INV-IDX-07`: post-reorg/restart/reset state matches Chain Oracle."""
        tip = self.assert_inv_idx_01_tip()
        tip_num = int(tip["block_number"], 16)
        if expected_tip_number is not None:
            assert (
                tip_num == expected_tip_number
            ), f"INV-IDX-07 tip mismatch: {tip['block_number']} != {hex(expected_tip_number)}"
        oracle = self.build_chain_oracle(max_height=tip_num)
        assert oracle.tip_number == tip_num and oracle.tip_hash == tip["block_hash"], (
            f"INV-IDX-07 scanned chain tip ({oracle.tip_number}, {oracle.tip_hash}) "
            f"!= confirmed indexer tip ({tip_num}, {tip['block_hash']})"
        )
        for spec in specs:
            cells = self.assert_inv_idx_02_cells_and_capacity(oracle, spec)
            self.assert_inv_idx_04_live_cell_cross_check(cells)
            self.assert_inv_idx_03_transactions(
                oracle, spec, check_ungrouped=(self.backend == "indexer")
            )
        return oracle
