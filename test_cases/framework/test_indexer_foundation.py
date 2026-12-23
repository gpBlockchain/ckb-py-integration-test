"""Foundation unit, adversarial mutation, and real-CKB smoke tests for Domain 3 (3.B.0).

Deliberately carries ZERO `IDX-*` atomic point annotations (reserved for 3.B.1..3.B.7).
Verifies:
1. Offline wire/schema validators, independent Chain Oracle, and negative mutation tests.
2. Real CKB dual-backend (RocksDB Indexer + SQLite RichIndexer) Golden Cell Matrix
   100% mirror reconciliation and 3-mode custom node factory (`indexer`/`rich_indexer`/`none`).
"""

from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from framework.helper.indexer_builder import (
    build_oracle_from_blocks,
    make_script,
)
from framework.helper.tx_pool_builder import SHANNON_PER_CKB
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    assert_capacity_equals_sum,
    assert_cells_capacity_schema,
    assert_cells_match_oracle,
    assert_cells_page_schema,
    assert_dual_backend_parity,
    assert_indexer_cell_schema,
    assert_indexer_tip_schema,
    assert_indexer_tip_synced,
    assert_pagination_complete,
    assert_transactions_page_schema,
    assert_tx_entry_schema,
    assert_wire_cursor,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
    calc_script_raw_len,
    in_half_open,
    match_bytes_mode,
    oracle_query_capacity,
    oracle_query_cells,
    oracle_query_transactions,
)
from framework.light_fixture import assert_jsonrpc_error
from test_cases.indexer_v2.conftest import (
    IndexerGoldenPair,
    IndexerLightNode,
    IndexerNodeSpec,
    create_indexer_golden_pair,
    indexer_light_node,
)

pytestmark = [pytest.mark.foundation, pytest.mark.domain_indexer]

_CODE_A = "0x" + "aa" * 32
_CODE_B = "0x" + "bb" * 32
_TX_H0 = "0x" + "10" * 32
_TX_H1 = "0x" + "11" * 32
_TX_H2 = "0x" + "12" * 32
_BLK_H0 = "0x" + "b0" * 32
_BLK_H1 = "0x" + "b1" * 32


def _make_sample_cell(
    tx_hash: str = _TX_H1,
    index: int = 0,
    capacity: int = 100 * SHANNON_PER_CKB,
    lock_args: str = "0xaabb",
) -> Dict[str, Any]:
    return {
        "output": {
            "capacity": hex(capacity),
            "lock": make_script(_CODE_A, "type", lock_args),
            "type": None,
        },
        "output_data": "0x0102",
        "out_point": {"tx_hash": tx_hash, "index": hex(index)},
        "block_number": "0x1",
        "tx_index": "0x1",
    }


def _make_synthetic_blocks() -> List[Dict[str, Any]]:
    """Build a 2-block chain with genesis outputs, intra-block spend, and type scripts."""
    lock_a = make_script(_CODE_A, "type", "0xaa")
    lock_ab = make_script(_CODE_A, "type", "0xaabb")
    type_1 = make_script(_CODE_B, "type", "0x55aa")
    ckb = SHANNON_PER_CKB
    block0 = {
        "header": {"number": "0x0", "hash": _BLK_H0},
        "transactions": [
            {
                "hash": _TX_H0,
                "inputs": [
                    {
                        "previous_output": {
                            "tx_hash": "0x" + "00" * 32,
                            "index": "0xffffffff",
                        },
                        "since": "0x0",
                    }
                ],
                "outputs": [
                    {"capacity": hex(500 * ckb), "lock": lock_a, "type": type_1},
                    {"capacity": hex(200 * ckb), "lock": lock_ab, "type": None},
                ],
                "outputs_data": ["0x010203", "0x"],
            }
        ],
    }
    block1 = {
        "header": {"number": "0x1", "hash": _BLK_H1},
        "transactions": [
            {
                "hash": "0x" + "cb" * 32,
                "inputs": [
                    {
                        "previous_output": {
                            "tx_hash": "0x" + "00" * 32,
                            "index": "0xffffffff",
                        },
                        "since": "0x0",
                    }
                ],
                "outputs": [{"capacity": hex(100 * ckb), "lock": lock_a, "type": None}],
                "outputs_data": ["0x"],
            },
            {
                "hash": _TX_H1,
                "inputs": [
                    {
                        "previous_output": {"tx_hash": _TX_H0, "index": "0x0"},
                        "since": "0x0",
                    }
                ],
                "outputs": [
                    {"capacity": hex(300 * ckb), "lock": lock_a, "type": type_1},
                    {"capacity": hex(190 * ckb), "lock": lock_ab, "type": None},
                ],
                "outputs_data": ["0xff000102ff", "0x255c5f"],
            },
            {
                "hash": _TX_H2,
                "inputs": [
                    {
                        "previous_output": {"tx_hash": _TX_H1, "index": "0x1"},
                        "since": "0x0",
                    }
                ],
                "outputs": [
                    {"capacity": hex(180 * ckb), "lock": lock_a, "type": None},
                ],
                "outputs_data": ["0x"],
            },
        ],
    }
    return [block0, block1]


