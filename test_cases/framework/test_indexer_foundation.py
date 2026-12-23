# pylint: disable=too-many-lines
"""Foundation unit, adversarial mutation, and real-CKB smoke tests for Domain 3 (3.B.0).

Deliberately carries ZERO `IDX-*` atomic point annotations (reserved for 3.B.1..3.B.7).
Verifies:
1. Offline wire/schema validators, independent Chain Oracle, and negative mutation tests.
2. Real CKB dual-backend (RocksDB Indexer + SQLite RichIndexer) Golden Cell Matrix
   100% mirror reconciliation and 3-mode custom node factory (`indexer`/`rich_indexer`/`none`).
"""

from contextlib import ExitStack
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from framework.helper.indexer_builder import (
    build_oracle_from_blocks,
    make_script,
    scan_chain_oracle,
    seed_all_ff_boundary_cells,
)
from framework.helper.tx_pool_builder import SHANNON_PER_CKB
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    PaginationCheckOptions,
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
from framework.light_fixture import assert_jsonrpc_error, find_free_port
from framework.rpc import RPCClient
from test_cases.indexer_v2.conftest import (
    IndexerGoldenPair,
    IndexerLightNode,
    IndexerNodeSpec,
    create_indexer_golden_pair,
    indexer_light_node,
    wait_for_indexer_tip,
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
        "header": {
            "number": "0x0",
            "hash": _BLK_H0,
            "parent_hash": "0x" + "00" * 32,
        },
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
        "header": {"number": "0x1", "hash": _BLK_H1, "parent_hash": _BLK_H0},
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
    # B2: non-empty page with empty cursor "0x" must fail schema validation
    with pytest.raises(AssertionError):
        assert_cells_page_schema({"objects": [cell], "last_cursor": "0x"}, True)
    valid_tx = {
        "tx_hash": _TX_H1,
        "block_number": "0x1",
        "tx_index": "0x1",
        "io_index": "0x0",
        "io_type": "output",
    }
    with pytest.raises(AssertionError):
        assert_transactions_page_schema(
            {"objects": [valid_tx], "last_cursor": "0x"}, False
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

    # B2: out-of-order pagination, page > limit, and wrong RichIndexer cursor length fail
    swapped_pages = {
        None: {"objects": [cell_1, cell_0], "last_cursor": "0x01"},
        "0x01": {"objects": [cell_2], "last_cursor": "0x02"},
        "0x02": {"objects": [], "last_cursor": "0x"},
    }
    with pytest.raises(AssertionError, match="order mismatch"):
        assert_pagination_complete(
            lambda cur: swapped_pages[cur], [cell_0, cell_1, cell_2]
        )
    with pytest.raises(AssertionError, match="exceeded limit"):
        assert_pagination_complete(
            lambda cur: pages[cur],
            [cell_0, cell_1, cell_2],
            page_options=PaginationCheckOptions(limit=1),
        )
    with pytest.raises(AssertionError, match="expected 8 bytes"):
        assert_pagination_complete(
            lambda cur: pages[cur],
            [cell_0, cell_1, cell_2],
            page_options=PaginationCheckOptions(
                limit=2, backend="rich_indexer", method="get_cells"
            ),
        )

    # R2 B2: short page followed by another non-empty page (e.g. [1, 1, 0] with limit=2) fails
    short_then_more = {
        None: {"objects": [cell_0], "last_cursor": "0x01"},
        "0x01": {"objects": [cell_1], "last_cursor": "0x02"},
        "0x02": {"objects": [], "last_cursor": "0x"},
    }
    with pytest.raises(AssertionError, match="short page"):
        assert_pagination_complete(
            lambda cur: short_then_more[cur],
            [cell_0, cell_1],
            page_options=PaginationCheckOptions(limit=2),
        )

    # Max-pages overflow -> must fail!
    counter = {"n": 0}

    def _never_ending(_cur):
        counter["n"] += 1
        return {"objects": [cell_0], "last_cursor": f"0x{counter['n']:02x}"}

    with pytest.raises(AssertionError, match="exceeded max_pages"):
        assert_pagination_complete(_never_ending, [cell_0], max_pages=3)

    # B3: mixed-type key diff must raise AssertionError (not TypeError)
    with pytest.raises(AssertionError, match="completeness mismatch"):
        assert_pagination_complete(
            lambda cur: pages[cur],
            [cell_0, cell_1],
            key_fn=lambda item: (
                item["out_point"]["tx_hash"]
                if item is cell_2
                else (item["out_point"]["tx_hash"], item["out_point"]["index"])
            ),
        )


def test_unit_b1_capacity_and_m1_ordering_regressions() -> None:
    """Adversarial regressions for B1 capacity strictness and M1 asc/desc oracle order."""
    blocks = _make_synthetic_blocks()
    oracle = build_oracle_from_blocks(blocks)
    exact_key = {
        "script": make_script(_CODE_A, "type", "0xaa"),
        "script_type": "lock",
        "script_search_mode": "exact",
    }
    asc_cells = oracle_query_cells(oracle, exact_key, order="asc", backend="indexer")
    desc_cells = oracle_query_cells(oracle, exact_key, order="desc", backend="indexer")
    assert len(asc_cells) == 3 and desc_cells == list(reversed(asc_cells))

    flipped_rpc = Mock()
    flipped_rpc.get_cells.side_effect = lambda _k, order, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {
            "objects": desc_cells if order == "asc" else asc_cells,
            "last_cursor": "0x01",
        }
    )
    flipped_rpc.get_cells_capacity.return_value = {
        "capacity": hex(sum(int(c["output"]["capacity"], 16) for c in asc_cells)),
        "block_hash": _BLK_H1,
        "block_number": "0x1",
    }
    flipped_asserter = IndexerAsserter(flipped_rpc, backend="indexer")
    with pytest.raises(AssertionError, match="ordering mismatch"):
        flipped_asserter.assert_inv_idx_02_cells_and_capacity(
            oracle, IndexerQuerySpec(exact_key, "asc", 100, "indexer")
        )
    with pytest.raises(AssertionError, match="exceeded limit"):
        flipped_asserter.assert_inv_idx_06_pagination_invariants(
            "get_cells", IndexerQuerySpec(exact_key, "asc", 100, "indexer"), limits=(1,)
        )
    with pytest.raises(AssertionError, match="not ascending"):
        flipped_asserter.assert_inv_idx_06_pagination_invariants(
            "get_cells",
            IndexerQuerySpec(exact_key, "asc", 100, "indexer"),
            limits=(10,),
        )

    # B1: 7 non-empty cells with tampered 0x0/null capacity MUST fail INV-IDX-05
    seven_cells = [
        _make_sample_cell(_TX_H1, idx, (200 + idx * 10) * SHANNON_PER_CKB)
        for idx in range(7)
    ]
    tip_val = {"block_hash": _BLK_H1, "block_number": "0x1"}
    r_rpc, rich_rpc = Mock(), Mock()
    r_rpc.get_indexer_tip.return_value = tip_val
    rich_rpc.get_indexer_tip.return_value = tip_val
    r_rpc.get_cells.side_effect = lambda _k, _o, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {"objects": seven_cells, "last_cursor": "0xaa"}
    )
    rich_rpc.get_cells.side_effect = lambda _k, _o, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {"objects": seven_cells, "last_cursor": "0x" + "01" * 8}
    )
    r_rpc.get_cells_capacity.return_value = {
        "capacity": "0x0",
        "block_hash": _BLK_H1,
        "block_number": "0x1",
    }
    rich_rpc.get_cells_capacity.return_value = None
    with pytest.raises(AssertionError, match="capacity sum mismatch"):
        IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
            IndexerAsserter(rich_rpc, "rich_indexer"),
            IndexerQuerySpec(exact_key),
            allowed_divergences=("FIND-IDX-01",),
            check_transactions=False,
        )

    # B1: synced RichIndexer returning 0x0 on empty cells must fail INV-IDX-02
    empty_rich = Mock()
    empty_rich.get_cells.return_value = {"objects": [], "last_cursor": "0x"}
    empty_rich.get_cells_capacity.return_value = {
        "capacity": "0x0",
        "block_hash": _BLK_H1,
        "block_number": "0x1",
    }
    empty_key = {
        "script": make_script(_CODE_B, "type", "0xdead"),
        "script_type": "lock",
    }
    with pytest.raises(AssertionError, match="must return null"):
        IndexerAsserter(
            empty_rich, "rich_indexer"
        ).assert_inv_idx_02_cells_and_capacity(
            oracle, IndexerQuerySpec(empty_key, "asc", 100, "rich_indexer")
        )


