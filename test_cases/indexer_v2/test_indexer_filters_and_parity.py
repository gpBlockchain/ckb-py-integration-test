# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-02 / 3.B.2) filter pairwise, range boundaries & dual-backend parity suite.

Covers the exact 26 L0 atomic test points assigned to `FG-IDX-02`:
- `IDX-OUT-01`, `IDX-OUT-03` .. `IDX-OUT-20`, `IDX-OUT-26` .. `IDX-OUT-31`, `IDX-ST-14`.

Reuses the immutable module-scoped `indexer_golden_pair` (RocksDB Indexer + SQLite
RichIndexer) and pure-Python independent `ChainOracleState` / `IndexerAsserter`, plus
an isolated zero-premine mutation pair for `seed_all_ff_boundary_cells` (`FIND-IDX-05`)
and dynamic create/spend capacity reconciliation (`IDX-OUT-30`).

Locks all 4 domain findings assigned to `3.B.2` with `@pytest.mark.known_ckb_bug`:
- `FIND-IDX-01`: synced empty `get_cells_capacity` returns `"0x0"` (RocksDB) vs `null` (Rich).
- `FIND-IDX-03`: `get_transactions` `filter.script` exact (RocksDB) vs prefix (Rich) + 4 filters.
- `FIND-IDX-05`: RichIndexer `get_binary_upper_boundary` truncation on all-`0xff` args.
- `FIND-IDX-07`: RocksDB `get_cells_capacity` `script_len_range` closed upper bound (`>` vs `>=`).
"""

from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    DeployedContract,
    GoldenCellMatrix,
    MatrixCellRecord,
    deploy_always_success,
    make_script,
    scan_chain_oracle,
    seed_all_ff_boundary_cells,
)
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    calc_tx_hash,
    discover_dev_context,
    make_output_cell_input,
    mine_tx_to_state,
)
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    assert_cells_capacity_schema,
    assert_cells_match_oracle,
    assert_cells_page_schema,
    assert_dual_backend_parity,
    assert_indexer_tip_schema,
    assert_transactions_page_schema,
    assert_tx_entry_schema,
    assert_wire_h256,
    assert_wire_hex_uint,
    oracle_query_capacity,
    oracle_query_cells,
    oracle_query_transactions,
)
from test_cases.indexer_v2.conftest import (
    IndexerGoldenPair,
    IndexerNodeSpec,
    connect_and_sync_indexer_pair,
    indexer_light_node,
)

pytestmark = [pytest.mark.domain_indexer, pytest.mark.l0_smoke]

_UNMATCHED_CODE_HASH = "0x" + "99" * 32
_CKB = SHANNON_PER_CKB


@dataclass
class MutationPairState:  # pylint: disable=too-many-instance-attributes
    """Isolated dual-node pair for all-`0xff` (`FIND-IDX-05`) and dynamic spend tests."""

    indexer_node: Any
    rich_node: Any
    indexer_rpc: Any
    rich_rpc: Any
    contract: DeployedContract
    dev_ctx: DevGenesisContext
    ff_records: Tuple[MatrixCellRecord, ...]
    change_cell: InputCell


def _commit_tx(rpc: Any, tx_dict: Dict[str, Any]) -> Tuple[str, int, int]:
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    assert tx_hash == calc_tx_hash(tx_dict)
    tx_resp = mine_tx_to_state(rpc, tx_hash, "committed")
    status = tx_resp["tx_status"]
    return tx_hash, int(status["block_number"], 16), int(status["tx_index"], 16)


def _seed_mutation_pair(indexer_node: Any, rich_node: Any) -> MutationPairState:
    indexer_rpc = indexer_node.getClient()
    rich_rpc = rich_node.getClient()
    dev_ctx = discover_dev_context(indexer_rpc)
    contract = deploy_always_success(indexer_rpc, dev_ctx.account1_cell, dev_ctx)

    type_code = contract.type_hash
    pre_specs = [
        OutputSpec(150 * _CKB, make_script(type_code, "type", "0xffff")),
        OutputSpec(200 * _CKB, make_script(type_code, "type", "0xffffcc")),
    ]
    pre_total = sum(spec.capacity for spec in pre_specs)
    pre_change_cap = contract.change_cell.capacity - pre_total - DEFAULT_TX_FEE
    pre_specs.append(OutputSpec(pre_change_cap, contract.change_cell.lock))
    deps = [dev_ctx.secp256k1_dep_group, contract.cell_dep]
    pre_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=pre_specs,
            cell_deps=deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    _commit_tx(indexer_rpc, pre_tx)
    stub_matrix = GoldenCellMatrix(
        contract=contract,
        dev_ctx=dev_ctx,
        wave_heights={},
        tx_hashes=(),
        locks={},
        types={},
        live_records=(),
        spent_records=(),
        change_cell=make_output_cell_input(pre_tx, 2),
    )
    ff_records, next_change = seed_all_ff_boundary_cells(indexer_rpc, stub_matrix)
    connect_and_sync_indexer_pair(indexer_node, rich_node)
    return MutationPairState(
        indexer_node=indexer_node,
        rich_node=rich_node,
        indexer_rpc=indexer_rpc,
        rich_rpc=rich_rpc,
        contract=contract,
        dev_ctx=dev_ctx,
        ff_records=ff_records,
        change_cell=next_change,
    )


@pytest.fixture(scope="module", name="indexer_mutation_pair")
def fixture_indexer_mutation_pair(
    request: pytest.FixtureRequest,
) -> Iterator[MutationPairState]:
    """Isolated zero-premine dual-node pair keeping `indexer_golden_pair` immutable."""
    with ExitStack() as stack:
        indexer_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="indexer", name="idx_mut_rocksdb", premine_blocks=0
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        rich_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="rich_indexer", name="idx_mut_rich", premine_blocks=0
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_and_sync_indexer_pair(indexer_node, rich_node)
        yield _seed_mutation_pair(indexer_node, rich_node)


def _search_key(
    script: Dict[str, str],
    script_type: str = "lock",
    mode: Optional[str] = None,
    flt: Optional[Dict[str, Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {"script": script, "script_type": script_type}
    if mode is not None:
        key["script_search_mode"] = mode
    if flt is not None:
        key["filter"] = flt
    if extra is not None:
        key.update(extra)
    return key


def _type_code_prefix(pair: IndexerGoldenPair, args: str = "0x") -> Dict[str, str]:
    return make_script(pair.matrix.contract.type_hash, "type", args)


def _check_both_cells_and_cap(
    pair: IndexerGoldenPair,
    asserters: Tuple[IndexerAsserter, IndexerAsserter],
    search_key: Dict[str, Any],
    order: str = "asc",
    allowed_divergences: Sequence[str] = ("FIND-IDX-01", "FIND-IDX-14"),
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    idx_a, rich_a = asserters
    idx_spec = IndexerQuerySpec(search_key, order=order, limit=100, backend="indexer")
    rich_spec = IndexerQuerySpec(
        search_key, order=order, limit=100, backend="rich_indexer"
    )
    idx_cells = idx_a.assert_inv_idx_02_cells_and_capacity(pair.oracle, idx_spec)
    rich_cells = rich_a.assert_inv_idx_02_cells_and_capacity(pair.oracle, rich_spec)
    idx_a.assert_inv_idx_05_dual_backend_parity(
        rich_a,
        idx_spec,
        allowed_divergences=allowed_divergences,
        check_transactions=False,
    )
    return idx_cells, rich_cells


def _tx_io_pairs(entries: Sequence[Dict[str, Any]]) -> List[Tuple[str, str]]:
    return [(item["io_type"], item["io_index"]) for item in entries]


def _flatten_grouped(entries: Sequence[Dict[str, Any]]) -> Counter:
    counts: Counter = Counter()
    for entry in entries:
        validated = assert_tx_entry_schema(entry, grouped=True)
        for io_type, io_idx in validated["cells"]:
            counts[
                (
                    validated["tx_hash"],
                    validated["block_number"],
                    validated["tx_index"],
                    io_type,
                    io_idx,
                )
            ] += 1
    return counts


def _flatten_ungrouped(entries: Sequence[Dict[str, Any]]) -> Counter:
    counts: Counter = Counter()
    for entry in entries:
        validated = assert_tx_entry_schema(entry, grouped=False)
        counts[
            (
                validated["tx_hash"],
                validated["block_number"],
                validated["tx_index"],
                validated["io_type"],
                validated["io_index"],
            )
        ] += 1
    return counts


def _assert_indexer_rpc_error(
    rpc: Any, method: str, params: List[Any], expected_substr: str
) -> None:
    resp = rpc.call_full(method, params)
    assert isinstance(resp, dict) and "error" in resp, f"Expected error: {resp!r}"
    err = resp["error"]
    assert err["code"] == -1200, f"Expected -1200, got {err!r}"
    assert err.get("data") is None, f"Expected null error.data, got {err!r}"
    assert (
        expected_substr in err["message"]
    ), f"Expected {expected_substr!r} in {err['message']!r}"


# ---------------------------------------------------------------------------
# 1. get_indexer_tip & get_cells Core Schema, with_data, Search Modes
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-OUT-01
@pytest.mark.atomic_ids("IDX-OUT-01")
def test_idx_out_01_indexer_tip_schema_and_anchor(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-01`: Synced `get_indexer_tip` exact 2-key schema & `INV-IDX-01`."""
    idx_a, rich_a = indexer_asserter_pair
    tips = []
    for asserter in (idx_a, rich_a):
        raw_tip = asserter.rpc.get_indexer_tip()
        validated = assert_indexer_tip_schema(raw_tip, allow_null=False)
        assert validated is not None
        tip_num = assert_wire_hex_uint(validated["block_number"], "tip.block_number")
        assert_wire_h256(validated["block_hash"], "tip.block_hash")
        assert tip_num >= 1
        assert tip_num == indexer_golden_pair.oracle.tip_number
        assert validated["block_hash"] == indexer_golden_pair.oracle.tip_hash
        asserter.assert_inv_idx_01_tip()
        tips.append(validated)
    assert_dual_backend_parity(tips[0], tips[1], mode="tip")