# ---------------------------------------------------------------------------
# 1. Offline Unit & Adversarial Negative Mutation Tests (no CKB binary needed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_uint",
    [
        None,
        True,
        123,
        "",
        "0",
        "0x",
        "0x00",
        "0x01",
        "0xAB",
        "0x1\n",
        " 0x1",
        "0x+1",
        "0x1_0",
        "0x10000000000000000",
    ],
)
def test_unit_wire_hex_uint_rejects_malformed(bad_uint: Any) -> None:
    with pytest.raises(AssertionError):
        assert_wire_hex_uint(bad_uint, "test_uint", max_bits=64)


def test_unit_wire_validators_strict_boundaries() -> None:
    assert assert_wire_hex_uint("0x0", "u32", 32) == 0
    assert assert_wire_hex_uint("0xffffffff", "u32", 32) == 0xFFFFFFFF
    with pytest.raises(AssertionError):
        assert_wire_hex_uint("0x100000000", "u32", 32)

    assert assert_wire_hex_bytes("0x", "b") == b""
    assert assert_wire_hex_bytes("0x00ff", "b") == b"\x00\xff"
    for bad_bytes in (None, 0, "0x0", "0xAA", "0x00\n", "00"):
        with pytest.raises(AssertionError):
            assert_wire_hex_bytes(bad_bytes, "b")

    assert assert_wire_h256(_CODE_A, "h") == _CODE_A
    for bad_h256 in (None, "0x" + "A" * 64, "0x" + "a" * 63, _CODE_A + "\n"):
        with pytest.raises(AssertionError):
            assert_wire_h256(bad_h256, "h")

    assert len(assert_wire_cursor("0x" + "01" * 8, "c", "rich_indexer", 8)) == 8
    with pytest.raises(AssertionError):
        assert_wire_cursor("0x" + "01" * 7, "c", "rich_indexer", 8)


def test_unit_schema_validators_raise_assertion_error_not_key_or_type_error() -> None:
    # Missing/extra keys and non-str enums must raise AssertionError uniformly.
    bad_tips = (
        {"block_hash": _BLK_H0},
        {"block_hash": _BLK_H0, "block_number": "0x0", "x": 1},
        "bad",
    )
    for bad_tip in bad_tips:
        with pytest.raises(AssertionError):
            assert_indexer_tip_schema(bad_tip)

    cell = _make_sample_cell()
    assert_indexer_cell_schema(cell, with_data=True)
    with pytest.raises(AssertionError):
        assert_indexer_cell_schema(cell, with_data=False)

    cell_no_data = {**cell, "output_data": None}
    assert_indexer_cell_schema(cell_no_data, with_data=False)
    with pytest.raises(AssertionError):
        assert_indexer_cell_schema(cell_no_data, with_data=True)

    bad_hash_type_cell = deepcopy(cell)
    bad_hash_type_cell["output"]["lock"]["hash_type"] = 123
    with pytest.raises(AssertionError):
        assert_indexer_cell_schema(bad_hash_type_cell, with_data=True)

    bad_tx = {
        "tx_hash": _TX_H1,
        "block_number": "0x1",
        "tx_index": "0x1",
        "io_index": "0x0",
        "io_type": 0,  # non-str enum must raise AssertionError
    }
    with pytest.raises(AssertionError):
        assert_tx_entry_schema(bad_tx, grouped=False)

    bad_grouped = {
        "tx_hash": _TX_H1,
        "block_number": "0x1",
        "tx_index": "0x1",
        "cells": [],
    }
    with pytest.raises(AssertionError):
        assert_tx_entry_schema(bad_grouped, grouped=True)

    assert_cells_page_schema(
        {"objects": [cell], "last_cursor": "0x" + "01" * 8}, True, "rich_indexer"
    )
    assert_transactions_page_schema(
        {"objects": [], "last_cursor": "0x" + "00" * 12}, False, "rich_indexer"
    )
    with pytest.raises(AssertionError):
        assert_cells_capacity_schema({"capacity": "0x0"}, allow_null=False)
    with pytest.raises(AssertionError):
        calc_script_raw_len("not_a_dict")  # type: ignore[arg-type]