def test_unit_b2_grouped_desc_and_m2_duplicate_group_regressions() -> None:
    """Adversarial regressions for B2 grouped desc IO check and M2 duplicate tx_hash."""
    exact_key = {
        "script": make_script(_CODE_A, "type", "0xaa"),
        "script_type": "lock",
        "script_search_mode": "exact",
    }
    g_asc = [
        {
            "tx_hash": _TX_H1,
            "block_number": "0x1",
            "tx_index": "0x1",
            "cells": [["input", "0x0"], ["output", "0x0"]],
        }
    ]
    g_desc_missing_io = [
        {
            "tx_hash": _TX_H1,
            "block_number": "0x1",
            "tx_index": "0x1",
            "cells": [["input", "0x0"]],
        }
    ]
    tx_rpc = Mock()
    tx_rpc.get_transactions.side_effect = lambda _k, order, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {
            "objects": g_asc if order == "asc" else g_desc_missing_io,
            "last_cursor": "0x01",
        }
    )
    with pytest.raises(AssertionError, match="IO multiset mismatch"):
        IndexerAsserter(tx_rpc, "indexer").assert_inv_idx_06_pagination_invariants(
            "get_transactions",
            IndexerQuerySpec({**exact_key, "group_by_transaction": True}),
            limits=(1,),
        )

    split_rich = [
        {
            "tx_hash": _TX_H1,
            "block_number": "0x1",
            "tx_index": "0x1",
            "cells": [["input", "0x0"]],
        },
        {
            "tx_hash": _TX_H1,
            "block_number": "0x1",
            "tx_index": "0x1",
            "cells": [["output", "0x0"]],
        },
    ]
    with pytest.raises(AssertionError, match="duplicate tx_hash"):
        assert_dual_backend_parity(g_asc, split_rich, mode="transactions_grouped")

    # R2 B2: ungrouped get_transactions desc missing an IO entry (asc=2, desc=1) fails
    ug_asc = [
        {
            "tx_hash": _TX_H1,
            "block_number": "0x1",
            "tx_index": "0x1",
            "io_index": "0x0",
            "io_type": "input",
        },
        {
            "tx_hash": _TX_H1,
            "block_number": "0x1",
            "tx_index": "0x1",
            "io_index": "0x0",
            "io_type": "output",
        },
    ]
    ug_rpc = Mock()
    ug_rpc.get_transactions.side_effect = lambda _k, order, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {
            "objects": ug_asc if order == "asc" else ug_asc[:1],
            "last_cursor": "0x01",
        }
    )
    with pytest.raises(AssertionError, match="IO multiset mismatch"):
        IndexerAsserter(ug_rpc, "indexer").assert_inv_idx_06_pagination_invariants(
            "get_transactions",
            IndexerQuerySpec({**exact_key, "group_by_transaction": False}),
            limits=(5,),
        )

    # R2 M2: standalone parity rejects non-empty raw page with "0x" cursor, and
    # INV-IDX-05 rejects non-zero terminal empty-page cursor after non-empty cells
    sample_cell = _make_sample_cell(_TX_H1, 0)
    with pytest.raises(AssertionError, match="last_cursor '0x'"):
        assert_dual_backend_parity(
            {"objects": [sample_cell], "last_cursor": "0x"},
            {"objects": [sample_cell], "last_cursor": "0x" + "01" * 8},
            mode="cells",
        )

    tip_val = {"block_hash": _BLK_H1, "block_number": "0x1"}
    r_rpc, rich_rpc = Mock(), Mock()
    r_rpc.get_indexer_tip.return_value = tip_val
    rich_rpc.get_indexer_tip.return_value = tip_val
    r_rpc.get_cells.side_effect = lambda _k, _o, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {"objects": [sample_cell], "last_cursor": "0xaa"}
    )
    rich_rpc.get_cells.side_effect = lambda _k, _o, _l, cur: (
        {"objects": [], "last_cursor": "0x" + "02" * 8}
        if cur is not None
        else {"objects": [sample_cell], "last_cursor": "0x" + "01" * 8}
    )
    with pytest.raises(AssertionError, match="Empty get_cells last_cursor mismatch"):
        IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
            IndexerAsserter(rich_rpc, "rich_indexer"),
            IndexerQuerySpec(exact_key),
            check_transactions=False,
        )

    # R2/R3 B1: both null tips with non-empty cells, malformed capacity, undeclared
    # FIND-IDX-01, or mismatched block_hash must all fail INV-IDX-05
    r_rpc.get_indexer_tip.return_value = None
    rich_rpc.get_indexer_tip.return_value = None
    rich_rpc.get_cells.side_effect = lambda _k, _o, _l, cur: (
        {"objects": [], "last_cursor": "0x"}
        if cur is not None
        else {"objects": [sample_cell], "last_cursor": "0x" + "01" * 8}
    )
    r_rpc.get_cells_capacity.return_value = None
    rich_rpc.get_cells_capacity.return_value = None
    with pytest.raises(AssertionError, match="unindexed null tips must yield empty"):
        IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
            IndexerAsserter(rich_rpc, "rich_indexer"),
            IndexerQuerySpec(exact_key),
            check_transactions=False,
        )