# TEST-MAP: IDX-OUT-03
@pytest.mark.atomic_ids("IDX-OUT-03")
def test_idx_out_03_get_cells_schema_and_chain_reconcile(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-03`: `get_cells` exact 5-key schema, explicit `type: null`, & `INV-IDX-04`."""
    key = _search_key(_type_code_prefix(indexer_golden_pair, "0x"), "lock", "prefix")
    idx_cells, rich_cells = _check_both_cells_and_cap(
        indexer_golden_pair, indexer_asserter_pair, key
    )
    assert any(cell["output"]["type"] is None for cell in idx_cells)
    assert any(cell["output"]["type"] is not None for cell in idx_cells)
    assert any(cell["output_data"] == "0x" for cell in idx_cells)
    assert any(cell["output_data"] != "0x" for cell in idx_cells)

    idx_a, rich_a = indexer_asserter_pair
    idx_a.assert_inv_idx_04_live_cell_cross_check(idx_cells)
    rich_a.assert_inv_idx_04_live_cell_cross_check(rich_cells)

    # Cross-check a typed and an untyped cell directly against `get_transaction`.
    sample = [
        next(c for c in idx_cells if c["output"]["type"] is None),
        next(c for c in idx_cells if c["output"]["type"] is not None),
    ]
    for cell in sample:
        tx_resp = indexer_golden_pair.indexer_rpc.get_transaction(
            cell["out_point"]["tx_hash"]
        )
        out_idx = int(cell["out_point"]["index"], 16)
        tx_obj = tx_resp["transaction"]
        assert tx_obj["outputs"][out_idx] == cell["output"]
        assert tx_obj["outputs_data"][out_idx] == cell["output_data"]


def _assert_with_data_filter_orthogonal(
    pair: IndexerGoldenPair,
    asserters: Tuple[IndexerAsserter, IndexerAsserter],
    base_script: Dict[str, str],
) -> None:
    filter_variants = [
        {"output_data": "0x0102", "output_data_filter_mode": "prefix"},
        {"output_data": "0x0102", "output_data_filter_mode": "exact"},
        {"output_data_len_range": ["0x2", "0x3"]},
    ]
    for flt in filter_variants:
        key_true = _search_key(
            base_script, "lock", "prefix", flt=flt, extra={"with_data": True}
        )
        key_false = _search_key(
            base_script, "lock", "prefix", flt=flt, extra={"with_data": False}
        )
        idx_t, rich_t = _check_both_cells_and_cap(pair, asserters, key_true)
        idx_f, rich_f = _check_both_cells_and_cap(pair, asserters, key_false)
        assert idx_t and len(idx_f) == len(idx_t) and len(rich_f) == len(rich_t)
        assert [c["out_point"] for c in idx_f] == [c["out_point"] for c in idx_t]
        assert all(c["output_data"] is None for c in idx_f + rich_f)


# TEST-MAP: IDX-OUT-04
@pytest.mark.atomic_ids("IDX-OUT-04")
def test_idx_out_04_with_data_orthogonality(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-04`: `with_data` (`true`/`null`/omitted/`false`) × `filter.output_data*`."""
    base_script = _type_code_prefix(indexer_golden_pair, "0x")
    base_key = _search_key(base_script, "lock", "prefix")

    for asserter in indexer_asserter_pair:
        omitted = asserter.collect_all_pages(
            "get_cells", IndexerQuerySpec(base_key, backend=asserter.backend)
        )
        with_none = asserter.collect_all_pages(
            "get_cells",
            IndexerQuerySpec({**base_key, "with_data": None}, backend=asserter.backend),
        )
        with_true = asserter.collect_all_pages(
            "get_cells",
            IndexerQuerySpec({**base_key, "with_data": True}, backend=asserter.backend),
        )
        with_false = asserter.collect_all_pages(
            "get_cells",
            IndexerQuerySpec(
                {**base_key, "with_data": False}, backend=asserter.backend
            ),
        )
        assert omitted == with_none == with_true
        assert len(with_false) == len(with_true)
        assert all(
            "output_data" in cell and cell["output_data"] is None for cell in with_false
        )
        assert [c["out_point"] for c in with_false] == [
            c["out_point"] for c in with_true
        ]

    _assert_with_data_filter_orthogonal(
        indexer_golden_pair, indexer_asserter_pair, base_script
    )


# TEST-MAP: IDX-OUT-05
@pytest.mark.atomic_ids("IDX-OUT-05")
def test_idx_out_05_script_type_and_prefix_exact_modes(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-05`: `script_type` (`lock`/`type`) × `script_search_mode` (`prefix`/`exact`)."""
    locks = indexer_golden_pair.matrix.locks
    types = indexer_golden_pair.matrix.types
    cases = [
        (_search_key(locks["empty"], "lock", "prefix"), 15),
        (_search_key(locks["empty"], "lock", "exact"), 1),
        (_search_key(locks["prefix_1"], "lock", "prefix"), 6),
        (_search_key(locks["prefix_1"], "lock", None), 6),
        (_search_key(locks["prefix_1"], "lock", "exact"), 1),
        (_search_key(locks["prefix_2"], "lock", "prefix"), 2),
        (_search_key(locks["prefix_2"], "lock", "exact"), 1),
        (_search_key(types["type_prefix"], "type", "prefix"), 3),
        (_search_key(types["type_prefix"], "type", "exact"), 2),
        # Cross-type isolation: lock script queried as `type` and vice versa yield empty.
        (_search_key(locks["prefix_1"], "type", "prefix"), 0),
        (_search_key(types["type_prefix"], "lock", "prefix"), 0),
    ]
    for key, min_expected in cases:
        idx_cells, rich_cells = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        if min_expected == 0:
            assert not idx_cells and not rich_cells
        else:
            assert len(idx_cells) >= min_expected
            assert len(rich_cells) == len(idx_cells)


# TEST-MAP: IDX-OUT-06
@pytest.mark.atomic_ids("IDX-OUT-06")
def test_idx_out_06_rich_indexer_partial_search_mode(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-06`: RichIndexer `script_search_mode="partial"` (head/mid/tail/NUL/SQL)."""
    _, rich_a = indexer_asserter_pair
    type_code = indexer_golden_pair.matrix.contract.type_hash
    partial_cases = [
        # Empty args matches all cells under same code_hash+hash_type
        ("0x", 15, False),
        # Head, middle, and tail byte substrings
        ("0xaa", 6, False),
        ("0xbb", 3, False),
        ("0xcc", 2, False),
        # Embedded NUL byte (`0x00`) in `nul_mid` (`0xaa00bb`)
        ("0x00bb", 1, True),
        ("0xaa00", 1, True),
        # SQL LIKE wildcard bytes (`%`, `\`, `_`) must match literally only `sql_wild`
        ("0x25", 1, True),
        ("0x5c", 1, True),
        ("0x5f", 1, True),
        ("0x255c5f", 1, True),
    ]
    for sub_args, expected_count, exact_count in partial_cases:
        key = _search_key(make_script(type_code, "type", sub_args), "lock", "partial")
        spec = IndexerQuerySpec(key, backend="rich_indexer")
        cells = rich_a.assert_inv_idx_02_cells_and_capacity(
            indexer_golden_pair.oracle, spec
        )
        if exact_count:
            assert len(cells) == expected_count, f"args={sub_args}: got {len(cells)}"
        else:
            assert len(cells) >= expected_count, f"args={sub_args}: got {len(cells)}"
        rich_a.assert_inv_idx_03_transactions(
            indexer_golden_pair.oracle, spec, check_ungrouped=False
        )


# TEST-MAP: IDX-OUT-07
@pytest.mark.atomic_ids("IDX-OUT-07")
def test_idx_out_07_prefix_upper_bound_pr5166_positive(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-07` (PR #5166 positive): `0x00aa` leading-zero & `0xffff` non-overflow bounds."""
    zero_key = _search_key(
        _type_code_prefix(indexer_golden_pair, "0x00aa"), "lock", "prefix"
    )
    zero_idx, zero_rich = _check_both_cells_and_cap(
        indexer_golden_pair, indexer_asserter_pair, zero_key
    )
    zero_args = {cell["output"]["lock"]["args"] for cell in zero_idx}
    assert zero_args == {"0x00aa01", "0x00aa02"}
    assert {cell["output"]["lock"]["args"] for cell in zero_rich} == zero_args

    ff_key = _search_key(
        _type_code_prefix(indexer_golden_pair, "0xffff"), "lock", "prefix"
    )
    ff_idx, ff_rich = _check_both_cells_and_cap(
        indexer_golden_pair, indexer_asserter_pair, ff_key
    )
    ff_args = {cell["output"]["lock"]["args"] for cell in ff_idx}
    assert ff_args == {"0xffff", "0xffffcc"}
    assert {cell["output"]["lock"]["args"] for cell in ff_rich} == ff_args


_ALL_FF_SET = frozenset(
    ("0xffff", "0xffffcc", "0x" + "ff" * 3, "0x" + "ff" * 32, "0x" + "ff" * 33)
)


# TEST-MAP: IDX-OUT-07
@pytest.mark.known_ckb_bug("FIND-IDX-05")
@pytest.mark.atomic_ids("IDX-OUT-07")
def test_idx_out_07_all_ff_prefix_upper_bound_find_idx_05(
    indexer_mutation_pair: MutationPairState,
) -> None:
    """`IDX-OUT-07` (`FIND-IDX-05` sentinel): RichIndexer truncates all-`0xff` prefix bounds.

    CKB source: `util/rich-indexer/src/indexer_handle/async_indexer_handle/mod.rs:251-270`.
    `get_binary_upper_boundary(b"")` returns `[0xff; 32]` (misses `>= 0xff*32` under `args < u`),
    and `get_binary_upper_boundary(b"\\xff\\xff")` returns `[0xff; 3]` (misses `>= 0xffffff`).
    Once upstream fixes `FIND-IDX-05`, flip RichIndexer assertions to equal RocksDB & Oracle.
    """
    mut = indexer_mutation_pair
    oracle = scan_chain_oracle(mut.indexer_rpc)
    idx_a = IndexerAsserter(mut.indexer_rpc, backend="indexer")
    rich_a = IndexerAsserter(mut.rich_rpc, backend="rich_indexer")
    type_code = mut.contract.type_hash

    cases = [
        # prefix `0xffff`: RocksDB hits all 5; RichIndexer misses `0xffffff`, `ff*32`, `ff*33`
        ("0xffff", {"0xffff", "0xffffcc"}),
        # prefix `0x`: RocksDB hits all 5; RichIndexer misses `ff*32` & `ff*33`
        ("0x", {"0xffff", "0xffffcc", "0x" + "ff" * 3}),
    ]
    for prefix_args, expected_rich_args in cases:
        key = _search_key(make_script(type_code, "type", prefix_args), "lock", "prefix")
        idx_cells = idx_a.assert_inv_idx_02_cells_and_capacity(
            oracle, IndexerQuerySpec(key, backend="indexer")
        )
        rich_cells = rich_a.collect_all_pages(
            "get_cells", IndexerQuerySpec(key, backend="rich_indexer")
        )
        idx_ops = [
            (c["out_point"]["tx_hash"], c["out_point"]["index"]) for c in idx_cells
        ]
        assert len(idx_ops) == len(set(idx_ops)) == len(_ALL_FF_SET)
        assert {c["output"]["lock"]["args"] for c in idx_cells} == _ALL_FF_SET

        expected_rich_ops = {
            (c["out_point"]["tx_hash"], c["out_point"]["index"])
            for c in idx_cells
            if c["output"]["lock"]["args"] in expected_rich_args
        }
        rich_ops = [
            (c["out_point"]["tx_hash"], c["out_point"]["index"]) for c in rich_cells
        ]
        assert len(rich_ops) == len(
            set(rich_ops)
        ), f"Duplicate RichIndexer out_points: {rich_ops}"
        assert set(rich_ops) == expected_rich_ops
        assert {c["output"]["lock"]["args"] for c in rich_cells} == expected_rich_args


# ---------------------------------------------------------------------------
# 2. All 7 Filter Subfields, Range Boundaries, Pairwise 12-Combo & Sorting
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-OUT-08
@pytest.mark.atomic_ids("IDX-OUT-08")
def test_idx_out_08_filter_script_dual_prefix(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-08`: `filter.script` dual-script prefix filtering excludes `type: null`."""
    locks = indexer_golden_pair.matrix.locks
    types = indexer_golden_pair.matrix.types

    # `script_type="lock"` + `filter.script` (type prefix `0x55aa`)
    lock_key = _search_key(
        locks["empty"], "lock", "prefix", flt={"script": types["type_prefix"]}
    )
    idx_cells, _ = _check_both_cells_and_cap(
        indexer_golden_pair, indexer_asserter_pair, lock_key
    )
    assert len(idx_cells) == 3
    assert all(cell["output"]["type"] is not None for cell in idx_cells)
    assert {cell["output"]["type"]["args"] for cell in idx_cells} == {
        "0x55aa",
        "0x55aabb",
    }

    # `script_type="type"` + `filter.script` (lock prefix `0xaabb`)
    type_key = _search_key(
        types["type_prefix"], "type", "prefix", flt={"script": locks["prefix_2"]}
    )
    idx_t_cells, _ = _check_both_cells_and_cap(
        indexer_golden_pair, indexer_asserter_pair, type_key
    )
    assert len(idx_t_cells) == 2
    assert {cell["output"]["lock"]["args"] for cell in idx_t_cells} == {
        "0xaabb",
        "0xaabbcc",
    }


# TEST-MAP: IDX-OUT-09
@pytest.mark.atomic_ids("IDX-OUT-09")
def test_idx_out_09_filter_script_len_range_formula(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-09`: `filter.script_len_range` formula `0 if None else 33 + len(args)`."""
    base_script = _type_code_prefix(indexer_golden_pair, "0x")
    idx_a, rich_a = indexer_asserter_pair

    # Bounds where no cell sits on upper limit `r1` verify both `get_cells` & `capacity`.
    for bounds in (["0x0", "0x1"], [hex(33), hex(34)], [hex(53), hex(54)]):
        key = _search_key(
            base_script, "lock", "prefix", flt={"script_len_range": bounds}
        )
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        assert idx_cells
        if bounds == ["0x0", "0x1"]:
            assert all(cell["output"]["type"] is None for cell in idx_cells)

    # `[33, 53)`: `get_cells` excludes `len == 53` on BOTH backends (RocksDB capacity hits
    # `FIND-IDX-07`, separately locked in `IDX-OUT-29`; RichIndexer capacity stays exact).
    mid_key = _search_key(
        base_script, "lock", "prefix", flt={"script_len_range": [hex(33), hex(53)]}
    )
    idx_mid = idx_a.collect_all_pages(
        "get_cells", IndexerQuerySpec(mid_key, backend="indexer")
    )
    rich_mid = rich_a.assert_inv_idx_02_cells_and_capacity(
        indexer_golden_pair.oracle, IndexerQuerySpec(mid_key, backend="rich_indexer")
    )
    assert_cells_match_oracle(
        idx_mid,
        oracle_query_cells(indexer_golden_pair.oracle, mid_key, backend="indexer"),
        ordered=True,
    )
    assert_dual_backend_parity(idx_mid, rich_mid, mode="cells")
    assert idx_mid and all(
        cell["output"]["type"] is not None
        and len(bytes.fromhex(cell["output"]["type"]["args"][2:])) < 20
        for cell in idx_mid
    )

    # Equal `[53, 53)` and inverted `[53, 33)` return empty `get_cells` on BOTH backends.
    for empty_bounds in ([hex(53), hex(53)], [hex(53), hex(33)]):
        key = _search_key(
            base_script, "lock", "prefix", flt={"script_len_range": empty_bounds}
        )
        for asserter in (idx_a, rich_a):
            cells = asserter.collect_all_pages(
                "get_cells", IndexerQuerySpec(key, backend=asserter.backend)
            )
            expected = oracle_query_cells(
                indexer_golden_pair.oracle, key, backend=asserter.backend
            )
            assert not cells and not expected


# TEST-MAP: IDX-OUT-10
@pytest.mark.atomic_ids("IDX-OUT-10")
def test_idx_out_10_filter_output_data_modes_and_special_bytes(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-10`: `filter.output_data` × `prefix`/`exact`/`partial` (incl. NUL & SQL)."""
    base_script = _type_code_prefix(indexer_golden_pair, "0x")
    cases = [
        ({"output_data": "0x0102"}, 4),
        ({"output_data": "0x0102", "output_data_filter_mode": None}, 4),
        ({"output_data": "0x0102", "output_data_filter_mode": "prefix"}, 4),
        ({"output_data": "0x0102", "output_data_filter_mode": "exact"}, 2),
        ({"output_data": "0x", "output_data_filter_mode": "exact"}, 8),
        ({"output_data": "0x0102", "output_data_filter_mode": "partial"}, 5),
        ({"output_data": "0x0001", "output_data_filter_mode": "partial"}, 2),
        ({"output_data": "0x00aa00", "output_data_filter_mode": "partial"}, 1),
        # SQL wildcard bytes (`%`, `\`, `_`) match literally only the 2 seeded cells
        ({"output_data": "0x25", "output_data_filter_mode": "partial"}, 2),
        ({"output_data": "0x5c", "output_data_filter_mode": "partial"}, 2),
        ({"output_data": "0x5f", "output_data_filter_mode": "partial"}, 2),
        ({"output_data": "0x255c5f", "output_data_filter_mode": "exact"}, 2),
    ]
    for flt, min_expected in cases:
        key = _search_key(base_script, "lock", "prefix", flt=flt)
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        assert len(idx_cells) >= min_expected, f"filter={flt}: got {len(idx_cells)}"
        if flt.get("output_data") in ("0x25", "0x5c", "0x5f", "0x255c5f"):
            assert len(idx_cells) == 2


# TEST-MAP: IDX-OUT-11
@pytest.mark.atomic_ids("IDX-OUT-11")
def test_idx_out_11_data_len_and_capacity_half_open_ranges(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-11`: `output_data_len_range` & `output_capacity_range` `[lo, hi)` bounds."""
    base_script = _type_code_prefix(indexer_golden_pair, "0x")
    data_len_cases = [
        (["0x0", "0x1"], True),
        (["0x2", "0x2"], False),
        (["0x2", "0x3"], True),
        (["0x2", "0x5"], True),
        (["0x5", "0x2"], False),
    ]
    for bounds, expect_non_empty in data_len_cases:
        key = _search_key(
            base_script, "lock", "prefix", flt={"output_data_len_range": bounds}
        )
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        assert bool(idx_cells) == expect_non_empty

    # Verify 10-byte `alt_data1_typed` at `[10, 11)` vs `[2, 10)`
    alt_lock = indexer_golden_pair.matrix.locks["alt_data1"]
    hit_10, _ = _check_both_cells_and_cap(
        indexer_golden_pair,
        indexer_asserter_pair,
        _search_key(
            alt_lock, "lock", "exact", flt={"output_data_len_range": ["0xa", "0xb"]}
        ),
    )
    miss_10, _ = _check_both_cells_and_cap(
        indexer_golden_pair,
        indexer_asserter_pair,
        _search_key(
            alt_lock, "lock", "exact", flt={"output_data_len_range": ["0x2", "0xa"]}
        ),
    )
    assert len(hit_10) == 1 and not miss_10

    cap_cases = [
        ([hex(150 * _CKB), hex(200 * _CKB)], True),
        ([hex(200 * _CKB), hex(200 * _CKB + 1)], True),
        ([hex(200 * _CKB), hex(200 * _CKB)], False),
        ([hex(300 * _CKB), hex(150 * _CKB)], False),
    ]
    for bounds, expect_non_empty in cap_cases:
        key = _search_key(
            base_script, "lock", "prefix", flt={"output_capacity_range": bounds}
        )
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        assert bool(idx_cells) == expect_non_empty


# TEST-MAP: IDX-OUT-12
@pytest.mark.atomic_ids("IDX-OUT-12")
def test_idx_out_12_block_range_half_open_boundaries(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-12`: `filter.block_range` exact `[from, to)` across genesis & wave heights."""
    heights = indexer_golden_pair.matrix.wave_heights
    w1_height, w2a_height, w3_height = (
        heights["wave1"],
        heights["wave2a"],
        heights["wave3"],
    )
    assert 0 < w1_height < w2a_height < w3_height

    # Block 0 genesis live cell verification
    genesis_cell = next(
        cell
        for cell in indexer_golden_pair.oracle.live_cells.values()
        if int(cell["block_number"], 16) == 0
    )
    gen_cells, _ = _check_both_cells_and_cap(
        indexer_golden_pair,
        indexer_asserter_pair,
        _search_key(
            genesis_cell["output"]["lock"],
            "lock",
            "exact",
            flt={"block_range": ["0x0", "0x1"]},
        ),
    )
    assert gen_cells and all(c["block_number"] == "0x0" for c in gen_cells)

    base_script = _type_code_prefix(indexer_golden_pair, "0x")
    range_cases = [
        (["0x0", "0x1"], False),
        ([hex(w1_height), hex(w2a_height)], True),
        ([hex(w2a_height), hex(w2a_height + 1)], True),
        ([hex(w2a_height), hex(w2a_height)], False),
        ([hex(w3_height), hex(w1_height)], False),
        ([hex(w1_height), hex(w3_height + 100)], True),
        (
            [
                hex(indexer_golden_pair.tip_number + 1),
                hex(indexer_golden_pair.tip_number + 10),
            ],
            False,
        ),
    ]
    for bounds, expect_non_empty in range_cases:
        key = _search_key(base_script, "lock", "prefix", flt={"block_range": bounds})
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        assert bool(idx_cells) == expect_non_empty
        if bounds == [hex(w1_height), hex(w2a_height)]:
            assert all(int(c["block_number"], 16) == w1_height for c in idx_cells)
        elif bounds == [hex(w2a_height), hex(w2a_height + 1)]:
            assert all(int(c["block_number"], 16) == w2a_height for c in idx_cells)


def _build_pairwise_matrix(
    pair: IndexerGoldenPair,
) -> List[Tuple[str, Dict[str, Any], str]]:
    """Return 12 orthogonal pairwise filter combinations (10 dual-backend + 2 Rich partial)."""
    locks = pair.matrix.locks
    types = pair.matrix.types
    w1_height = pair.matrix.wave_heights["wave1"]
    w2b_height = pair.matrix.wave_heights["wave2b"]
    w3_height = pair.matrix.wave_heights["wave3"]
    all_seven_flt = {
        "script": types["type_prefix"],
        "script_len_range": [hex(35), hex(37)],
        "output_data": "0x0102",
        "output_data_filter_mode": "prefix",
        "output_data_len_range": ["0x2", "0x5"],
        "output_capacity_range": [hex(250 * _CKB), hex(350 * _CKB)],
        "block_range": [hex(w1_height), hex(w2b_height + 1)],
    }
    return [
        # 1. All 7 filter subfields ON simultaneously + lock + prefix + with_data=True + asc
        (
            "dual",
            _search_key(
                locks["empty"], "lock", "prefix", all_seven_flt, {"with_data": True}
            ),
            "asc",
        ),
        # 2. All 7 filter subfields ON simultaneously + lock + prefix + with_data=False + desc
        (
            "dual",
            _search_key(
                locks["prefix_2"], "lock", "prefix", all_seven_flt, {"with_data": False}
            ),
            "desc",
        ),
        # 3. type + prefix + filter.script(lock) + output_data(exact) + capacity + asc
        (
            "dual",
            _search_key(
                types["type_prefix"],
                "type",
                "prefix",
                {
                    "script": locks["prefix_2"],
                    "output_data": "0x0102",
                    "output_data_filter_mode": "exact",
                    "output_capacity_range": [hex(250 * _CKB), hex(260 * _CKB)],
                },
                {"with_data": True},
            ),
            "asc",
        ),
        # 4. type + exact + script_len_range(lock len) + block_range + with_data=False + desc
        (
            "dual",
            _search_key(
                types["type_prefix"],
                "type",
                "exact",
                {
                    "script_len_range": [hex(35), hex(37)],
                    "block_range": [hex(w1_height), hex(w2b_height + 1)],
                },
                {"with_data": False},
            ),
            "desc",
        ),
        # 5. lock + exact + output_data(partial, NUL) + output_data_len_range + asc
        (
            "dual",
            _search_key(
                locks["len_20"],
                "lock",
                "exact",
                {
                    "script": types["type_20b"],
                    "script_len_range": [hex(53), hex(54)],
                    "output_data": "0x000102",
                    "output_data_filter_mode": "partial",
                    "output_data_len_range": ["0x5", "0x6"],
                },
            ),
            "asc",
        ),
        # 6. lock + prefix + script_len_range=[0,1) (no type) + output_data(exact 0x) + desc
        (
            "dual",
            _search_key(
                locks["empty"],
                "lock",
                "prefix",
                {
                    "script_len_range": ["0x0", "0x1"],
                    "output_data": "0x",
                    "output_data_filter_mode": "exact",
                    "output_capacity_range": [hex(150 * _CKB), hex(260 * _CKB)],
                    "block_range": [hex(w1_height), hex(w3_height + 1)],
                },
            ),
            "desc",
        ),
        # 7. lock + exact(data1) + filter.script(type_data1) + data_len + capacity + asc
        (
            "dual",
            _search_key(
                locks["alt_data1"],
                "lock",
                "exact",
                {
                    "script": types["type_data1"],
                    "output_data": "0x001122",
                    "output_data_filter_mode": "partial",
                    "output_data_len_range": ["0xa", "0xb"],
                    "output_capacity_range": [hex(700 * _CKB), hex(800 * _CKB)],
                },
                {"with_data": True},
            ),
            "asc",
        ),
        # 8. lock + exact(page_lock) + block_range(wave3) + capacity + with_data=False + asc
        (
            "dual",
            _search_key(
                locks["page_lock"],
                "lock",
                "exact",
                {
                    "block_range": [hex(w3_height), hex(w3_height + 1)],
                    "output_capacity_range": [hex(200 * _CKB), hex(300 * _CKB)],
                    "output_data_len_range": ["0x1", "0x2"],
                },
                {"with_data": False},
            ),
            "asc",
        ),
        # 9. lock + prefix + SQL wildcards partial + script_len_range=[33,34) + desc
        (
            "dual",
            _search_key(
                locks["empty"],
                "lock",
                "prefix",
                {
                    "script_len_range": [hex(33), hex(34)],
                    "output_data": "0x255c",
                    "output_data_filter_mode": "partial",
                },
            ),
            "desc",
        ),
        # 10. Empty intersection across valid filters (tests AND short-circuit & FIND-IDX-01)
        (
            "dual",
            _search_key(
                locks["prefix_2"],
                "lock",
                "prefix",
                {
                    "script": types["type_prefix"],
                    "output_data": "0x255c5f",
                    "output_data_filter_mode": "exact",
                    "block_range": [hex(w1_height), hex(w3_height + 1)],
                },
            ),
            "asc",
        ),
        # 11. RichIndexer-only: lock + partial + all 7 filters + with_data=True + asc
        (
            "rich_only",
            _search_key(
                _type_code_prefix(pair, "0xbb"),
                "lock",
                "partial",
                all_seven_flt,
                {"with_data": True},
            ),
            "asc",
        ),
        # 12. RichIndexer-only: type + partial + filter.script + with_data=False + desc
        (
            "rich_only",
            _search_key(
                make_script(pair.matrix.contract.type_hash, "type", "0xaa"),
                "type",
                "partial",
                {
                    "script": locks["prefix_2"],
                    "output_data": "0x0203",
                    "output_data_filter_mode": "partial",
                    "block_range": [hex(w1_height), hex(w3_height + 1)],
                },
                {"with_data": False},
            ),
            "desc",
        ),
    ]


# TEST-MAP: IDX-OUT-13
@pytest.mark.atomic_ids("IDX-OUT-13")
def test_idx_out_13_pairwise_12_filter_combinations(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-13`: 12 orthogonal Pairwise filter combinations reconciled vs Chain Oracle."""
    _, rich_a = indexer_asserter_pair
    combos = _build_pairwise_matrix(indexer_golden_pair)
    assert len(combos) == 12
    non_empty_hits = 0
    empty_hits = 0
    for target, key, order in combos:
        if target == "dual":
            idx_cells, _ = _check_both_cells_and_cap(
                indexer_golden_pair, indexer_asserter_pair, key, order=order
            )
            matched = idx_cells
        else:
            spec = IndexerQuerySpec(key, order=order, backend="rich_indexer")
            matched = rich_a.assert_inv_idx_02_cells_and_capacity(
                indexer_golden_pair.oracle, spec
            )
        if matched:
            non_empty_hits += 1
        else:
            empty_hits += 1
    assert non_empty_hits >= 10 and empty_hits >= 1


# TEST-MAP: IDX-OUT-14
@pytest.mark.atomic_ids("IDX-OUT-14")
def test_idx_out_14_dual_backend_sort_order_and_empty_cursor(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-14`: RocksDB args-first vs RichIndexer id-first order & empty `"0x"` cursor."""
    idx_a, rich_a = indexer_asserter_pair
    key = _search_key(
        _type_code_prefix(indexer_golden_pair, "0xaa"),
        "lock",
        "prefix",
        flt={"output_data": "0x", "output_data_filter_mode": "exact"},
    )
    # `order_high_w1` (0xaa02, wave1) was created before `order_low_w2` (0xaa01, wave2a).
    idx_asc = idx_a.assert_inv_idx_02_cells_and_capacity(
        indexer_golden_pair.oracle,
        IndexerQuerySpec(key, order="asc", backend="indexer"),
    )
    rich_asc = rich_a.assert_inv_idx_02_cells_and_capacity(
        indexer_golden_pair.oracle,
        IndexerQuerySpec(key, order="asc", backend="rich_indexer"),
    )
    assert [c["output"]["lock"]["args"] for c in idx_asc] == ["0xaa01", "0xaa02"]
    assert [c["output"]["lock"]["args"] for c in rich_asc] == ["0xaa02", "0xaa01"]
    assert_dual_backend_parity(
        idx_asc, rich_asc, mode="cells", allowed_divergences=("FIND-IDX-14",)
    )

    idx_desc = idx_a.assert_inv_idx_02_cells_and_capacity(
        indexer_golden_pair.oracle,
        IndexerQuerySpec(key, order="desc", backend="indexer"),
    )
    rich_desc = rich_a.assert_inv_idx_02_cells_and_capacity(
        indexer_golden_pair.oracle,
        IndexerQuerySpec(key, order="desc", backend="rich_indexer"),
    )
    assert [c["output"]["lock"]["args"] for c in idx_desc] == ["0xaa02", "0xaa01"]
    assert [c["output"]["lock"]["args"] for c in rich_desc] == ["0xaa01", "0xaa02"]

    # Empty result `last_cursor` is `"0x"` on both backends.
    unmatched = _search_key(make_script(_UNMATCHED_CODE_HASH, "type", "0x"), "lock")
    idx_empty = assert_cells_page_schema(
        idx_a.rpc.get_cells(unmatched, "asc", "0xa", None), backend="indexer"
    )
    rich_empty = assert_cells_page_schema(
        rich_a.rpc.get_cells(unmatched, "asc", "0xa", None), backend="rich_indexer"
    )
    assert not idx_empty["objects"] and idx_empty["last_cursor"] == "0x"
    assert not rich_empty["objects"] and rich_empty["last_cursor"] == "0x"


# ---------------------------------------------------------------------------
# 3. get_transactions Schema, Grouping, Cellbase, FIND-IDX-03, Rich 7-Filter & IO Order
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-OUT-15
@pytest.mark.atomic_ids("IDX-OUT-15")
def test_idx_out_15_get_transactions_ungrouped_schema_and_falsy_variants(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-15`: `group_by_transaction` `false`/`null`/omitted schema & `INV-IDX-03`."""
    hist_lock = indexer_golden_pair.matrix.locks["history_lock"]
    for asserter in indexer_asserter_pair:
        key_omitted = _search_key(hist_lock, "lock", "exact")
        key_none = _search_key(
            hist_lock, "lock", "exact", extra={"group_by_transaction": None}
        )
        key_false = _search_key(
            hist_lock, "lock", "exact", extra={"group_by_transaction": False}
        )
        res_omitted = asserter.collect_all_pages(
            "get_transactions", IndexerQuerySpec(key_omitted, backend=asserter.backend)
        )
        res_none = asserter.collect_all_pages(
            "get_transactions", IndexerQuerySpec(key_none, backend=asserter.backend)
        )
        res_false = asserter.collect_all_pages(
            "get_transactions", IndexerQuerySpec(key_false, backend=asserter.backend)
        )
        assert res_omitted == res_none == res_false
        assert len(res_false) == 7
        expected = oracle_query_transactions(
            indexer_golden_pair.oracle, key_false, backend=asserter.backend
        )
        assert _flatten_ungrouped(res_false) == _flatten_ungrouped(expected)


# TEST-MAP: IDX-OUT-16
@pytest.mark.atomic_ids("IDX-OUT-16")
def test_idx_out_16_get_transactions_grouped_schema_and_lossless_merge(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-16`: `group_by_transaction=true` 4-key schema & lossless merge (`INV-IDX-03`)."""
    for lock_name in ("history_lock", "page_lock"):
        lock = indexer_golden_pair.matrix.locks[lock_name]
        spec = IndexerQuerySpec(_search_key(lock, "lock", "exact"), limit=100)
        for asserter in indexer_asserter_pair:
            grouped = asserter.assert_inv_idx_03_transactions(
                indexer_golden_pair.oracle, spec, check_ungrouped=True
            )
            ungrouped = asserter.collect_all_pages(
                "get_transactions",
                IndexerQuerySpec(
                    {**spec.search_key, "group_by_transaction": False},
                    limit=100,
                    backend=asserter.backend,
                ),
            )
            assert _flatten_grouped(grouped) == _flatten_ungrouped(ungrouped)


# TEST-MAP: IDX-OUT-17
@pytest.mark.atomic_ids("IDX-OUT-17")
def test_idx_out_17_tx_history_monotonic_bidirectional_and_cellbase(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-17`: Monotonic history, same-tx bidirectional IO, & cellbase input exclusion."""
    # 1. Cellbase (`tx_index == 0`) records ONLY `("output", "0x0")`, never `"input"`.
    cb_rec = next(
        rec
        for rec in indexer_golden_pair.oracle.tx_history
        if rec.block_number > 0 and rec.tx_index == 0 and rec.io_type == "output"
    )
    cb_key = _search_key(cb_rec.output["lock"], "lock", "exact")
    for asserter in indexer_asserter_pair:
        cb_txs = asserter.collect_all_pages(
            "get_transactions",
            IndexerQuerySpec(
                {**cb_key, "group_by_transaction": False},
                limit=100,
                backend=asserter.backend,
            ),
        )
        cb_entries = [item for item in cb_txs if item["tx_index"] == "0x0"]
        assert len(cb_entries) >= 5
        assert all(
            item["io_type"] == "output" and item["io_index"] == "0x0"
            for item in cb_entries
        )
        asserter.assert_inv_idx_03_transactions(
            indexer_golden_pair.oracle, IndexerQuerySpec(cb_key, limit=100)
        )

    # 2. Same-tx bidirectional IO (`wave2b`: 2 inputs + 2 outputs) & monotonic accumulation.
    hist_lock = indexer_golden_pair.matrix.locks["history_lock"]
    hist_key = _search_key(hist_lock, "lock", "exact")
    w1_tx = indexer_golden_pair.matrix.tx_hashes[1]
    w2b_tx = indexer_golden_pair.matrix.tx_hashes[3]
    for asserter in indexer_asserter_pair:
        grouped = asserter.assert_inv_idx_03_transactions(
            indexer_golden_pair.oracle,
            IndexerQuerySpec(hist_key, limit=100, backend=asserter.backend),
            check_ungrouped=True,
        )
        by_hash = {item["tx_hash"]: item for item in grouped}
        assert set(by_hash.keys()) == {w1_tx, w2b_tx}
        # Wave 1 spent outputs remain permanently in tx history (3 outputs).
        assert len(by_hash[w1_tx]["cells"]) == 3
        assert all(pair[0] == "output" for pair in by_hash[w1_tx]["cells"])
        # Wave 2b records 2 inputs + 2 outputs in a single tx.
        assert Counter(tuple(pair) for pair in by_hash[w2b_tx]["cells"]) == Counter(
            [("input", "0x0"), ("input", "0x1"), ("output", "0x0"), ("output", "0x1")]
        )
        # Live cells reflect only the 3 unspent cells (2 spent outputs removed from UTXO set).
        live = asserter.collect_all_pages(
            "get_cells", IndexerQuerySpec(hist_key, backend=asserter.backend)
        )
        assert len(live) == 3


# TEST-MAP: IDX-OUT-18
@pytest.mark.known_ckb_bug("FIND-IDX-03")
@pytest.mark.atomic_ids("IDX-OUT-18")
def test_idx_out_18_get_transactions_filter_script_divergence_find_idx_03(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-18` (`FIND-IDX-03` sentinel): `get_transactions` `filter.script` exact vs prefix.

    CKB source: `util/indexer/src/service.rs:507-545,616-657` (`snapshot.get` exact match) vs
    `util/rich-indexer/src/indexer_handle/async_indexer_handle/get_transactions.rs:543-622`
    (prefix range match). Once upstream aligns RocksDB `get_transactions` `filter.script` to
    prefix matching, flip the RocksDB prefix assertion to expect the `wave1` hit.
    """
    idx_a, rich_a = indexer_asserter_pair
    locks = indexer_golden_pair.matrix.locks
    types = indexer_golden_pair.matrix.types
    w1_tx = indexer_golden_pair.matrix.tx_hashes[1]

    for grouped in (False, True):
        exact_key = _search_key(
            locks["prefix_3"],
            "lock",
            "exact",
            flt={"script": types["type_prefix_ext"]},
            extra={"group_by_transaction": grouped},
        )
        prefix_key = _search_key(
            locks["prefix_3"],
            "lock",
            "exact",
            flt={"script": types["type_prefix"]},
            extra={"group_by_transaction": grouped},
        )
        # Full `filter.script.args = 0x55aabb` hits on BOTH backends.
        idx_exact = idx_a.collect_all_pages(
            "get_transactions", IndexerQuerySpec(exact_key, backend="indexer")
        )
        rich_exact = rich_a.collect_all_pages(
            "get_transactions", IndexerQuerySpec(exact_key, backend="rich_indexer")
        )
        assert [t["tx_hash"] for t in idx_exact] == [w1_tx]
        assert [t["tx_hash"] for t in rich_exact] == [w1_tx]

        # Prefix `filter.script.args = 0x55aa` misses on RocksDB, hits on RichIndexer.
        idx_prefix = idx_a.collect_all_pages(
            "get_transactions", IndexerQuerySpec(prefix_key, backend="indexer")
        )
        rich_prefix = rich_a.collect_all_pages(
            "get_transactions", IndexerQuerySpec(prefix_key, backend="rich_indexer")
        )
        assert not idx_prefix
        assert [t["tx_hash"] for t in rich_prefix] == [w1_tx]
        assert not oracle_query_transactions(
            indexer_golden_pair.oracle, prefix_key, backend="indexer"
        )
        assert (
            len(
                oracle_query_transactions(
                    indexer_golden_pair.oracle, prefix_key, backend="rich_indexer"
                )
            )
            == 1
        )


def _build_rich_tx_7_filter_cases(
    pair: IndexerGoldenPair,
) -> List[Tuple[Dict[str, Any], set, int]]:
    types = pair.matrix.types
    w1_tx = pair.matrix.tx_hashes[1]
    w2b_tx = pair.matrix.tx_hashes[3]
    w2b_height = pair.matrix.wave_heights["wave2b"]
    return [
        # `filter.script` matches wave1 output, wave2b input[0] (consumed prev output), & output[0]
        ({"script": types["type_prefix"]}, {w1_tx, w2b_tx}, 3),
        # `script_len_range = [0, 1)` matches untyped hist_spend_2 (out+in) & hist_out_1 (out)
        ({"script_len_range": ["0x0", "0x1"]}, {w1_tx, w2b_tx}, 3),
        # `output_data` exact `0x0102` matches hist_spend_1 as wave1 output AND wave2b input[0]
        (
            {"output_data": "0x0102", "output_data_filter_mode": "exact"},
            {w1_tx, w2b_tx},
            2,
        ),
        # `output_data` prefix `0x0102` matches hist_spend_1 (out+in), hist_keep, hist_out_0
        (
            {"output_data": "0x0102", "output_data_filter_mode": "prefix"},
            {w1_tx, w2b_tx},
            4,
        ),
        # `output_data` partial `0x0203` matches hist_keep (0x010203) & hist_out_0 (0x01020304)
        (
            {"output_data": "0x0203", "output_data_filter_mode": "partial"},
            {w1_tx, w2b_tx},
            2,
        ),
        # `output_data_len_range = [2, 3)` matches hist_spend_1 (out+in)
        ({"output_data_len_range": ["0x2", "0x3"]}, {w1_tx, w2b_tx}, 2),
        # `output_capacity_range = [300 CKB, 300 CKB + 1)` excludes hist_keep (350) & hist_out_1
        (
            {"output_capacity_range": [hex(300 * _CKB), hex(300 * _CKB + 1)]},
            {w1_tx, w2b_tx},
            5,
        ),
        # `block_range` filters by consuming tx height while `output_data` checks prev output
        (
            {
                "block_range": [hex(w2b_height), hex(w2b_height + 1)],
                "output_data": "0x0102",
                "output_data_filter_mode": "exact",
            },
            {w2b_tx},
            1,
        ),
    ]


# TEST-MAP: IDX-OUT-19
@pytest.mark.atomic_ids("IDX-OUT-19")
def test_idx_out_19_rich_indexer_get_transactions_all_7_filters_io(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-19`: RichIndexer `get_transactions` 7 filters apply to both input & output."""
    _, rich_a = indexer_asserter_pair
    hist_lock = indexer_golden_pair.matrix.locks["history_lock"]
    w2b_height = indexer_golden_pair.matrix.wave_heights["wave2b"]

    for flt, expected_hashes, expected_io_count in _build_rich_tx_7_filter_cases(
        indexer_golden_pair
    ):
        key = _search_key(hist_lock, "lock", "exact", flt=flt)
        spec = IndexerQuerySpec(key, limit=100, backend="rich_indexer")
        grouped = rich_a.assert_inv_idx_03_transactions(
            indexer_golden_pair.oracle, spec, check_ungrouped=True
        )
        assert {item["tx_hash"] for item in grouped} == expected_hashes
        total_ios = sum(len(item["cells"]) for item in grouped)
        assert total_ios == expected_io_count, f"flt={flt}: got {total_ios} ios"
        if flt.get("block_range") == [hex(w2b_height), hex(w2b_height + 1)]:
            assert grouped[0]["cells"] == [["input", "0x0"]]


# TEST-MAP: IDX-OUT-20
@pytest.mark.atomic_ids("IDX-OUT-20")
def test_idx_out_20_same_tx_io_ordering_dual_backend(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-20`: Same-tx IO ordering RocksDB `(io_index, io_type)` vs RichIndexer multiset."""
    idx_a, rich_a = indexer_asserter_pair
    hist_lock = indexer_golden_pair.matrix.locks["history_lock"]
    h2b = indexer_golden_pair.matrix.wave_heights["wave2b"]
    key = _search_key(
        hist_lock,
        "lock",
        "exact",
        flt={"block_range": [hex(h2b), hex(h2b + 1)]},
        extra={"group_by_transaction": False},
    )

    idx_asc = idx_a.collect_all_pages(
        "get_transactions", IndexerQuerySpec(key, order="asc", backend="indexer")
    )
    idx_desc = idx_a.collect_all_pages(
        "get_transactions", IndexerQuerySpec(key, order="desc", backend="indexer")
    )
    rich_asc = rich_a.collect_all_pages(
        "get_transactions", IndexerQuerySpec(key, order="asc", backend="rich_indexer")
    )

    # RocksDB sorts strictly by `(io_index_be, io_type)` (`input=0 < output=1`).
    expected_rocksdb_asc = [
        ("input", "0x0"),
        ("output", "0x0"),
        ("input", "0x1"),
        ("output", "0x1"),
    ]
    assert _tx_io_pairs(idx_asc) == expected_rocksdb_asc
    assert _tx_io_pairs(idx_desc) == list(reversed(expected_rocksdb_asc))

    # RichIndexer `output UNION ALL input` lacks a secondary sort guarantee,
    # yet its multiset of `(io_type, io_index)` pairs must equal RocksDB exactly.
    assert Counter(_tx_io_pairs(rich_asc)) == Counter(expected_rocksdb_asc)
    assert_dual_backend_parity(
        idx_asc, rich_asc, mode="transactions", allowed_divergences=("FIND-IDX-14",)
    )


# ---------------------------------------------------------------------------
# 4. get_cells_capacity Schema, Conservation, FIND-IDX-01, FIND-IDX-07, Dynamic & u64
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-OUT-26
@pytest.mark.atomic_ids("IDX-OUT-26")
def test_idx_out_26_get_cells_capacity_schema_and_tip_anchor(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-26`: `get_cells_capacity` exact 3-key schema & `INV-IDX-01` tip anchor."""
    page_key = _search_key(
        indexer_golden_pair.matrix.locks["page_lock"], "lock", "exact"
    )
    for asserter in indexer_asserter_pair:
        tip = asserter.assert_inv_idx_01_tip()
        cap_resp = assert_cells_capacity_schema(
            asserter.rpc.get_cells_capacity(page_key), allow_null=False
        )
        assert cap_resp is not None
        assert cap_resp["block_hash"] == tip["block_hash"]
        assert cap_resp["block_number"] == tip["block_number"]
        assert int(cap_resp["capacity"], 16) > 0


# TEST-MAP: IDX-OUT-27
@pytest.mark.atomic_ids("IDX-OUT-27")
def test_idx_out_27_capacity_conservation_across_filters(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-27`: `get_cells_capacity == sum(get_cells)` across filters (`INV-IDX-02`)."""
    locks = indexer_golden_pair.matrix.locks
    types = indexer_golden_pair.matrix.types
    w1_height = indexer_golden_pair.matrix.wave_heights["wave1"]
    w3_height = indexer_golden_pair.matrix.wave_heights["wave3"]
    dual_keys = [
        _search_key(locks["page_lock"], "lock", "exact"),
        _search_key(locks["empty"], "lock", "prefix"),
        _search_key(types["type_prefix"], "type", "prefix"),
        _search_key(locks["empty"], "lock", "prefix", {"script": types["type_prefix"]}),
        _search_key(
            locks["empty"], "lock", "prefix", {"script_len_range": [hex(33), hex(54)]}
        ),
        _search_key(
            locks["empty"],
            "lock",
            "prefix",
            {"output_data": "0x0102", "output_data_filter_mode": "partial"},
        ),
        _search_key(
            locks["empty"],
            "lock",
            "prefix",
            {"output_data_len_range": ["0x1", "0x5"]},
        ),
        _search_key(
            locks["empty"],
            "lock",
            "prefix",
            {"output_capacity_range": [hex(200 * _CKB), hex(400 * _CKB)]},
        ),
        _search_key(
            locks["empty"],
            "lock",
            "prefix",
            {"block_range": [hex(w1_height), hex(w3_height + 1)]},
        ),
    ]
    for key in dual_keys:
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        expected_sum = oracle_query_capacity(indexer_golden_pair.oracle, key)
        assert sum(int(c["output"]["capacity"], 16) for c in idx_cells) == expected_sum

    # RichIndexer `partial` mode capacity conservation
    _, rich_a = indexer_asserter_pair
    partial_key = _search_key(
        _type_code_prefix(indexer_golden_pair, "0xbb"), "lock", "partial"
    )
    rich_a.assert_inv_idx_02_cells_and_capacity(
        indexer_golden_pair.oracle,
        IndexerQuerySpec(partial_key, backend="rich_indexer"),
    )


# TEST-MAP: IDX-OUT-28
@pytest.mark.known_ckb_bug("FIND-IDX-01")
@pytest.mark.atomic_ids("IDX-OUT-28")
def test_idx_out_28_empty_capacity_divergence_find_idx_01(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-28` (`FIND-IDX-01` sentinel): Zero-match capacity `"0x0"` vs `null`.

    CKB source: `util/indexer/src/service.rs:841-852` returns `Some({capacity: 0x0, tip})`
    whereas `util/rich-indexer/.../get_cells_capacity.rs:187-195` returns `None` when SQL
    `SUM(output.capacity)` yields `NULL`. Once upstream unifies empty-match semantics,
    remove the `"FIND-IDX-01"` exception from `assert_dual_backend_parity`.
    """
    idx_a, rich_a = indexer_asserter_pair
    tip = idx_a.assert_inv_idx_01_tip()
    tip_num = indexer_golden_pair.tip_number

    zero_match_keys = [
        # 1. Non-existent script
        _search_key(
            make_script(_UNMATCHED_CODE_HASH, "type", "0xdead"), "lock", "exact"
        ),
        # 2. All-spent cell selector (`hist_spend_1` was the sole history_lock cell with `0x0102`)
        _search_key(
            indexer_golden_pair.matrix.locks["history_lock"],
            "lock",
            "exact",
            flt={"output_data": "0x0102", "output_data_filter_mode": "exact"},
        ),
        # 3. Empty `block_range` (future height & equal bounds)
        _search_key(
            indexer_golden_pair.matrix.locks["page_lock"],
            "lock",
            "exact",
            flt={"block_range": [hex(tip_num + 10), hex(tip_num + 20)]},
        ),
    ]
    for key in zero_match_keys:
        idx_cap = idx_a.rpc.get_cells_capacity(key)
        rich_cap = rich_a.rpc.get_cells_capacity(key)
        validated = assert_cells_capacity_schema(idx_cap, allow_null=False)
        assert validated == {
            "capacity": "0x0",
            "block_hash": tip["block_hash"],
            "block_number": tip["block_number"],
        }
        assert rich_cap is None
        assert_dual_backend_parity(
            idx_cap, rich_cap, mode="capacity", allowed_divergences=("FIND-IDX-01",)
        )
        with pytest.raises(AssertionError):
            assert_dual_backend_parity(idx_cap, rich_cap, mode="capacity")


def _assert_closed_len_equal_bug(
    pair: IndexerGoldenPair,
    asserters: Tuple[IndexerAsserter, IndexerAsserter],
    key: Dict[str, Any],
    target_len: int,
) -> None:
    idx_a, rich_a = asserters
    idx_cells = idx_a.collect_all_pages(
        "get_cells", IndexerQuerySpec(key, backend="indexer")
    )
    rich_cells = rich_a.collect_all_pages(
        "get_cells", IndexerQuerySpec(key, backend="rich_indexer")
    )
    assert not idx_cells and not rich_cells

    idx_cap = assert_cells_capacity_schema(
        idx_a.rpc.get_cells_capacity(key), allow_null=False
    )
    assert idx_cap is not None
    exact_len_key = _search_key(
        key["script"],
        key["script_type"],
        key.get("script_search_mode"),
        {"script_len_range": [hex(target_len), hex(target_len + 1)]},
    )
    expected_closed_sum = oracle_query_capacity(pair.oracle, exact_len_key)
    assert expected_closed_sum > 0
    # RocksDB erroneously includes `len == r1`; RichIndexer returns `None`.
    assert int(idx_cap["capacity"], 16) == expected_closed_sum
    assert rich_a.rpc.get_cells_capacity(key) is None


# TEST-MAP: IDX-OUT-29
@pytest.mark.known_ckb_bug("FIND-IDX-07")
@pytest.mark.atomic_ids("IDX-OUT-29")
def test_idx_out_29_rocksdb_capacity_script_len_range_closed_bug_find_idx_07(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-29` (`FIND-IDX-07`): RocksDB `get_cells_capacity` closed `script_len_range`.

    CKB source: `util/indexer/src/service.rs:780,790` checks `script_len > r1` (closed `[r0, r1]`),
    whereas `get_cells` (`service.rs:303,313`) checks `script_len >= r1` (half-open `[r0, r1)`).
    Once upstream changes `>` to `>=` at `service.rs:780,790`, RocksDB `get_cells_capacity` for
    `[L, L]` will return `"0x0"` and `[33, 53)` will exclude `len == 53`, restoring `INV-IDX-02`.
    """
    idx_a, rich_a = indexer_asserter_pair
    base_script = _type_code_prefix(indexer_golden_pair, "0x")
    len20_lock = indexer_golden_pair.matrix.locks["len_20"]

    for key, target_len in (
        (
            _search_key(
                base_script, "lock", "prefix", {"script_len_range": ["0x0", "0x0"]}
            ),
            0,
        ),
        (
            _search_key(
                base_script, "lock", "prefix", {"script_len_range": [hex(33), hex(33)]}
            ),
            33,
        ),
        (
            _search_key(
                len20_lock, "lock", "exact", {"script_len_range": [hex(53), hex(53)]}
            ),
            53,
        ),
    ):
        _assert_closed_len_equal_bug(
            indexer_golden_pair, indexer_asserter_pair, key, target_len
        )

    # Non-empty `[33, 53)`: RocksDB capacity erroneously includes `len == 53` (`+400 CKB`).
    mid_key = _search_key(
        base_script, "lock", "prefix", {"script_len_range": [hex(33), hex(53)]}
    )
    closed_mid_key = _search_key(
        base_script, "lock", "prefix", {"script_len_range": [hex(33), hex(54)]}
    )
    open_sum = oracle_query_capacity(indexer_golden_pair.oracle, mid_key)
    closed_sum = oracle_query_capacity(indexer_golden_pair.oracle, closed_mid_key)
    assert closed_sum - open_sum == 400 * _CKB
    assert int(idx_a.rpc.get_cells_capacity(mid_key)["capacity"], 16) == closed_sum
    assert int(rich_a.rpc.get_cells_capacity(mid_key)["capacity"], 16) == open_sum


def _spend_always_success_cell(
    mut: MutationPairState,
    input_cell: InputCell,
    dest_lock: Dict[str, str],
) -> None:
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[input_cell],
            fee=DEFAULT_TX_FEE,
            outputs=[OutputSpec(input_cell.capacity - DEFAULT_TX_FEE, dest_lock)],
            cell_deps=[mut.contract.cell_dep],
            sign=False,
        )
    )
    _commit_tx(mut.indexer_rpc, tx_dict)
    connect_and_sync_indexer_pair(mut.indexer_node, mut.rich_node)


def _assert_dyn_reconcile(
    mut: MutationPairState,
    dyn_key: Dict[str, Any],
    expected_count: int,
    expected_cap: int,
) -> None:
    oracle = scan_chain_oracle(mut.indexer_rpc)
    for backend, rpc in (("indexer", mut.indexer_rpc), ("rich_indexer", mut.rich_rpc)):
        asserter = IndexerAsserter(rpc, backend=backend)
        cells = asserter.assert_inv_idx_02_cells_and_capacity(
            oracle, IndexerQuerySpec(dyn_key, backend=backend)
        )
        assert len(cells) == expected_count
        asserter.assert_inv_idx_04_live_cell_cross_check(cells)
        cap_resp = rpc.get_cells_capacity(dyn_key)
        if expected_cap == 0 and backend == "rich_indexer":
            assert cap_resp is None
        else:
            assert int(cap_resp["capacity"], 16) == expected_cap


# TEST-MAP: IDX-OUT-30
@pytest.mark.atomic_ids("IDX-OUT-30")
def test_idx_out_30_dynamic_create_spend_capacity_and_live_cell(
    indexer_mutation_pair: MutationPairState,
) -> None:
    """`IDX-OUT-30`: Dynamic create -> spend capacity delta & `get_live_cell` (`INV-IDX-04`)."""
    mut = indexer_mutation_pair
    dyn_lock = make_script(mut.contract.data_hash, "data2", "0xd101")
    sink_lock = make_script(mut.contract.data_hash, "data2", "0xd102")
    dyn_key = _search_key(dyn_lock, "lock", "exact")
    cap_c1, cap_c2 = 200 * _CKB, 300 * _CKB

    # Initial state: 0 live cells.
    assert int(mut.indexer_rpc.get_cells_capacity(dyn_key)["capacity"], 16) == 0
    assert mut.rich_rpc.get_cells_capacity(dyn_key) is None

    # Step 1: Create C1 (200 CKB) + C2 (300 CKB) under `dyn_lock`.
    change_cap = mut.change_cell.capacity - cap_c1 - cap_c2 - DEFAULT_TX_FEE
    create_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[mut.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=[
                OutputSpec(cap_c1, dyn_lock, None, "0xc1"),
                OutputSpec(cap_c2, dyn_lock, None, "0xc2"),
                OutputSpec(change_cap, mut.change_cell.lock),
            ],
            cell_deps=[mut.dev_ctx.secp256k1_dep_group, mut.contract.cell_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    create_hash, _, _ = _commit_tx(mut.indexer_rpc, create_tx)
    mut.change_cell = make_output_cell_input(create_tx, 2)
    connect_and_sync_indexer_pair(mut.indexer_node, mut.rich_node)
    _assert_dyn_reconcile(mut, dyn_key, 2, cap_c1 + cap_c2)

    # Step 2: Spend C1 -> `sink_lock`; capacity drops by exact `cap_c1` & C1 is `"unknown"`.
    _spend_always_success_cell(mut, make_output_cell_input(create_tx, 0), sink_lock)
    _assert_dyn_reconcile(mut, dyn_key, 1, cap_c2)
    for rpc in (mut.indexer_rpc, mut.rich_rpc):
        assert rpc.get_live_cell("0x0", create_hash, True)["status"] == "unknown"

    # Step 3: Spend C2 -> `sink_lock`; fully-spent script drops to 0 / `None`.
    _spend_always_success_cell(mut, make_output_cell_input(create_tx, 1), sink_lock)
    _assert_dyn_reconcile(mut, dyn_key, 0, 0)
    for rpc in (mut.indexer_rpc, mut.rich_rpc):
        assert rpc.get_live_cell("0x1", create_hash, True)["status"] == "unknown"


# TEST-MAP: IDX-OUT-31
@pytest.mark.atomic_ids("IDX-OUT-31")
def test_idx_out_31_large_64bit_capacity_no_u32_overflow(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-OUT-31`: Multi-cell 64-bit Shannon capacity accumulation exceeds `u32::MAX`."""
    u32_max = 0xFFFFFFFF
    large_keys = [
        _search_key(_type_code_prefix(indexer_golden_pair, "0x"), "lock", "prefix"),
        _search_key(indexer_golden_pair.matrix.change_cell.lock, "lock", "exact"),
    ]
    for key in large_keys:
        idx_cells, _ = _check_both_cells_and_cap(
            indexer_golden_pair, indexer_asserter_pair, key
        )
        expected_total = oracle_query_capacity(indexer_golden_pair.oracle, key)
        assert expected_total > u32_max
        assert (
            sum(int(c["output"]["capacity"], 16) for c in idx_cells) == expected_total
        )
        for asserter in indexer_asserter_pair:
            resp = assert_cells_capacity_schema(
                asserter.rpc.get_cells_capacity(key), allow_null=False
            )
            assert resp is not None
            parsed = assert_wire_hex_uint(resp["capacity"], "capacity", max_bits=64)
            assert parsed == expected_total and parsed > u32_max


# ---------------------------------------------------------------------------
# 5. Dual-Backend Mirror Reconciliation Suite (INV-IDX-05)
# ---------------------------------------------------------------------------


def _assert_interleaved_prefix_mirror(
    pair: IndexerGoldenPair,
    asserters: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    idx_a, rich_a = asserters
    locks = pair.matrix.locks
    types = pair.matrix.types
    # Interleaved multi-args prefix queries (`0x`, `0xaa`, `0x55aa`): RocksDB groups adjacent
    # `tx_hash` entries only (splitting interleaved `wave1`), yet flattened IO multisets match.
    prefix_keys = (
        _search_key(locks["empty"], "lock", "prefix"),
        _search_key(locks["prefix_1"], "lock", "prefix"),
        _search_key(types["type_prefix"], "type", "prefix"),
    )
    for key in prefix_keys:
        idx_a.assert_inv_idx_05_dual_backend_parity(
            rich_a,
            IndexerQuerySpec(key, order="asc", limit=100, backend="indexer"),
            allowed_divergences=("FIND-IDX-14",),
            check_transactions=False,
        )
        for grouped in (False, True):
            tx_key = {**key, "group_by_transaction": grouped}
            idx_txs = idx_a.collect_all_pages(
                "get_transactions", IndexerQuerySpec(tx_key, backend="indexer")
            )
            rich_txs = rich_a.collect_all_pages(
                "get_transactions", IndexerQuerySpec(tx_key, backend="rich_indexer")
            )
            if grouped:
                assert _flatten_grouped(idx_txs) == _flatten_grouped(rich_txs)
            else:
                assert_dual_backend_parity(
                    idx_txs,
                    rich_txs,
                    mode="transactions",
                    allowed_divergences=("FIND-IDX-14",),
                )


def _assert_mirror_compatible_queries(
    pair: IndexerGoldenPair,
    asserters: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    idx_a, rich_a = asserters
    locks = pair.matrix.locks
    types = pair.matrix.types
    w1_height = pair.matrix.wave_heights["wave1"]
    w3_height = pair.matrix.wave_heights["wave3"]

    # Queries where `grouped=True` emits unique `tx_hash` on both backends.
    unique_grouped_keys = [
        (_search_key(locks["page_lock"], "lock", "exact"), ()),
        (_search_key(locks["history_lock"], "lock", "exact"), ("FIND-IDX-14",)),
        (_search_key(locks["alt_data1"], "lock", "exact"), ()),
        (_search_key(locks["alt_data2"], "lock", "exact"), ()),
        (_search_key(types["type_prefix"], "type", "exact"), ()),
        (
            _search_key(
                locks["page_lock"], "lock", "exact", extra={"with_data": False}
            ),
            (),
        ),
        (
            _search_key(
                locks["prefix_3"],
                "lock",
                "exact",
                flt={
                    "script": types["type_prefix_ext"],
                    "block_range": [hex(w1_height), hex(w3_height + 1)],
                },
            ),
            (),
        ),
    ]
    for key, divergences in unique_grouped_keys:
        spec = IndexerQuerySpec(key, order="asc", limit=100, backend="indexer")
        idx_a.assert_inv_idx_05_dual_backend_parity(
            rich_a, spec, allowed_divergences=divergences, check_transactions=True
        )
        ungrouped_key = {**key, "group_by_transaction": False}
        idx_txs = idx_a.collect_all_pages(
            "get_transactions", IndexerQuerySpec(ungrouped_key, backend="indexer")
        )
        rich_txs = rich_a.collect_all_pages(
            "get_transactions", IndexerQuerySpec(ungrouped_key, backend="rich_indexer")
        )
        assert_dual_backend_parity(
            idx_txs, rich_txs, mode="transactions", allowed_divergences=divergences
        )
    _assert_interleaved_prefix_mirror(pair, asserters)


def _assert_mirror_divergences(
    pair: IndexerGoldenPair,
    asserters: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    idx_a, rich_a = asserters
    hist_lock = pair.matrix.locks["history_lock"]

    # 1. `partial` rejected (-1200) on RocksDB vs supported on RichIndexer.
    partial_key = _search_key(_type_code_prefix(pair, "0xbb"), "lock", "partial")
    _assert_indexer_rpc_error(
        idx_a.rpc, "get_cells", [partial_key, "asc", "0xa", None], "partial"
    )
    assert rich_a.collect_all_pages(
        "get_cells", IndexerQuerySpec(partial_key, backend="rich_indexer")
    )

    # 2. `get_transactions` 4 extra filters rejected (-1200) on RocksDB vs supported on Rich.
    for flt_field, flt_val in (
        ("script_len_range", ["0x0", "0x40"]),
        ("output_data", "0x0102"),
        ("output_data_len_range", ["0x0", "0x10"]),
        ("output_capacity_range", ["0x0", hex(1_000 * _CKB)]),
    ):
        tx_flt_key = _search_key(hist_lock, "lock", "exact", {flt_field: flt_val})
        _assert_indexer_rpc_error(
            idx_a.rpc, "get_transactions", [tx_flt_key, "asc", "0xa", None], flt_field
        )
        rich_page = assert_transactions_page_schema(
            rich_a.rpc.get_transactions(tx_flt_key, "asc", "0xa", None),
            grouped=False,
            backend="rich_indexer",
        )
        assert rich_page["objects"]

    # 3. Empty `get_transactions` cursor format (`"0x"` vs 12B/8B zero, `FIND-IDX-06`).
    empty_key = _search_key(
        make_script(_UNMATCHED_CODE_HASH, "type", "0x"), "lock", "exact"
    )
    for grouped, rich_zero in ((False, "0x" + "00" * 12), (True, "0x" + "00" * 8)):
        q_key = {**empty_key, "group_by_transaction": grouped}
        idx_page = assert_transactions_page_schema(
            idx_a.rpc.get_transactions(q_key, "asc", "0xa", None),
            grouped=grouped,
            backend="indexer",
        )
        rich_page = assert_transactions_page_schema(
            rich_a.rpc.get_transactions(q_key, "asc", "0xa", None),
            grouped=grouped,
            backend="rich_indexer",
        )
        assert idx_page["last_cursor"] == "0x"
        assert rich_page["last_cursor"] == rich_zero
        assert_dual_backend_parity(
            idx_page,
            rich_page,
            mode="transactions_grouped" if grouped else "transactions",
            allowed_divergences=("FIND-IDX-06",),
        )


# TEST-MAP: IDX-ST-14
@pytest.mark.atomic_ids("IDX-ST-14")
def test_idx_st_14_dual_backend_mirror_reconciliation(
    indexer_golden_pair: IndexerGoldenPair,
    indexer_asserter_pair: Tuple[IndexerAsserter, IndexerAsserter],
) -> None:
    """`IDX-ST-14`: Full RocksDB Indexer vs SQLite RichIndexer mirror parity (`INV-IDX-05`)."""
    _assert_mirror_compatible_queries(indexer_golden_pair, indexer_asserter_pair)
    _assert_mirror_divergences(indexer_golden_pair, indexer_asserter_pair)