def test_unit_independent_chain_oracle_filters_and_intra_block_spend() -> None:
    blocks = _make_synthetic_blocks()
    oracle = build_oracle_from_blocks(blocks, pool_consumed=((_TX_H2, 0),))
    assert oracle.tip_number == 1 and oracle.tip_hash == _BLK_H1
    # (_TX_H0, 0) spent by _TX_H1; (_TX_H1, 1) spent in same block by _TX_H2 -> 4 live cells.
    assert (_TX_H0, 0) not in oracle.live_cells
    assert (_TX_H1, 1) not in oracle.live_cells
    assert len(oracle.live_cells) == 4

    lock_prefix_key = {
        "script": make_script(_CODE_A, "type", "0xaa"),
        "script_type": "lock",
        "script_search_mode": "prefix",
    }
    all_live = oracle_query_cells(oracle, lock_prefix_key, apply_pool_overlay=False)
    assert len(all_live) == 4
    with_overlay = oracle_query_cells(oracle, lock_prefix_key, apply_pool_overlay=True)
    assert len(with_overlay) == 3
    assert (
        oracle_query_capacity(oracle, lock_prefix_key, True)
        == (200 + 100 + 300) * SHANNON_PER_CKB
    )

    # script_len_range: type=None -> 0, type_1 (args=2B) -> 35
    assert calc_script_raw_len(None) == 0
    assert calc_script_raw_len(make_script(_CODE_B, "type", "0x55aa")) == 35
    assert match_bytes_mode(b"\x01\x02\x03", b"\x02", "partial")
    assert in_half_open(10, ["0xa", "0xb"]) and not in_half_open(11, ["0xa", "0xb"])

    typed_only = oracle_query_cells(
        oracle,
        {
            **lock_prefix_key,
            "filter": {
                "script_len_range": ["0x23", "0x24"],
                "output_data": "0x0102",
                "output_data_filter_mode": "partial",
            },
        },
    )
    assert len(typed_only) == 1 and typed_only[0]["out_point"] == {
        "tx_hash": _TX_H1,
        "index": "0x0",
    }

    # FIND-IDX-03: get_transactions filter.script exact (indexer) vs prefix (rich_indexer)
    tx_prefix_filter = {
        **lock_prefix_key,
        "filter": {"script": make_script(_CODE_B, "type", "0x55")},
    }
    assert oracle_query_transactions(oracle, tx_prefix_filter, backend="indexer") == []
    rich_txs = oracle_query_transactions(
        oracle, tx_prefix_filter, backend="rich_indexer"
    )
    assert len(rich_txs) == 3  # _TX_H0 output[0], _TX_H1 input[0], _TX_H1 output[0]