def test_unit_r3_null_tips_capacity_schema_and_parity() -> None:
    """R3 B1: null-tip INV-IDX-05 still enforces full capacity schema & FIND-IDX-01."""
    exact_key = {
        "script": make_script(_CODE_A, "type", "0xaa"),
        "script_type": "lock",
        "script_search_mode": "exact",
    }
    r_rpc, rich_rpc = Mock(), Mock()
    r_rpc.get_indexer_tip.return_value = None
    rich_rpc.get_indexer_tip.return_value = None
    r_rpc.get_cells.side_effect = lambda _k, _o, _l, _c: {
        "objects": [],
        "last_cursor": "0x",
    }
    rich_rpc.get_cells.side_effect = lambda _k, _o, _l, _c: {
        "objects": [],
        "last_cursor": "0x",
    }
    for bad_cap in (
        {"capacity": "0x0"},
        {"capacity": "0x0\n", "block_hash": _BLK_H0, "block_number": "0x0"},
    ):
        r_rpc.get_cells_capacity.return_value = bad_cap
        rich_rpc.get_cells_capacity.return_value = None
        with pytest.raises(AssertionError):
            IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
                IndexerAsserter(rich_rpc, "rich_indexer"),
                IndexerQuerySpec(exact_key),
                allowed_divergences=("FIND-IDX-01",),
                check_transactions=False,
            )
    cap_zero_b0 = {"capacity": "0x0", "block_hash": _BLK_H0, "block_number": "0x0"}
    cap_zero_b1 = {"capacity": "0x0", "block_hash": _BLK_H1, "block_number": "0x0"}
    r_rpc.get_cells_capacity.return_value = cap_zero_b0
    rich_rpc.get_cells_capacity.return_value = None
    with pytest.raises(AssertionError, match="FIND-IDX-01"):
        IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
            IndexerAsserter(rich_rpc, "rich_indexer"),
            IndexerQuerySpec(exact_key),
            check_transactions=False,
        )
    IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
        IndexerAsserter(rich_rpc, "rich_indexer"),
        IndexerQuerySpec(exact_key),
        allowed_divergences=("FIND-IDX-01",),
        check_transactions=False,
    )
    r_rpc.get_cells_capacity.return_value = cap_zero_b0
    rich_rpc.get_cells_capacity.return_value = cap_zero_b1
    with pytest.raises(AssertionError, match="capacity mismatch"):
        IndexerAsserter(r_rpc, "indexer").assert_inv_idx_05_dual_backend_parity(
            IndexerAsserter(rich_rpc, "rich_indexer"),
            IndexerQuerySpec(exact_key),
            check_transactions=False,
        )


