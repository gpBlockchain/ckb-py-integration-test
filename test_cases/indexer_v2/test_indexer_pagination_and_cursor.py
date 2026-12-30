# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-03 / 3.B.3) pagination, grouping, cursor-tear & concurrency suite.

Covers the exact 7 atomic test points assigned to `FG-IDX-03` in
`docs/test-design/domains/indexer.md` and
`docs/test-design/rpc/indexer_and_rich_indexer.md`:
- L0 (5): `IDX-OUT-21`, `IDX-OUT-22`, `IDX-OUT-23`, `IDX-OUT-24`, `IDX-OUT-25`
- L1 (2): `IDX-ST-05`, `IDX-ST-12`

Reuses the module-scoped `indexer_golden_pair` (RocksDB `Indexer` + SQLite
`RichIndexer` synced 15-block pair) with deterministic pure-Python pagination
fixtures and zero bare `time.sleep()` calls.
"""

from collections import Counter
from dataclasses import dataclass
import struct
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
import requests

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    ChainOracleState,
    DEFAULT_TX_FEE,
    OutPointKey,
    make_script,
    scan_chain_oracle,
)
from framework.helper.tx_pool_builder import (
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    calc_tx_hash,
    make_output_cell_input,
    mine_tx_to_state,
)
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    PaginationCheckOptions,
    assert_cells_capacity_schema,
    assert_cells_page_schema,
    assert_dual_backend_parity,
    assert_indexer_tip_schema,
    assert_pagination_complete,
    assert_transactions_page_schema,
    assert_wire_hex_bytes,
    oracle_query_cells,
    oracle_query_transactions,
)
from framework.rpc import RPCClient
from test_cases.indexer_v2.conftest import (
    IndexerGoldenPair,
    connect_and_sync_indexer_pair,
    wait_for_indexer_tip,
)

pytestmark = [pytest.mark.domain_indexer]

BACKENDS: Tuple[str, str] = ("indexer", "rich_indexer")
ALL_INDEXER_METHODS: Tuple[str, ...] = (
    "get_indexer_tip",
    "get_cells",
    "get_transactions",
    "get_cells_capacity",
)
ZERO_CURSOR_8B = "0x" + ("00" * 8)
ZERO_CURSOR_12B = "0x" + ("00" * 12)
UNMATCHED_BLOCK_RANGE: List[str] = ["0x270f", "0x2710"]  # [9999, 10000)
CONCURRENT_READER_THREADS = 8
CONCURRENT_SPEND_ROUNDS = 8
CONCURRENT_CELL_CAPACITY = 200 * SHANNON_PER_CKB


@dataclass(frozen=True)
class PaginationSuiteContext:  # pylint: disable=too-many-instance-attributes
    """Deterministic pagination & state-mutation dataset on `indexer_golden_pair`."""

    pair: IndexerGoldenPair
    oracle: ChainOracleState
    locks: Dict[str, Dict[str, str]]
    group_tx_hashes: Tuple[str, str, str]
    loop_tx_hash: str
    tear_cells: Tuple[InputCell, ...]
    conc_cells: Tuple[InputCell, ...]


@dataclass
class _BackendConcurrentMetrics:
    """Thread-safe container recording concurrent reader samples and errors."""

    lock: threading.Lock
    errors: List[str]
    tip_samples: List[Tuple[int, str]]
    capacity_samples: List[Tuple[int, int, str]]
    method_counts: Dict[str, int]
    thread_passes: List[int]


def _make_search_key(
    script: Dict[str, str],
    script_type: str = "lock",
    **extras: Any,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {
        "script": dict(script),
        "script_type": script_type,
        "script_search_mode": "exact",
    }
    key.update(extras)
    return key


def _rpc_for(pair: IndexerGoldenPair, backend: str) -> RPCClient:
    return pair.indexer_rpc if backend == "indexer" else pair.rich_rpc


def _asserter_for(pair: IndexerGoldenPair, backend: str) -> IndexerAsserter:
    return IndexerAsserter(_rpc_for(pair, backend), backend=backend)


def _cell_op_key(cell: InputCell) -> Tuple[str, str]:
    return (cell.tx_hash, hex(cell.index))


def _page_out_points(page: Dict[str, Any]) -> List[Tuple[str, str]]:
    return [
        (obj["out_point"]["tx_hash"], obj["out_point"]["index"])
        for obj in page["objects"]
    ]


def _send_and_verify_hash(rpc: RPCClient, tx_dict: Dict[str, Any]) -> str:
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    expected_hash = calc_tx_hash(tx_dict)
    assert tx_hash == expected_hash, f"tx hash mismatch: {tx_hash} != {expected_hash}"
    return tx_hash


def _submit_and_commit(rpc: RPCClient, tx_dict: Dict[str, Any]) -> str:
    tx_hash = _send_and_verify_hash(rpc, tx_dict)
    mine_tx_to_state(rpc, tx_hash, "committed")
    return tx_hash


def _build_always_success_tx(
    inputs: Sequence[InputCell],
    outputs: Sequence[OutputSpec],
    cell_dep: Dict[str, Any],
) -> Dict[str, Any]:
    return build_transfer_tx(
        TxBuildParams(
            inputs=list(inputs),
            fee=DEFAULT_TX_FEE,
            outputs=list(outputs),
            cell_deps=[cell_dep],
            sign=False,
        )
    )


def _seed_funding_split(
    pair: IndexerGoldenPair,
) -> Tuple[List[InputCell], Dict[str, Dict[str, str]]]:
    """Split `matrix.change_cell` into 5 isolated always_success funding buckets."""
    type_code = pair.matrix.contract.type_hash
    locks = {
        "page_lock": pair.matrix.locks["page_lock"],
        "tx_page_lock": make_script(type_code, "type", "0xbe02"),
        "group_lock": make_script(type_code, "type", "0xbe03"),
        "loop_lock": make_script(type_code, "type", "0xbe04"),
        "empty_lock": make_script(type_code, "type", "0xdeadbeef9999"),
        "tear_lock": make_script(type_code, "type", "0xbe05"),
        "tear_sink_lock": make_script(type_code, "type", "0xbe06"),
        "conc_lock": make_script(type_code, "type", "0xbe07"),
        "conc_sink_lock": make_script(type_code, "type", "0xbe08"),
        "unmatched_type": make_script(type_code, "type", "0xfeefee01"),
    }
    bucket_cap = 5_000 * SHANNON_PER_CKB
    bucket_specs = [
        OutputSpec(bucket_cap, make_script(type_code, "type", f"0xd0{idx:02x}"))
        for idx in range(5)
    ]
    change_cell = pair.matrix.change_cell
    change_cap = (
        change_cell.capacity - (len(bucket_specs) * bucket_cap) - DEFAULT_TX_FEE
    )
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=bucket_specs + [OutputSpec(change_cap, change_cell.lock)],
            cell_deps=[pair.matrix.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    _submit_and_commit(pair.indexer_rpc, split_tx)
    return [make_output_cell_input(split_tx, idx) for idx in range(5)], locks


def _seed_seven_single_cell_txs(
    rpc: RPCClient,
    funding: InputCell,
    target_lock: Dict[str, str],
    cell_dep: Dict[str, Any],
) -> str:
    """Create 7 distinct chained txs, each emitting exactly 1 `target_lock` cell."""
    current = funding
    last_hash = ""
    for idx in range(7):
        out_cap = (150 + idx * 10) * SHANNON_PER_CKB
        rem_cap = current.capacity - out_cap - DEFAULT_TX_FEE
        tx_dict = _build_always_success_tx(
            [current],
            [
                OutputSpec(out_cap, target_lock, None, f"0x{idx:02x}"),
                OutputSpec(rem_cap, current.lock, None, "0x"),
            ],
            cell_dep,
        )
        last_hash = _send_and_verify_hash(rpc, tx_dict)
        current = make_output_cell_input(tx_dict, 1)
    return last_hash


def _seed_funded_outputs(
    rpc: RPCClient,
    funding: InputCell,
    outputs: Sequence[OutputSpec],
    cell_dep: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], InputCell]:
    """Emit `outputs` plus change from `funding` and return `(tx_hash, tx_dict, change)`."""
    rem = funding.capacity - sum(o.capacity for o in outputs) - DEFAULT_TX_FEE
    tx_dict = _build_always_success_tx(
        [funding], list(outputs) + [OutputSpec(rem, funding.lock)], cell_dep
    )
    tx_hash = _send_and_verify_hash(rpc, tx_dict)
    return tx_hash, tx_dict, make_output_cell_input(tx_dict, len(outputs))


def _seed_three_grouped_txs(
    rpc: RPCClient,
    funding: InputCell,
    group_lock: Dict[str, str],
    cell_dep: Dict[str, Any],
) -> Tuple[str, str, str]:
    """Create 3 txs for `IDX-OUT-22`: tx1 (5 outs), tx2 (2 outs), tx3 (1 in + 1 out)."""
    ckb = SHANNON_PER_CKB
    tx1_outs = [
        OutputSpec((150 + idx * 10) * ckb, group_lock, None, f"0x1{idx}")
        for idx in range(5)
    ]
    tx1_hash, _, tx1_change = _seed_funded_outputs(rpc, funding, tx1_outs, cell_dep)
    tx2_outs = [
        OutputSpec(200 * ckb, group_lock, None, "0x20"),
        OutputSpec(210 * ckb, group_lock, None, "0x21"),
    ]
    tx2_hash, tx2_dict, _ = _seed_funded_outputs(rpc, tx1_change, tx2_outs, cell_dep)
    tx3_in = make_output_cell_input(tx2_dict, 0)
    tx3 = _build_always_success_tx(
        [tx3_in],
        [OutputSpec(tx3_in.capacity - DEFAULT_TX_FEE, group_lock, None, "0x30")],
        cell_dep,
    )
    return tx1_hash, tx2_hash, _send_and_verify_hash(rpc, tx3)


def _seed_labeled_cells(
    rpc: RPCClient,
    funding: InputCell,
    outputs: Sequence[OutputSpec],
    cell_dep: Dict[str, Any],
) -> Tuple[str, Tuple[InputCell, ...]]:
    tx_hash, tx_dict, _ = _seed_funded_outputs(rpc, funding, outputs, cell_dep)
    cells = tuple(make_output_cell_input(tx_dict, idx) for idx in range(len(outputs)))
    return tx_hash, cells


@pytest.fixture(scope="module", name="pagination_ctx")
def fixture_pagination_ctx(
    indexer_golden_pair: IndexerGoldenPair,
) -> PaginationSuiteContext:
    """Module-scoped pagination, cursor-tear, and concurrency dataset on both backends."""
    rpc = indexer_golden_pair.indexer_rpc
    dep = indexer_golden_pair.matrix.contract.cell_dep
    buckets, locks = _seed_funding_split(indexer_golden_pair)
    ckb = SHANNON_PER_CKB

    tx_page_tail = _seed_seven_single_cell_txs(
        rpc, buckets[0], locks["tx_page_lock"], dep
    )
    group_hashes = _seed_three_grouped_txs(rpc, buckets[1], locks["group_lock"], dep)
    loop_hash, _ = _seed_labeled_cells(
        rpc,
        buckets[2],
        [
            OutputSpec((150 + idx * 10) * ckb, locks["loop_lock"], None, f"0x4{idx}")
            for idx in range(5)
        ],
        dep,
    )
    tear_hash, tear_cells = _seed_labeled_cells(
        rpc,
        buckets[3],
        [
            OutputSpec((150 + idx * 10) * ckb, locks["tear_lock"], None, f"0x5{idx}")
            for idx in range(4)
        ],
        dep,
    )
    conc_hash, conc_cells = _seed_labeled_cells(
        rpc,
        buckets[4],
        [
            OutputSpec(CONCURRENT_CELL_CAPACITY, locks["conc_lock"], None, f"0x6{idx}")
            for idx in range(CONCURRENT_SPEND_ROUNDS + 1)
        ],
        dep,
    )
    for tail_hash in (tx_page_tail, group_hashes[2], loop_hash, tear_hash, conc_hash):
        mine_tx_to_state(rpc, tail_hash, "committed")

    tip_num, _ = connect_and_sync_indexer_pair(
        indexer_golden_pair.indexer_node, indexer_golden_pair.rich_node
    )
    return PaginationSuiteContext(
        pair=indexer_golden_pair,
        oracle=scan_chain_oracle(rpc, max_height=tip_num),
        locks=locks,
        group_tx_hashes=group_hashes,
        loop_tx_hash=loop_hash,
        tear_cells=tear_cells,
        conc_cells=conc_cells,
    )


def _fetch_all_pages_raw(
    rpc: RPCClient,
    method: str,
    spec: IndexerQuerySpec,
    max_pages: int = 30,
) -> List[Dict[str, Any]]:
    """Collect raw pagination pages until an empty `objects` page is returned."""
    pages: List[Dict[str, Any]] = []
    after: Optional[str] = None
    grouped = method == "get_transactions" and bool(
        spec.search_key.get("group_by_transaction", False)
    )
    for _ in range(max_pages):
        raw = getattr(rpc, method)(spec.search_key, spec.order, hex(spec.limit), after)
        page = (
            assert_cells_page_schema(raw, backend=spec.backend)
            if method == "get_cells"
            else assert_transactions_page_schema(
                raw, grouped=grouped, backend=spec.backend
            )
        )
        pages.append(page)
        if not page["objects"]:
            return pages
        after = page["last_cursor"]
    raise AssertionError(
        f"{method} ({spec.backend}) did not terminate within {max_pages} pages"
    )


def _verify_short_page_terminates(
    rpc: RPCClient,
    method: str,
    spec: IndexerQuerySpec,
    expected_total: int,
) -> None:
    """Assert `limit = M + 5` returns all M items in 1 short page followed by empty."""
    pages = _fetch_all_pages_raw(rpc, method, spec)
    assert len(pages) == 2, (
        f"Expected 1 short page + 1 empty page for limit={spec.limit}, "
        f"got {len(pages)}"
    )
    assert len(pages[0]["objects"]) == expected_total < spec.limit
    assert pages[1]["objects"] == []


# ---------------------------------------------------------------------------
# L0 Smoke Suite (5 atomic points: IDX-OUT-21 .. IDX-OUT-25)
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-OUT-21
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("IDX-OUT-21")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_out_21_multi_page_traversal_asc_desc_and_limits(
    pagination_ctx: PaginationSuiteContext,
    backend: str,
) -> None:
    """IDX-OUT-21: Multi-page traversal (`asc`/`desc` x `limit=1,2,3,M,M+5`) for both RPCs.

    Verifies `INV-IDX-06` on `get_cells` (`page_lock`, M = 7) and `get_transactions`
    (`tx_page_lock`, M = 7, grouped=True/False; plus RocksDB ungrouped on `page_lock`):
    concatenated pages match single-page `limit=M+5`, zero duplicates/omissions,
    exact `desc == reversed(asc)`, and short page (`len < limit`) followed by empty.
    """
    asserter = _asserter_for(pagination_ctx.pair, backend)
    rpc = _rpc_for(pagination_ctx.pair, backend)

    cells_key = _make_search_key(pagination_ctx.locks["page_lock"])
    cell_count = len(
        oracle_query_cells(
            pagination_ctx.oracle, cells_key, order="asc", backend=backend
        )
    )
    assert cell_count >= 7, f"Expected M >= 7 live cells, got {cell_count}"
    asserter.assert_inv_idx_06_pagination_invariants(
        "get_cells",
        IndexerQuerySpec(cells_key, backend=backend),
        limits=(1, 2, 3, cell_count, cell_count + 5),
        oracle=pagination_ctx.oracle,
    )
    for order in ("asc", "desc"):
        _verify_short_page_terminates(
            rpc,
            "get_cells",
            IndexerQuerySpec(cells_key, order, cell_count + 5, backend),
            cell_count,
        )

    for grouped in (True, False):
        tx_key = _make_search_key(
            pagination_ctx.locks["tx_page_lock"], group_by_transaction=grouped
        )
        tx_count = len(
            oracle_query_transactions(
                pagination_ctx.oracle, tx_key, backend=backend, order="asc"
            )
        )
        assert tx_count >= 7, f"Expected M >= 7 tx records, got {tx_count}"
        asserter.assert_inv_idx_06_pagination_invariants(
            "get_transactions",
            IndexerQuerySpec(tx_key, backend=backend),
            limits=(1, 2, 3, tx_count, tx_count + 5),
            oracle=pagination_ctx.oracle,
        )
        for order in ("asc", "desc"):
            _verify_short_page_terminates(
                rpc,
                "get_transactions",
                IndexerQuerySpec(tx_key, order, tx_count + 5, backend),
                tx_count,
            )

    if backend == "indexer":
        page_tx_key = _make_search_key(
            pagination_ctx.locks["page_lock"], group_by_transaction=False
        )
        asserter.assert_inv_idx_06_pagination_invariants(
            "get_transactions",
            IndexerQuerySpec(page_tx_key, backend=backend),
            limits=(1, 2, 3, 7, 12),
            oracle=pagination_ctx.oracle,
        )


# TEST-MAP: IDX-OUT-22
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("IDX-OUT-22")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_out_22_grouped_transactions_cross_page_intact_grouping(
    pagination_ctx: PaginationSuiteContext,
    backend: str,
) -> None:
    """IDX-OUT-22: `get_transactions(grouped=true)` counts by tx without splitting 5-cell tx.

    Dataset (`group_lock`): tx1 has 5 outputs, tx2 has 2 outputs, tx3 has 1 input + 1 output.
    Verifies `limit=1` (3 single-tx pages + empty page 4) and `limit=2` ([2, 1, 0]) in both
    `asc` and `desc` on both backends, plus `INV-IDX-03` / `INV-IDX-06` oracle reconciliation.
    """
    rpc = _rpc_for(pagination_ctx.pair, backend)
    asserter = _asserter_for(pagination_ctx.pair, backend)
    tx1_hash, tx2_hash, tx3_hash = pagination_ctx.group_tx_hashes
    expected_cells_by_tx = {
        tx1_hash: Counter(("output", hex(idx)) for idx in range(5)),
        tx2_hash: Counter([("output", "0x0"), ("output", "0x1")]),
        tx3_hash: Counter([("input", "0x0"), ("output", "0x0")]),
    }
    search_key = _make_search_key(
        pagination_ctx.locks["group_lock"], group_by_transaction=True
    )

    asc_lim1 = _fetch_all_pages_raw(
        rpc, "get_transactions", IndexerQuerySpec(search_key, "asc", 1, backend)
    )
    assert [len(page["objects"]) for page in asc_lim1] == [1, 1, 1, 0]
    for page, exp_hash in zip(asc_lim1[:3], (tx1_hash, tx2_hash, tx3_hash)):
        entry = page["objects"][0]
        assert entry["tx_hash"] == exp_hash
        assert Counter(tuple(pair) for pair in entry["cells"]) == (
            expected_cells_by_tx[exp_hash]
        )

    asc_lim2 = _fetch_all_pages_raw(
        rpc, "get_transactions", IndexerQuerySpec(search_key, "asc", 2, backend)
    )
    assert [len(page["objects"]) for page in asc_lim2] == [2, 1, 0]
    assert [obj["tx_hash"] for obj in asc_lim2[0]["objects"]] == [tx1_hash, tx2_hash]
    assert len(asc_lim2[0]["objects"][0]["cells"]) == 5
    assert [obj["tx_hash"] for obj in asc_lim2[1]["objects"]] == [tx3_hash]

    asserter.assert_inv_idx_06_pagination_invariants(
        "get_transactions",
        IndexerQuerySpec(search_key, backend=backend),
        limits=(1, 2, 3, 5),
        oracle=pagination_ctx.oracle,
    )
    asserter.assert_inv_idx_03_transactions(
        pagination_ctx.oracle,
        IndexerQuerySpec(search_key, "asc", 2, backend),
        check_ungrouped=(backend == "indexer"),
    )


def _assert_find_idx_02_case(
    pair: IndexerGoldenPair,
    page_lock: Dict[str, str],
    flt: Dict[str, Any],
    order: str,
) -> None:
    """Assert RocksDB grouped=true filtered empty cursor bug + controls for one case."""
    grouped_key = _make_search_key(page_lock, group_by_transaction=True, filter=flt)
    grouped_resp = assert_transactions_page_schema(
        pair.indexer_rpc.get_transactions(grouped_key, order, "0x10", None),
        grouped=True,
        backend="indexer",
    )
    assert grouped_resp["objects"] == []
    raw_cursor = assert_wire_hex_bytes(grouped_resp["last_cursor"], "FIND-IDX-02")
    assert len(raw_cursor) > 0, (
        f"FIND-IDX-02 ({order}): expected non-empty cursor from RocksDB grouped=true "
        f"filtered empty result, got '0x'"
    )
    assert (
        raw_cursor[0] == 128
    ), f"Expected RocksDB TxLockScript prefix byte 128 (0x80), got {raw_cursor[0]}"

    followup = assert_transactions_page_schema(
        pair.indexer_rpc.get_transactions(
            grouped_key, order, "0x10", grouped_resp["last_cursor"]
        ),
        grouped=True,
        backend="indexer",
    )
    assert followup["objects"] == []

    ungrouped_key = _make_search_key(page_lock, group_by_transaction=False, filter=flt)
    ungrouped_resp = assert_transactions_page_schema(
        pair.indexer_rpc.get_transactions(ungrouped_key, order, "0x10", None),
        grouped=False,
        backend="indexer",
    )
    assert ungrouped_resp["objects"] == [] and ungrouped_resp["last_cursor"] == "0x"

    rich_grouped = assert_transactions_page_schema(
        pair.rich_rpc.get_transactions(grouped_key, order, "0x10", None),
        grouped=True,
        backend="rich_indexer",
    )
    assert (
        rich_grouped["objects"] == [] and rich_grouped["last_cursor"] == ZERO_CURSOR_8B
    )
    assert_dual_backend_parity(
        grouped_resp,
        rich_grouped,
        mode="transactions_grouped",
        allowed_divergences=("FIND-IDX-02", "FIND-IDX-06"),
    )


# TEST-MAP: IDX-OUT-23
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("IDX-OUT-23")
@pytest.mark.known_ckb_bug("FIND-IDX-02")
def test_idx_out_23_rocksdb_grouped_filtered_empty_returns_non_empty_cursor(
    pagination_ctx: PaginationSuiteContext,
) -> None:
    """IDX-OUT-23 / FIND-IDX-02: RocksDB `get_transactions(grouped=true)` filtered empty cursor.

    Upstream CKB source reference:
    - `util/indexer/src/service.rs:485,507-551`: assigns `last_key = key.to_vec()` BEFORE
      checking `filter_block_range` / `filter_script`, so filtered-out empty results still
      return a non-empty `last_cursor` pointing to the last scanned `TxLockScript` key.
    - Post-fix expectation: once CKB moves `last_key` update after filter predicates,
      `resp["last_cursor"]` must equal `"0x"` whenever `resp["objects"] == []`.
    """
    filter_cases = (
        {"block_range": UNMATCHED_BLOCK_RANGE},
        {"script": pagination_ctx.locks["unmatched_type"]},
    )
    for flt in filter_cases:
        for order in ("asc", "desc"):
            _assert_find_idx_02_case(
                pagination_ctx.pair, pagination_ctx.locks["page_lock"], flt, order
            )

    never_seen_key = _make_search_key(
        pagination_ctx.locks["empty_lock"], group_by_transaction=True
    )
    never_seen_resp = assert_transactions_page_schema(
        pagination_ctx.pair.indexer_rpc.get_transactions(
            never_seen_key, "asc", "0x10", None
        ),
        grouped=True,
        backend="indexer",
    )
    assert never_seen_resp["objects"] == [] and never_seen_resp["last_cursor"] == "0x"


# TEST-MAP: IDX-OUT-24
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("IDX-OUT-24")
@pytest.mark.known_ckb_bug("FIND-IDX-06")
def test_idx_out_24_rich_indexer_empty_tx_zero_cursors_vs_rocksdb(
    pagination_ctx: PaginationSuiteContext,
) -> None:
    """IDX-OUT-24 / FIND-IDX-06: RichIndexer empty `get_transactions` returns 12B / 8B zeros.

    Upstream CKB source reference:
    - `util/rich-indexer/src/indexer_handle/async_indexer_handle/get_transactions.rs:44-54,
      91-98,111-139`: serializes zero `(tx_id=0, offset=0)` (12B) for `grouped=false` and
      `tx_id=0` (8B) for `grouped=true` on empty results, while RocksDB `Indexer` and
      `RichIndexer.get_cells` return `"0x"`.
    - Post-fix expectation: empty `get_transactions` returns `last_cursor == "0x"` on both
      backends regardless of `group_by_transaction`.
    """
    idx_rpc = pagination_ctx.pair.indexer_rpc
    rich_rpc = pagination_ctx.pair.rich_rpc
    empty_lock = pagination_ctx.locks["empty_lock"]

    for order in ("asc", "desc"):
        for grouped, expected_zero, mode in (
            (False, ZERO_CURSOR_12B, "transactions"),
            (True, ZERO_CURSOR_8B, "transactions_grouped"),
        ):
            tx_key = _make_search_key(empty_lock, group_by_transaction=grouped)
            rich_resp = assert_transactions_page_schema(
                rich_rpc.get_transactions(tx_key, order, "0x10", None),
                grouped=grouped,
                backend="rich_indexer",
            )
            idx_resp = assert_transactions_page_schema(
                idx_rpc.get_transactions(tx_key, order, "0x10", None),
                grouped=grouped,
                backend="indexer",
            )
            assert rich_resp["objects"] == []
            assert rich_resp["last_cursor"] == expected_zero
            assert rich_resp["last_cursor"] != "0x"
            assert idx_resp["objects"] == [] and idx_resp["last_cursor"] == "0x"
            assert_dual_backend_parity(
                idx_resp, rich_resp, mode=mode, allowed_divergences=("FIND-IDX-06",)
            )

        cells_key = _make_search_key(empty_lock)
        for backend in BACKENDS:
            cells_resp = assert_cells_page_schema(
                _rpc_for(pagination_ctx.pair, backend).get_cells(
                    cells_key, order, "0x10", None
                ),
                backend=backend,
            )
            assert cells_resp["objects"] == [] and cells_resp["last_cursor"] == "0x"


def _assert_find_idx_04_rich_loop(
    rich_rpc: RPCClient,
    ungrp_key: Dict[str, Any],
    expected_ungrp: List[Dict[str, Any]],
) -> None:
    """Step 3 bounded pages on RichIndexer to prove `(tx_id, 2)` cursor loop & guardrail."""
    page1 = assert_transactions_page_schema(
        rich_rpc.get_transactions(ungrp_key, "asc", "0x2", None),
        grouped=False,
        backend="rich_indexer",
    )
    page2 = assert_transactions_page_schema(
        rich_rpc.get_transactions(ungrp_key, "asc", "0x2", page1["last_cursor"]),
        grouped=False,
        backend="rich_indexer",
    )
    page3 = assert_transactions_page_schema(
        rich_rpc.get_transactions(ungrp_key, "asc", "0x2", page2["last_cursor"]),
        grouped=False,
        backend="rich_indexer",
    )
    assert [len(page["objects"]) for page in (page1, page2, page3)] == [2, 2, 2]

    tx_id_1, offset_1 = struct.unpack("<qi", bytes.fromhex(page1["last_cursor"][2:]))
    tx_id_2, offset_2 = struct.unpack("<qi", bytes.fromhex(page2["last_cursor"][2:]))
    assert tx_id_1 > 0 and offset_1 == 2
    assert (tx_id_2, offset_2) == (
        tx_id_1,
        2,
    ), f"FIND-IDX-04 expected offset reset to 2 on same tx_id, got ({tx_id_2}, {offset_2})"
    assert page2["last_cursor"] == page1["last_cursor"] == page3["last_cursor"]
    assert page3["objects"] == page2["objects"]
    target_tx_hash = expected_ungrp[0]["tx_hash"]
    expected_io_set = {
        (entry["tx_hash"], entry["io_type"], entry["io_index"])
        for entry in expected_ungrp
    }
    assert expected_io_set == {(target_tx_hash, "output", hex(idx)) for idx in range(5)}

    visited = set()
    for obj in page1["objects"] + page2["objects"]:
        assert obj["tx_hash"] == target_tx_hash
        assert obj["io_type"] == "output"
        assert int(obj["io_index"], 16) in range(5)
        visited.add((obj["tx_hash"], obj["io_type"], obj["io_index"]))
    assert len(visited) == 4, "First 2 pages should visit 4 distinct cells out of 5"
    assert visited < expected_io_set

    with pytest.raises(AssertionError, match="cursor loop"):
        assert_pagination_complete(
            lambda cur: rich_rpc.get_transactions(ungrp_key, "asc", "0x2", cur),
            expected_ungrp,
            max_pages=5,
            page_options=PaginationCheckOptions(
                limit=2,
                backend="rich_indexer",
                method="get_transactions",
                grouped=False,
                ordered=False,
            ),
        )


# TEST-MAP: IDX-OUT-25
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("IDX-OUT-25")
@pytest.mark.known_ckb_bug("FIND-IDX-04")
def test_idx_out_25_rich_indexer_ungrouped_multi_page_cursor_loop(
    pagination_ctx: PaginationSuiteContext,
) -> None:
    """IDX-OUT-25 / FIND-IDX-04: RichIndexer `get_transactions(grouped=false)` cursor loop.

    Upstream CKB source reference:
    - `util/rich-indexer/src/indexer_handle/async_indexer_handle/get_transactions.rs:66-94,
      169-182`: resets `count = 0` per page without adding incoming cursor `offset` when
      staying on the same `tx_id`, causing a 5-cell tx with `limit=2` to repeat `(tx_id, 2)`
      indefinitely from page 2 onward.
    - Post-fix expectation: page 2 returns `(tx_id, 4)`, page 3 returns the 5th cell, and
      page 4 returns `objects == []` (matching RocksDB `Indexer`).
    """
    rich_rpc = pagination_ctx.pair.rich_rpc
    idx_rpc = pagination_ctx.pair.indexer_rpc
    loop_lock = pagination_ctx.locks["loop_lock"]
    ungrp_key = _make_search_key(loop_lock, group_by_transaction=False)

    expected_ungrp = oracle_query_transactions(
        pagination_ctx.oracle, ungrp_key, backend="indexer", order="asc"
    )
    assert len(expected_ungrp) == 5
    _assert_find_idx_04_rich_loop(rich_rpc, ungrp_key, expected_ungrp)

    # Control A: RocksDB Indexer finishes all 5 cells cleanly in 3 pages + empty page.
    idx_pages = _fetch_all_pages_raw(
        idx_rpc,
        "get_transactions",
        IndexerQuerySpec(ungrp_key, "asc", 2, "indexer"),
    )
    assert [len(page["objects"]) for page in idx_pages] == [2, 2, 1, 0]
    assert_pagination_complete(
        lambda cur: idx_rpc.get_transactions(ungrp_key, "asc", "0x2", cur),
        expected_ungrp,
        max_pages=10,
        page_options=PaginationCheckOptions(
            limit=2,
            backend="indexer",
            method="get_transactions",
            grouped=False,
            ordered=True,
        ),
    )

    # Control B: RichIndexer grouped=true returns all 5 cells intact without looping.
    grp_key = _make_search_key(loop_lock, group_by_transaction=True)
    rich_grp_pages = _fetch_all_pages_raw(
        rich_rpc,
        "get_transactions",
        IndexerQuerySpec(grp_key, "asc", 2, "rich_indexer"),
    )
    assert [len(page["objects"]) for page in rich_grp_pages] == [1, 0]
    grp_entry = rich_grp_pages[0]["objects"][0]
    assert grp_entry["tx_hash"] == pagination_ctx.loop_tx_hash
    assert Counter(tuple(pair) for pair in grp_entry["cells"]) == Counter(
        ("output", hex(idx)) for idx in range(5)
    )


# ---------------------------------------------------------------------------
# L1 Core Suite (2 atomic points: IDX-ST-05, IDX-ST-12)
# ---------------------------------------------------------------------------


def _assert_find_idx_10_page2_divergence(
    pair: IndexerGoldenPair,
    search_key: Dict[str, Any],
    saved_cursors: Tuple[str, str],
    remaining_ops: Tuple[Tuple[str, str], Tuple[str, str]],
) -> None:
    """Assert RocksDB skips C3 -> [C4] while RichIndexer losslessly returns [C3, C4]."""
    cursor_idx_c2, cursor_rich_c2 = saved_cursors
    op_c3, op_c4 = remaining_ops

    p2_idx = assert_cells_page_schema(
        pair.indexer_rpc.get_cells(search_key, "asc", "0x2", cursor_idx_c2),
        backend="indexer",
    )
    assert _page_out_points(p2_idx) == [op_c4], (
        f"FIND-IDX-10 expected RocksDB to skip C3 and return only [C4], "
        f"got {_page_out_points(p2_idx)}"
    )
    p3_idx = assert_cells_page_schema(
        pair.indexer_rpc.get_cells(search_key, "asc", "0x2", p2_idx["last_cursor"]),
        backend="indexer",
    )
    assert p3_idx["objects"] == []

    p2_rich = assert_cells_page_schema(
        pair.rich_rpc.get_cells(search_key, "asc", "0x2", cursor_rich_c2),
        backend="rich_indexer",
    )
    assert _page_out_points(p2_rich) == [
        op_c3,
        op_c4,
    ], f"RichIndexer must losslessly return [C3, C4], got {_page_out_points(p2_rich)}"
    p3_rich = assert_cells_page_schema(
        pair.rich_rpc.get_cells(search_key, "asc", "0x2", p2_rich["last_cursor"]),
        backend="rich_indexer",
    )
    assert p3_rich["objects"] == []


# TEST-MAP: IDX-ST-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-05")
@pytest.mark.known_ckb_bug("FIND-IDX-10")
def test_idx_st_05_mid_pagination_spend_cursor_cell_skip_divergence(
    pagination_ctx: PaginationSuiteContext,
) -> None:
    """IDX-ST-05 / FIND-IDX-10: Mid-pagination spend of cursor cell C2 causes RocksDB skip.

    Upstream CKB source reference:
    - `util/indexer/src/service.rs:880-899`: `IteratorMode::From(cursor_key, dir).skip(1)`
      seeks to `C3` after `C2` is deleted and `.skip(1)` drops `C3`, returning `[C4]`.
    - `util/rich-indexer/src/indexer_handle/async_indexer_handle/get_cells.rs:137-143`:
      `WHERE output.id > after` never skips `C3`, returning `[C3, C4]`.
    - Post-fix expectation: RocksDB checks exact cursor-key equality before skipping and
      returns `[C3, C4]` identically to `RichIndexer`.
    """
    pair = pagination_ctx.pair
    cell_1, cell_2, cell_3, cell_4 = pagination_ctx.tear_cells
    search_key = _make_search_key(pagination_ctx.locks["tear_lock"])

    p1_idx = assert_cells_page_schema(
        pair.indexer_rpc.get_cells(search_key, "asc", "0x2", None), backend="indexer"
    )
    p1_rich = assert_cells_page_schema(
        pair.rich_rpc.get_cells(search_key, "asc", "0x2", None), backend="rich_indexer"
    )
    expected_p1 = [_cell_op_key(cell_1), _cell_op_key(cell_2)]
    assert _page_out_points(p1_idx) == expected_p1
    assert _page_out_points(p1_rich) == expected_p1

    spend_c2_tx = _build_always_success_tx(
        [cell_2],
        [
            OutputSpec(
                cell_2.capacity - DEFAULT_TX_FEE,
                pagination_ctx.locks["tear_sink_lock"],
                None,
                "0x",
            )
        ],
        pair.matrix.contract.cell_dep,
    )
    _submit_and_commit(pair.indexer_rpc, spend_c2_tx)
    connect_and_sync_indexer_pair(pair.indexer_node, pair.rich_node)

    live_c2 = pair.indexer_rpc.get_live_cell(hex(cell_2.index), cell_2.tx_hash, False)
    assert live_c2["status"] == "unknown"
    expected_live = [_cell_op_key(cell_1), _cell_op_key(cell_3), _cell_op_key(cell_4)]
    for backend in BACKENDS:
        fresh = assert_cells_page_schema(
            _rpc_for(pair, backend).get_cells(search_key, "asc", "0x10", None),
            backend=backend,
        )
        assert _page_out_points(fresh) == expected_live

    _assert_find_idx_10_page2_divergence(
        pair,
        search_key,
        (p1_idx["last_cursor"], p1_rich["last_cursor"]),
        (_cell_op_key(cell_3), _cell_op_key(cell_4)),
    )


def _assert_rpc_ok(resp: Dict[str, Any], label: str) -> Any:
    assert "error" not in resp, f"{label} returned JSON-RPC error: {resp!r}"
    return resp.get("result")


def _run_reader_pass(
    client: RPCClient,
    backend: str,
    conc_lock: Dict[str, str],
    prev_tip: int,
) -> Tuple[int, Tuple[int, str], Tuple[int, int, str]]:
    """Execute one 4-RPC read pass and return updated tip & validated samples."""
    tip = assert_indexer_tip_schema(
        _assert_rpc_ok(
            client.call_full("get_indexer_tip", [], timeout=10),
            f"{backend}.get_indexer_tip",
        ),
        allow_null=False,
    )
    assert tip is not None
    tip_num = int(tip["block_number"], 16)
    assert tip_num >= prev_tip, f"{backend} tip regressed: {tip_num} < {prev_tip}"

    cells_key = _make_search_key(conc_lock)
    cells_page = assert_cells_page_schema(
        _assert_rpc_ok(
            client.call_full("get_cells", [cells_key, "asc", "0x4"], timeout=10),
            f"{backend}.get_cells",
        ),
        backend=backend,
    )
    ops = _page_out_points(cells_page)
    assert len(ops) == len(set(ops)), f"{backend} duplicate out_point: {ops!r}"
    assert all(cell["output"]["lock"] == conc_lock for cell in cells_page["objects"])

    tx_key = _make_search_key(conc_lock, group_by_transaction=True)
    assert_transactions_page_schema(
        _assert_rpc_ok(
            client.call_full("get_transactions", [tx_key, "asc", "0x4"], timeout=10),
            f"{backend}.get_transactions",
        ),
        grouped=True,
        backend=backend,
    )

    cap = assert_cells_capacity_schema(
        _assert_rpc_ok(
            client.call_full("get_cells_capacity", [cells_key], timeout=10),
            f"{backend}.get_cells_capacity",
        ),
        allow_null=False,
    )
    assert cap is not None
    cap_sample = (
        int(cap["capacity"], 16),
        int(cap["block_number"], 16),
        cap["block_hash"],
    )
    return tip_num, (tip_num, tip["block_hash"]), cap_sample


def _record_reader_pass(
    metrics: _BackendConcurrentMetrics,
    tip_sample: Tuple[int, str],
    cap_sample: Tuple[int, int, str],
) -> None:
    with metrics.lock:
        metrics.tip_samples.append(tip_sample)
        metrics.capacity_samples.append(cap_sample)
        for method in ALL_INDEXER_METHODS:
            metrics.method_counts[method] += 1


def _reader_worker(
    worker_args: Tuple[str, str, int, Dict[str, str]],
    sync_objs: Tuple[threading.Barrier, threading.Event],
    metrics: _BackendConcurrentMetrics,
) -> None:
    """Concurrent reader thread hammering all 4 indexer RPCs until `stop_event`."""
    node_url, backend, thread_idx, conc_lock = worker_args
    client, prev_tip, passes = RPCClient(node_url), 0, 0
    try:
        sync_objs[0].wait(timeout=15.0)
        while not sync_objs[1].is_set() or passes == 0:
            prev_tip, tip_sample, cap_sample = _run_reader_pass(
                client, backend, conc_lock, prev_tip
            )
            passes += 1
            _record_reader_pass(metrics, tip_sample, cap_sample)
    except (AssertionError, requests.RequestException, RuntimeError, ValueError) as exc:
        with metrics.lock:
            metrics.errors.append(f"{backend} thread-{thread_idx} failed: {exc!r}")
    finally:
        with metrics.lock:
            metrics.thread_passes[thread_idx] = passes


def _commit_spend_and_sync_both(
    writer_rpc: RPCClient,
    rich_rpc: RPCClient,
    spend_tx: Dict[str, Any],
) -> None:
    tx_hash = _send_and_verify_hash(writer_rpc, spend_tx)
    tx_resp = mine_tx_to_state(writer_rpc, tx_hash, "committed")
    height = int(tx_resp["tx_status"]["block_number"], 16)
    wait_for_indexer_tip(writer_rpc, height, timeout=15.0)
    wait_for_indexer_tip(rich_rpc, height, timeout=15.0)


def _writer_worker(
    pagination_ctx: PaginationSuiteContext,
    sync_objs: Tuple[threading.Barrier, threading.Event],
    writer_errors: List[str],
) -> None:
    """Background writer committing sequential cell spends while readers query."""
    writer_rpc = RPCClient(pagination_ctx.pair.indexer_rpc.url)
    rich_rpc = RPCClient(pagination_ctx.pair.rich_rpc.url)
    dep = pagination_ctx.pair.matrix.contract.cell_dep
    sink_lock = pagination_ctx.locks["conc_sink_lock"]
    try:
        sync_objs[0].wait(timeout=15.0)
        for idx, cell in enumerate(pagination_ctx.conc_cells[:CONCURRENT_SPEND_ROUNDS]):
            spend_tx = _build_always_success_tx(
                [cell],
                [
                    OutputSpec(
                        cell.capacity - DEFAULT_TX_FEE, sink_lock, None, f"0x7{idx}"
                    )
                ],
                dep,
            )
            _commit_spend_and_sync_both(writer_rpc, rich_rpc, spend_tx)
    except (
        AssertionError,
        requests.RequestException,
        RuntimeError,
        TimeoutError,
    ) as exc:
        writer_errors.append(f"writer failed: {exc!r}")
    finally:
        sync_objs[1].set()


def _apply_block_to_live_caps(
    block: Dict[str, Any],
    conc_lock: Dict[str, str],
    live_caps: Dict[OutPointKey, int],
) -> None:
    for tx_idx, tx_obj in enumerate(block["transactions"]):
        if tx_idx > 0:
            for cell_in in tx_obj["inputs"]:
                prev = cell_in["previous_output"]
                live_caps.pop((prev["tx_hash"], int(prev["index"], 16)), None)
        for out_idx, output in enumerate(tx_obj["outputs"]):
            if output["lock"] == conc_lock:
                live_caps[(tx_obj["hash"], out_idx)] = int(output["capacity"], 16)


def _compute_capacity_timeline(
    rpc: RPCClient,
    conc_lock: Dict[str, str],
    height_range: Tuple[int, int],
) -> Tuple[Dict[int, str], Dict[int, int]]:
    """Build exact canonical `(block_hash, conc_lock_capacity)` for every height."""
    start_h, end_h = height_range
    base = scan_chain_oracle(rpc, max_height=start_h)
    live_caps: Dict[OutPointKey, int] = {
        op_key: int(cell["output"]["capacity"], 16)
        for op_key, cell in base.live_cells.items()
        if cell["output"]["lock"] == conc_lock
    }
    hashes: Dict[int, str] = {start_h: base.tip_hash}
    caps: Dict[int, int] = {start_h: sum(live_caps.values())}

    for height in range(start_h + 1, end_h + 1):
        block = rpc.get_block_by_number(hex(height))
        hashes[height] = block["header"]["hash"]
        _apply_block_to_live_caps(block, conc_lock, live_caps)
        caps[height] = sum(live_caps.values())
    return hashes, caps


def _assert_tip_samples(
    backend: str,
    samples: Sequence[Tuple[int, str]],
    height_range: Tuple[int, int],
    canonical_hashes: Dict[int, str],
) -> None:
    start_h, end_h = height_range
    observed = set()
    for tip_num, tip_hash in samples:
        assert start_h <= tip_num <= end_h
        assert (
            canonical_hashes[tip_num] == tip_hash
        ), f"{backend} tip hash mismatch at #{tip_num}"
        observed.add(tip_num)
    assert len(observed) >= 2, f"{backend} tip did not overlap writes: {observed}"


def _assert_capacity_samples(
    backend: str,
    samples: Sequence[Tuple[int, int, str]],
    height_range: Tuple[int, int],
    timeline: Tuple[Dict[int, str], Dict[int, int]],
) -> None:
    start_h, end_h = height_range
    canonical_hashes, expected_caps = timeline
    observed = set()
    for cap_val, cap_h, cap_hash in samples:
        assert start_h <= cap_h <= end_h
        assert (
            canonical_hashes[cap_h] == cap_hash
        ), f"{backend} torn capacity block_hash at #{cap_h}"
        assert expected_caps[cap_h] == cap_val, (
            f"{backend} torn capacity snapshot at #{cap_h}: "
            f"rpc={cap_val} != expected={expected_caps[cap_h]}"
        )
        observed.add(cap_h)
    assert len(observed) >= 2, f"{backend} cap did not overlap writes: {observed}"


def _assert_concurrent_backend_metrics(
    backend: str,
    metrics: _BackendConcurrentMetrics,
    height_range: Tuple[int, int],
    timeline: Tuple[Dict[int, str], Dict[int, int]],
) -> None:
    """Assert zero RPC errors, live write overlap, and zero capacity snapshot tearing."""
    assert not metrics.errors, f"{backend} concurrent errors: {metrics.errors[:5]}"
    assert all(
        passes >= 1 for passes in metrics.thread_passes
    ), f"{backend} idle reader thread detected: {metrics.thread_passes}"
    for method, count in metrics.method_counts.items():
        assert count >= CONCURRENT_READER_THREADS, f"{backend} {method} count={count}"
    _assert_tip_samples(backend, metrics.tip_samples, height_range, timeline[0])
    _assert_capacity_samples(backend, metrics.capacity_samples, height_range, timeline)


def _make_concurrent_metrics() -> Dict[str, _BackendConcurrentMetrics]:
    return {
        backend: _BackendConcurrentMetrics(
            lock=threading.Lock(),
            errors=[],
            tip_samples=[],
            capacity_samples=[],
            method_counts={method: 0 for method in ALL_INDEXER_METHODS},
            thread_passes=[0] * CONCURRENT_READER_THREADS,
        )
        for backend in BACKENDS
    }


def _run_concurrent_rw_workers(
    pagination_ctx: PaginationSuiteContext,
    metrics_map: Dict[str, _BackendConcurrentMetrics],
) -> List[str]:
    """Spawn 1 writer + 8 reader threads per backend, wait for completion, return writer errors."""
    writer_errors: List[str] = []
    sync_objs = (
        threading.Barrier(1 + len(BACKENDS) * CONCURRENT_READER_THREADS),
        threading.Event(),
    )
    threads = [
        threading.Thread(
            target=_writer_worker,
            args=(pagination_ctx, sync_objs, writer_errors),
            name="idx-st12-writer",
        )
    ]
    for backend in BACKENDS:
        node_url = _rpc_for(pagination_ctx.pair, backend).url
        for idx in range(CONCURRENT_READER_THREADS):
            threads.append(
                threading.Thread(
                    target=_reader_worker,
                    args=(
                        (node_url, backend, idx, pagination_ctx.locks["conc_lock"]),
                        sync_objs,
                        metrics_map[backend],
                    ),
                    name=f"idx-st12-{backend}-{idx}",
                )
            )
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60.0)
        assert not thread.is_alive(), f"Thread {thread.name} did not finish within 60s"
    return writer_errors


# TEST-MAP: IDX-ST-12
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-12")
def test_idx_st_12_concurrent_read_write_snapshot_isolation(
    pagination_ctx: PaginationSuiteContext,
) -> None:
    """IDX-ST-12: 8 concurrent readers per backend during live block mining & cell spends.

    Verifies on BOTH RocksDB `Indexer` and SQLite `RichIndexer`:
    - Zero `-1` / `-1200` / HTTP / SQLite `database is locked` errors across all 4 RPCs.
    - Readers overlap live writes (observed block heights span >= 2 distinct blocks).
    - Every `get_cells_capacity` `(capacity, block_hash, block_number)` matches exact chain
      ground truth at `block_number` (zero snapshot tearing).
    - Post-storm state reconciles cleanly against independent Chain Oracle (`INV-IDX-01..05`).
    """
    pair = pagination_ctx.pair
    start_h, _ = connect_and_sync_indexer_pair(pair.indexer_node, pair.rich_node)
    metrics_map = _make_concurrent_metrics()
    writer_errors = _run_concurrent_rw_workers(pagination_ctx, metrics_map)

    assert not writer_errors, f"Writer errors: {writer_errors}"
    end_h, _ = connect_and_sync_indexer_pair(pair.indexer_node, pair.rich_node)
    assert end_h > start_h, "Writer must advance chain height during concurrent test"

    timeline = _compute_capacity_timeline(
        pair.indexer_rpc, pagination_ctx.locks["conc_lock"], (start_h, end_h)
    )
    for backend in BACKENDS:
        _assert_concurrent_backend_metrics(
            backend, metrics_map[backend], (start_h, end_h), timeline
        )

    final_oracle = scan_chain_oracle(pair.indexer_rpc, max_height=end_h)
    conc_spec = IndexerQuerySpec(
        _make_search_key(pagination_ctx.locks["conc_lock"]), "asc", 20
    )
    idx_asserter = _asserter_for(pair, "indexer")
    rich_asserter = _asserter_for(pair, "rich_indexer")
    for asserter in (idx_asserter, rich_asserter):
        asserter.assert_inv_idx_01_tip()
        cells = asserter.assert_inv_idx_02_cells_and_capacity(final_oracle, conc_spec)
        assert len(cells) == 1, f"Expected 1 unspent conc_lock cell, got {len(cells)}"
        asserter.assert_inv_idx_04_live_cell_cross_check(cells)
        asserter.assert_inv_idx_03_transactions(
            final_oracle, conc_spec, check_ungrouped=(asserter.backend == "indexer")
        )
    idx_asserter.assert_inv_idx_05_dual_backend_parity(rich_asserter, conc_spec)