def test_unit_negative_mutations_caught_by_asserters() -> None:
    # 1. Tip sync mutation
    mock_rpc = Mock()
    mock_rpc.get_indexer_tip.return_value = {
        "block_hash": _BLK_H1,
        "block_number": "0x1",
    }
    mock_rpc.get_block_hash.return_value = _BLK_H1
    assert_indexer_tip_synced(mock_rpc, 1, _BLK_H1)
    with pytest.raises(AssertionError):
        assert_indexer_tip_synced(mock_rpc, 2, _BLK_H1)
    with pytest.raises(AssertionError):
        assert_indexer_tip_synced(mock_rpc, 1, _BLK_H0)

    # 2. Cells oracle tamper
    cell_0 = _make_sample_cell(_TX_H1, 0, 100 * SHANNON_PER_CKB)
    cell_1 = _make_sample_cell(_TX_H1, 1, 200 * SHANNON_PER_CKB)
    assert_cells_match_oracle([cell_0, cell_1], [cell_1, cell_0])
    tampered = deepcopy(cell_1)
    tampered["output"]["capacity"] = hex(200 * SHANNON_PER_CKB + 1)
    with pytest.raises(AssertionError):
        assert_cells_match_oracle([cell_0, tampered], [cell_0, cell_1])
    with pytest.raises(AssertionError):
        assert_cells_match_oracle([cell_0, cell_0], [cell_0, cell_1])

    # 3. Capacity sum & FIND-IDX-01 strictness
    cap_ok = {
        "capacity": hex(300 * SHANNON_PER_CKB),
        "block_hash": _BLK_H1,
        "block_number": "0x1",
    }
    assert assert_capacity_equals_sum([cell_0, cell_1], cap_ok) == 300 * SHANNON_PER_CKB
    cap_off_by_one = {**cap_ok, "capacity": hex(300 * SHANNON_PER_CKB + 1)}
    with pytest.raises(AssertionError):
        assert_capacity_equals_sum([cell_0, cell_1], cap_off_by_one)
    with pytest.raises(AssertionError):
        assert_capacity_equals_sum([], None, allow_null_on_empty=False)
    assert assert_capacity_equals_sum([], None, allow_null_on_empty=True) == 0
    with pytest.raises(AssertionError):
        assert_capacity_equals_sum([cell_0], None, allow_null_on_empty=True)

    # 4. Dual-backend parity explicit divergence enforcement
    cap_zero = {"capacity": "0x0", "block_hash": _BLK_H1, "block_number": "0x1"}
    with pytest.raises(AssertionError):
        assert_dual_backend_parity(cap_zero, None, mode="capacity")
    assert_dual_backend_parity(
        cap_zero, None, mode="capacity", allowed_divergences=("FIND-IDX-01",)
    )
    with pytest.raises(AssertionError):
        assert_dual_backend_parity(
            [cell_0, cell_1], [cell_1, cell_0], mode="cells_ordered"
        )
    assert_dual_backend_parity(
        [cell_0, cell_1],
        [cell_1, cell_0],
        mode="cells_ordered",
        allowed_divergences=("FIND-IDX-14",),
    )
    empty_r_tx = {"objects": [], "last_cursor": "0x"}
    empty_rich_tx = {"objects": [], "last_cursor": "0x" + "00" * 12}
    with pytest.raises(AssertionError):
        assert_dual_backend_parity(empty_r_tx, empty_rich_tx, mode="transactions")
    assert_dual_backend_parity(
        empty_r_tx,
        empty_rich_tx,
        mode="transactions",
        allowed_divergences=("FIND-IDX-06",),
    )
    with pytest.raises(AssertionError):
        assert_dual_backend_parity(
            [cell_0], [cell_0], mode="cells", allowed_divergences=("FIND-IDX-99",)
        )


def test_unit_pagination_anti_loop_and_completeness() -> None:
    cell_0 = _make_sample_cell(_TX_H1, 0, 100 * SHANNON_PER_CKB)
    cell_1 = _make_sample_cell(_TX_H1, 1, 200 * SHANNON_PER_CKB)
    cell_2 = _make_sample_cell(_TX_H2, 0, 300 * SHANNON_PER_CKB)

    pages = {
        None: {"objects": [cell_0, cell_1], "last_cursor": "0x01"},
        "0x01": {"objects": [cell_2], "last_cursor": "0x02"},
        "0x02": {"objects": [], "last_cursor": "0x"},
    }
    got = assert_pagination_complete(lambda cur: pages[cur], [cell_0, cell_1, cell_2])
    assert len(got) == 3

    # Simulated FIND-IDX-04 repeated cursor infinite loop -> must fail fast!
    loop_pages = {
        None: {"objects": [cell_0], "last_cursor": "0x01"},
        "0x01": {"objects": [cell_1], "last_cursor": "0x01"},
    }
    with pytest.raises(AssertionError, match="cursor loop"):
        assert_pagination_complete(
            lambda cur: loop_pages[cur], [cell_0, cell_1], max_pages=10
        )

    # Duplicate item across pages -> must fail!
    dup_pages = {
        None: {"objects": [cell_0], "last_cursor": "0x01"},
        "0x01": {"objects": [cell_0], "last_cursor": "0x02"},
        "0x02": {"objects": [], "last_cursor": "0x"},
    }
    with pytest.raises(AssertionError, match="duplicate"):
        assert_pagination_complete(lambda cur: dup_pages[cur], [cell_0, cell_1])

    # Max-pages overflow -> must fail!
    counter = {"n": 0}

    def _never_ending(_cur):
        counter["n"] += 1
        return {"objects": [cell_0], "last_cursor": f"0x{counter['n']:02x}"}

    with pytest.raises(AssertionError, match="exceeded max_pages"):
        assert_pagination_complete(_never_ending, [cell_0], max_pages=3)