def test_unit_b3_malformed_and_m3_chain_integrity_regressions() -> None:
    """Adversarial regressions for B3 AssertionError uniformity and M3 chain checks."""
    blocks = _make_synthetic_blocks()
    bad_rpc = Mock()
    bad_rpc.get_tip_header.return_value = None
    bad_asserter = IndexerAsserter(bad_rpc, "indexer")
    with pytest.raises(AssertionError):
        bad_asserter.assert_inv_idx_01_tip()
    with pytest.raises(AssertionError):
        bad_asserter.assert_inv_idx_04_live_cell_cross_check(None)  # type: ignore[arg-type]
    with pytest.raises(AssertionError):
        bad_asserter.assert_inv_idx_04_live_cell_cross_check([None])  # type: ignore[list-item]
    with pytest.raises(AssertionError):
        scan_chain_oracle(bad_rpc)

    bad_rpc.get_tip_header.return_value = {"number": "0x0", "hash": _BLK_H0}
    bad_rpc.get_block_by_number.return_value = None
    with pytest.raises(AssertionError):
        scan_chain_oracle(bad_rpc)

    trunc_blocks = deepcopy(blocks)
    trunc_blocks[0]["transactions"][0]["outputs_data"].pop()
    with pytest.raises(AssertionError, match="outputs_data len"):
        build_oracle_from_blocks(trunc_blocks)

    broken_blocks = deepcopy(blocks)
    broken_blocks[1]["header"]["parent_hash"] = "0x" + "ff" * 32
    with pytest.raises(AssertionError, match="Broken chain link"):
        build_oracle_from_blocks(broken_blocks)


def test_unit_r2_b3_script_validation_double_spend_and_tip_hash() -> None:
    """R2 B3 & M3: CellOutput/Script schema, non-str keys, double-spend, and tip hash."""
    blocks = _make_synthetic_blocks()
    bad_out_missing_type = deepcopy(blocks)
    del bad_out_missing_type[0]["transactions"][0]["outputs"][0]["type"]
    with pytest.raises(AssertionError, match="CellOutput keys mismatch"):
        build_oracle_from_blocks(bad_out_missing_type)

    bad_out_odd_args = deepcopy(blocks)
    bad_out_odd_args[0]["transactions"][0]["outputs"][0]["lock"]["args"] = "0x1"
    with pytest.raises(AssertionError, match="invalid hex bytes"):
        build_oracle_from_blocks(bad_out_odd_args)

    bad_out_null_lock = deepcopy(blocks)
    bad_out_null_lock[0]["transactions"][0]["outputs"][0]["lock"] = None
    with pytest.raises(AssertionError, match="expected Script dict"):
        build_oracle_from_blocks(bad_out_null_lock)

    with pytest.raises(AssertionError, match="keys mismatch"):
        assert_indexer_tip_schema({1: "bad", "block_hash": _BLK_H0})

    double_spend = deepcopy(blocks)
    double_spend[1]["transactions"][2]["inputs"][0]["previous_output"] = {
        "tx_hash": _TX_H0,
        "index": "0x0",
    }
    with pytest.raises(AssertionError, match="double-spend"):
        build_oracle_from_blocks(double_spend)

    bad_tip_hash_rpc = Mock()
    bad_tip_hash_rpc.get_tip_header.return_value = {
        "number": "0x1",
        "hash": "0x" + "dd" * 32,
    }
    bad_tip_hash_rpc.get_block_by_number.side_effect = lambda h: blocks[int(h, 16)]
    with pytest.raises(AssertionError, match="Scanned tip block hash"):
        scan_chain_oracle(bad_tip_hash_rpc)

    mismatch_rpc = Mock()
    mismatch_rpc.get_tip_header.return_value = {
        "number": "0x1",
        "hash": "0x" + "ee" * 32,
    }
    mismatch_rpc.get_indexer_tip.return_value = {
        "block_number": "0x1",
        "block_hash": "0x" + "ee" * 32,
    }
    mismatch_rpc.get_block_hash.return_value = "0x" + "ee" * 32
    mismatch_rpc.get_block_by_number.side_effect = lambda h: blocks[int(h, 16)]
    with pytest.raises(AssertionError, match="scanned chain tip"):
        IndexerAsserter(
            mismatch_rpc, "indexer"
        ).assert_inv_idx_07_recovery_matches_oracle(specs=())
    assert callable(seed_all_ff_boundary_cells)