def test_unit_node_spec_validation_and_sqlite_isolation() -> None:
    with pytest.raises(ValueError):
        IndexerLightNode(IndexerNodeSpec(backend="invalid_mode"))
    with pytest.raises(ValueError):
        IndexerLightNode(IndexerNodeSpec(enable_via="invalid_way"))

    node_a = IndexerLightNode(
        IndexerNodeSpec(
            backend="rich_indexer",
            name="rich_a",
            index_tx_pool=True,
            request_limit=50,
            timeout_limit=5,
            block_filter='block.header.number.to_uint() >= "0x0".to_uint()',
            cell_filter="output.type == ()",
            init_tip_hash=_BLK_H0,
        )
    )
    node_b = IndexerLightNode(IndexerNodeSpec(backend="rich_indexer", name="rich_b"))
    try:
        cfg_a = node_a._build_indexer_v2_table(  # pylint: disable=protected-access
            node_a.node.ckb_dir
        )
        cfg_b = node_b._build_indexer_v2_table(  # pylint: disable=protected-access
            node_b.node.ckb_dir
        )
        assert cfg_a["index_tx_pool"] is True
        assert cfg_a["request_limit"] == 50
        assert cfg_a["timeout_limit"] == 5
        assert "block_filter" in cfg_a and "cell_filter" in cfg_a
        assert cfg_a["init_tip_hash"] == _BLK_H0
        assert cfg_a["rich_indexer"]["db_type"] == "sqlite"
        assert cfg_b["rich_indexer"]["db_type"] == "sqlite"
        assert cfg_a["rich_indexer"]["store"] != cfg_b["rich_indexer"]["store"]
    finally:
        node_a.stop(clean=True)
        node_b.stop(clean=True)


# ---------------------------------------------------------------------------
# 2. Real CKB Dual-Backend & 3-Mode Light Fixture Smoke Tests
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="foundation_golden_pair")
def fixture_foundation_golden_pair(
    request: pytest.FixtureRequest,
) -> IndexerGoldenPair:
    """Module-scoped synced RocksDB + RichIndexer pair with Golden Cell Matrix."""
    with ExitStack() as stack:
        yield create_indexer_golden_pair(stack, request=request)


def _build_golden_query_specs(pair: IndexerGoldenPair) -> List[IndexerQuerySpec]:
    matrix = pair.matrix
    type_code = matrix.contract.type_hash
    return [
        IndexerQuerySpec(
            {
                "script": make_script(type_code, "type", "0x"),
                "script_type": "lock",
                "script_search_mode": "prefix",
            }
        ),
        IndexerQuerySpec(
            {
                "script": matrix.locks["prefix_2"],
                "script_type": "lock",
                "script_search_mode": "exact",
                "filter": {
                    "script": matrix.types["type_prefix"],
                    "output_data": "0x0102",
                    "output_data_filter_mode": "exact",
                },
            }
        ),
        IndexerQuerySpec(
            {
                "script": matrix.types["type_empty"],
                "script_type": "type",
                "script_search_mode": "prefix",
                "with_data": False,
                "filter": {
                    "output_capacity_range": [
                        hex(200 * SHANNON_PER_CKB),
                        hex(600 * SHANNON_PER_CKB),
                    ],
                },
            }
        ),
        IndexerQuerySpec(
            {
                "script": matrix.locks["history_lock"],
                "script_type": "lock",
                "script_search_mode": "exact",
            }
        ),
        IndexerQuerySpec(
            {
                "script": make_script(type_code, "type", "0x00aa"),
                "script_type": "lock",
                "script_search_mode": "prefix",
            }
        ),
        IndexerQuerySpec(
            {
                "script": make_script(type_code, "type", "0xaa"),
                "script_type": "lock",
                "script_search_mode": "prefix",
                "filter": {
                    "block_range": [
                        hex(matrix.wave_heights["wave1"]),
                        hex(matrix.wave_heights["wave1"] + 1),
                    ]
                },
            }
        ),
        IndexerQuerySpec(
            {
                "script": matrix.locks["alt_data1"],
                "script_type": "lock",
                "script_search_mode": "exact",
            }
        ),
    ]