def test_unit_sqlite_lock_handoff_and_cross_process_conflict(tmp_path: Path) -> None:
    """M5: same-path, case-alias (if FS is CI), A->B handoff (no unlink race), & flock."""
    shared_db = str(tmp_path / "shared_rich.db")
    alias_db = str(tmp_path / "SHARED_RICH.DB")
    conflict_re = r"already in use|locked by another active process"

    node_a = IndexerLightNode(
        IndexerNodeSpec(
            backend="rich_indexer", name="conflict_a", rich_indexer_store=shared_db
        )
    )
    node_b = IndexerLightNode(
        IndexerNodeSpec(
            backend="rich_indexer",
            name="conflict_b",
            extra_rich_indexer={"store": shared_db},
        )
    )
    try:
        # Unconditional exact same-path conflict
        node_a._claim_sqlite_path(  # pylint: disable=protected-access
            shared_db, node_a.node.ckb_dir
        )
        with pytest.raises(ValueError, match=conflict_re):
            node_b._claim_sqlite_path(  # pylint: disable=protected-access
                shared_db, node_b.node.ckb_dir
            )
        # Case-alias conflict when filesystem is case-insensitive
        probe_lo = tmp_path / "case_probe.tmp"
        probe_hi = tmp_path / "CASE_PROBE.TMP"
        probe_lo.touch()
        if probe_hi.exists() and os.path.samefile(probe_lo, probe_hi):
            with pytest.raises(ValueError, match=conflict_re):
                node_b._claim_sqlite_path(  # pylint: disable=protected-access
                    alias_db, node_b.node.ckb_dir
                )
        # Re-claim by same owner (restart_in_place) is allowed
        node_a._claim_sqlite_path(  # pylint: disable=protected-access
            shared_db, node_a.node.ckb_dir
        )
    finally:
        node_a.stop(clean=True)
        node_b.stop(clean=True)

    # R3 M5: lock file inode is preserved after A releases; B takes it and C is rejected
    lock_file = f"{shared_db}.orca_lock"
    assert Path(lock_file).exists()
    inode_after_a = os.stat(lock_file).st_ino
    holder_code = (
        "import fcntl, os, sys; "
        f"fd = os.open({lock_file!r}, os.O_CREAT | os.O_RDWR, 0o600); "
        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
        "print('LOCKED', flush=True); "
        "sys.stdin.read()"
    )
    holder = subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, "-c", holder_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    node_c = IndexerLightNode(
        IndexerNodeSpec(
            backend="rich_indexer", name="conflict_c", rich_indexer_store=shared_db
        )
    )
    try:
        assert (
            holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
        )
        assert os.stat(lock_file).st_ino == inode_after_a
        with pytest.raises(ValueError, match=conflict_re):
            node_c._claim_sqlite_path(  # pylint: disable=protected-access
                shared_db, node_c.node.ckb_dir
            )
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=5)
        node_c.stop(clean=True)

    node_ok = IndexerLightNode(
        IndexerNodeSpec(
            backend="rich_indexer", name="conflict_ok", rich_indexer_store=shared_db
        )
    )
    try:
        node_ok._claim_sqlite_path(  # pylint: disable=protected-access
            shared_db, node_ok.node.ckb_dir
        )
    finally:
        node_ok.stop(clean=True)


def test_unit_restart_in_place_base_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # m1: restart_in_place & _launch_child clean up launched child on BaseException
    node_d = IndexerLightNode(IndexerNodeSpec(backend="indexer", name="restart_fail"))
    fake_proc = Mock()
    fake_proc.poll.return_value = None
    fake_proc.terminate = Mock()
    fake_proc.wait = Mock()
    monkeypatch.setattr(
        node_d,
        "_launch_child",
        lambda: setattr(node_d, "_process", fake_proc),
    )
    monkeypatch.setattr(
        "test_cases.indexer_v2.conftest.wait_rpc_ready",
        Mock(side_effect=KeyboardInterrupt("simulated sigint")),
    )
    with pytest.raises(KeyboardInterrupt):
        node_d.restart_in_place()
    fake_proc.terminate.assert_called_once()
    node_d.stop(clean=True)