def test_real_dual_backend_golden_matrix_parity_and_oracle(
    foundation_golden_pair: IndexerGoldenPair,
) -> None:
    pair = foundation_golden_pair
    idx_asserter = IndexerAsserter(pair.indexer_rpc, backend="indexer")
    rich_asserter = IndexerAsserter(pair.rich_rpc, backend="rich_indexer")

    sqlite_path = pair.rich_node.indexer_managed.sqlite_store_path
    assert sqlite_path is not None and Path(sqlite_path).is_file()

    tip_a = idx_asserter.assert_inv_idx_01_tip()
    tip_b = rich_asserter.assert_inv_idx_01_tip()
    assert_dual_backend_parity(tip_a, tip_b, mode="tip")
    assert int(tip_a["block_number"], 16) == pair.tip_number >= 15

    for spec in _build_golden_query_specs(pair):
        cells_idx = idx_asserter.assert_inv_idx_02_cells_and_capacity(pair.oracle, spec)
        rich_spec = IndexerQuerySpec(
            spec.search_key, spec.order, spec.limit, "rich_indexer"
        )
        cells_rich = rich_asserter.assert_inv_idx_02_cells_and_capacity(
            pair.oracle, rich_spec
        )
        mode = "cells_no_data" if spec.search_key.get("with_data") is False else "cells"
        assert_dual_backend_parity(cells_idx, cells_rich, mode=mode)


def test_real_dual_backend_history_pagination_and_divergences(
    foundation_golden_pair: IndexerGoldenPair,
) -> None:
    pair = foundation_golden_pair
    matrix = pair.matrix
    idx_asserter = IndexerAsserter(pair.indexer_rpc, backend="indexer")
    rich_asserter = IndexerAsserter(pair.rich_rpc, backend="rich_indexer")

    # INV-IDX-03, INV-IDX-04, INV-IDX-05 on history_lock (2 spent + 3 live + multi-io)
    hist_spec = IndexerQuerySpec(
        {
            "script": matrix.locks["history_lock"],
            "script_type": "lock",
            "script_search_mode": "exact",
        }
    )
    hist_live = idx_asserter.assert_inv_idx_02_cells_and_capacity(
        pair.oracle, hist_spec
    )
    assert len(hist_live) == 3
    idx_asserter.assert_inv_idx_04_live_cell_cross_check(hist_live)
    rich_asserter.assert_inv_idx_04_live_cell_cross_check(hist_live)
    idx_asserter.assert_inv_idx_03_transactions(
        pair.oracle, hist_spec, check_ungrouped=True
    )
    rich_asserter.assert_inv_idx_03_transactions(
        pair.oracle,
        IndexerQuerySpec(hist_spec.search_key, "asc", 100, "rich_indexer"),
        check_ungrouped=True,
    )
    idx_asserter.assert_inv_idx_05_dual_backend_parity(rich_asserter, hist_spec)

    # INV-IDX-06: multi-limit pagination & asc/desc reversal on page_lock (7 live cells)
    page_spec = IndexerQuerySpec(
        {
            "script": matrix.locks["page_lock"],
            "script_type": "lock",
            "script_search_mode": "exact",
        }
    )
    idx_asserter.assert_inv_idx_06_pagination_invariants(
        "get_cells", page_spec, (1, 2, 3, 10)
    )
    rich_asserter.assert_inv_idx_06_pagination_invariants(
        "get_cells", page_spec, (1, 2, 3, 10)
    )

    # Explicit FIND-IDX-01 on real nodes (zero-match capacity)
    empty_key = {
        "script": make_script("0x" + "99" * 32, "type", "0xdead"),
        "script_type": "lock",
    }
    cap_idx = pair.indexer_rpc.get_cells_capacity(empty_key)
    cap_rich = pair.rich_rpc.get_cells_capacity(empty_key)
    assert cap_idx is not None and cap_idx["capacity"] == "0x0"
    assert cap_rich is None
    with pytest.raises(AssertionError):
        assert_dual_backend_parity(cap_idx, cap_rich, mode="capacity")
    assert_dual_backend_parity(
        cap_idx, cap_rich, mode="capacity", allowed_divergences=("FIND-IDX-01",)
    )

    # Explicit FIND-IDX-14 on real nodes (0xaa02 in W1 vs 0xaa01 in W2)
    order_key = {
        "script": make_script(matrix.contract.type_hash, "type", "0xaa"),
        "script_type": "lock",
        "script_search_mode": "prefix",
    }
    idx_aa = idx_asserter.collect_all_pages("get_cells", IndexerQuerySpec(order_key))
    rich_aa = rich_asserter.collect_all_pages(
        "get_cells", IndexerQuerySpec(order_key, backend="rich_indexer")
    )
    assert_dual_backend_parity(idx_aa, rich_aa, mode="cells")
    with pytest.raises(AssertionError):
        assert_dual_backend_parity(idx_aa, rich_aa, mode="cells_ordered")
    assert_dual_backend_parity(
        idx_aa, rich_aa, mode="cells_ordered", allowed_divergences=("FIND-IDX-14",)
    )


def test_real_three_startup_modes_and_custom_config(
    request: pytest.FixtureRequest,
) -> None:
    # Mode 1: backend="none" -> all 4 indexer RPCs return -32601 Method not found
    with indexer_light_node(
        IndexerNodeSpec(backend="none", name="idx_mode_none", premine_blocks=1),
        request=request,
    ) as none_node:
        rpc = none_node.getClient()
        assert rpc.get_tip_block_number() == 1
        dummy_key = {
            "script": make_script(_CODE_A, "type", "0x"),
            "script_type": "lock",
        }
        for method, params in (
            ("get_indexer_tip", []),
            ("get_cells", [dummy_key, "asc", "0x1"]),
            ("get_transactions", [dummy_key, "asc", "0x1"]),
            ("get_cells_capacity", [dummy_key]),
        ):
            assert_jsonrpc_error(rpc.call_full(method, params), -32601)

    # Mode 2: backend="indexer" via rpc.modules + request_limit=2 + WS & TCP enabled
    with indexer_light_node(
        IndexerNodeSpec(
            backend="indexer",
            name="idx_mode_modules",
            enable_via="modules",
            premine_blocks=2,
            request_limit=2,
            enable_ws=True,
            enable_tcp=True,
        ),
        request=request,
    ) as idx_node:
        rpc = idx_node.getClient()
        assert int(rpc.get_indexer_tip()["block_number"], 16) == 2
        assert idx_node.indexer_managed.ws_port is not None
        assert idx_node.indexer_managed.tcp_port is not None
        dummy_key = {
            "script": make_script(_CODE_A, "type", "0x"),
            "script_type": "lock",
        }
        assert "result" in rpc.call_full("get_cells", [dummy_key, "asc", "0x2"])
        assert_jsonrpc_error(
            rpc.call_full("get_cells", [dummy_key, "asc", "0x3"]), -1200
        )

    # Mode 3: backend="rich_indexer" via rpc.modules + index_tx_pool=True + in-place restart
    with indexer_light_node(
        IndexerNodeSpec(
            backend="rich_indexer",
            name="idx_mode_rich",
            enable_via="modules",
            premine_blocks=2,
            index_tx_pool=True,
        ),
        request=request,
    ) as rich_node:
        rpc = rich_node.getClient()
        tip_before = rpc.get_indexer_tip()
        assert int(tip_before["block_number"], 16) == 2
        sqlite_file = Path(rich_node.indexer_managed.sqlite_store_path)
        assert sqlite_file.is_file()
        rich_node.indexer_managed.restart_in_place()
        assert rpc.get_indexer_tip() == tip_before