def test_unit_wait_for_indexer_tip_bounded_timeout_on_dead_port() -> None:
    # M4: stopped/dead RPC endpoint must time out near 0.2s, never block 30s
    dead_port = find_free_port("127.0.0.1")
    dead_rpc = RPCClient(f"http://127.0.0.1:{dead_port}")
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        wait_for_indexer_tip(dead_rpc, 1, timeout=0.2)
    elapsed = time.monotonic() - started
    assert (
        elapsed < 2.0
    ), f"wait_for_indexer_tip blocked for {elapsed:.2f}s (expected ~0.2s)"

    # M4: late response arriving after deadline must NOT be accepted
    late_rpc = Mock(spec=["get_indexer_tip"])

    def _slow_tip():
        deadline_sleep = time.monotonic() + 0.12
        while time.monotonic() < deadline_sleep:
            pass
        return {"block_number": "0x1", "block_hash": _BLK_H1}

    late_rpc.get_indexer_tip.side_effect = _slow_tip
    with pytest.raises(TimeoutError):
        wait_for_indexer_tip(late_rpc, 1, timeout=0.05)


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

    # M2: empty query INV-IDX-05 requires BOTH FIND-IDX-01 and FIND-IDX-06 explicitly
    empty_spec = IndexerQuerySpec(
        {
            "script": make_script("0x" + "99" * 32, "type", "0xdead"),
            "script_type": "lock",
        }
    )
    with pytest.raises(AssertionError):
        idx_asserter.assert_inv_idx_05_dual_backend_parity(rich_asserter, empty_spec)
    with pytest.raises(AssertionError):
        idx_asserter.assert_inv_idx_05_dual_backend_parity(
            rich_asserter, empty_spec, allowed_divergences=("FIND-IDX-01",)
        )
    idx_asserter.assert_inv_idx_05_dual_backend_parity(
        rich_asserter,
        empty_spec,
        allowed_divergences=("FIND-IDX-01", "FIND-IDX-06"),
    )

    # INV-IDX-06: multi-limit asc & desc pagination + oracle order check on page_lock
    page_spec = IndexerQuerySpec(
        {
            "script": matrix.locks["page_lock"],
            "script_type": "lock",
            "script_search_mode": "exact",
        }
    )
    idx_asserter.assert_inv_idx_06_pagination_invariants(
        "get_cells", page_spec, (1, 2, 3, 10), oracle=pair.oracle
    )
    rich_asserter.assert_inv_idx_06_pagination_invariants(
        "get_cells", page_spec, (1, 2, 3, 10), oracle=pair.oracle
    )
    idx_asserter.assert_inv_idx_06_pagination_invariants(
        "get_transactions",
        IndexerQuerySpec({**hist_spec.search_key, "group_by_transaction": True}),
        (1, 2),
        oracle=pair.oracle,
    )
    rich_asserter.assert_inv_idx_06_pagination_invariants(
        "get_transactions",
        IndexerQuerySpec(
            {**hist_spec.search_key, "group_by_transaction": True},
            backend="rich_indexer",
        ),
        (1, 2),
        oracle=pair.oracle,
    )
    idx_asserter.assert_inv_idx_06_pagination_invariants(
        "get_transactions",
        IndexerQuerySpec({**hist_spec.search_key, "group_by_transaction": False}),
        (2, 5),
        oracle=pair.oracle,
    )
    rich_asserter.assert_inv_idx_06_pagination_invariants(
        "get_transactions",
        IndexerQuerySpec(
            {**hist_spec.search_key, "group_by_transaction": False},
            backend="rich_indexer",
        ),
        (10,),
        oracle=pair.oracle,
    )

    # Explicit FIND-IDX-01 on real nodes (zero-match capacity)
    empty_key = empty_spec.search_key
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
