# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-04 / 3.B.4) dual-node Reorg, truncate, restart, SIGKILL & reset-data suite.

Covers the exact 10 atomic test points assigned to `FG-IDX-04` (L1 9 + L2 1):
- `IDX-OUT-02`, `IDX-OUT-32`: empty unindexed store returns `null` for `get_indexer_tip` &
  `get_cells_capacity`, then syncs genesis block `0`.
- `IDX-ST-01`: event-driven `watch_new_block` sync catch-up across create & spend txs.
- `IDX-ST-02`: dual-node controlled Reorg symmetric rollback (RocksDB Indexer & SQLite
  RichIndexer) with spent cell recovery, same-block chained spend rollback, shared
  `type_script` preservation (regression #1f4a9a), and post-reorg spend continuation.
- `IDX-ST-03`: `block_filter` rollback symmetry (PR #5300) covering single filtered block,
  3 consecutive filtered blocks, `[indexed, filtered]` & `[filtered, indexed]` mixed orders,
  and post-rollback spend continuation on both backends.
- `IDX-ST-04`: `truncate` stall with ghost cells and auto-rollback after `old_tip + 1`
  (`@pytest.mark.known_ckb_bug("FIND-IDX-09")`, `util/indexer-sync/src/lib.rs:150-182,285-292`).
- `IDX-ST-06`: mid-pagination Reorg replaying an old-fork cursor safely returns only
  canonical cells/transactions without ghost leakage.
- `IDX-ST-07`: graceful `SIGTERM` restart preserves post-reorg 4-method snapshot and
  continues incremental indexing on both backends.
- `IDX-ST-08` (L2): `SIGKILL` crash recovery under active block generation restores full
  consistency with independent Chain Oracle on both backends.
- `IDX-ST-09`: `ckb reset-data --indexer/--rich-indexer --force` wipes only indexer store,
  preserves `data/db`, and rebuilds identical 4-method state from genesis on both backends.
"""

from copy import deepcopy
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pytest
import requests
import toml

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    DeployedContract,
    deploy_always_success,
    make_script,
    scan_chain_oracle,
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
    mine_empty_blocks,
    mine_tx_to_state,
    proposal_short_id,
    wait_tx_pool_synced,
    wait_until,
)
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    assert_cells_capacity_schema,
    assert_cells_page_schema,
    assert_indexer_tip_schema,
    assert_indexer_tip_synced,
    assert_transactions_page_schema,
)
from framework.light_fixture import assert_jsonrpc_result
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    wait_for_indexer_tip,
)

pytestmark = [pytest.mark.domain_indexer]

_BACKENDS = ("indexer", "rich_indexer")
_CKB = SHANNON_PER_CKB
_UNMATCHED_CODE_HASH = "0x" + "99" * 32
_FUTURE_INIT_TIP_HASH = "0x" + "ee" * 32


@dataclass(frozen=True)
class ReorgFixtureCells:  # pylint: disable=too-many-instance-attributes
    """Tracked cells and scripts prepared before a controlled dual-node Reorg."""

    contract: DeployedContract
    dev_ctx: DevGenesisContext
    tracked_lock: Dict[str, str]
    aux_lock: Dict[str, str]
    shared_type: Dict[str, str]
    setup_tx_hash: str
    sentinel: InputCell
    sentinel_typed: InputCell
    cell_x: InputCell
    cell_g: InputCell
    cell_chain: InputCell
    cell_n: InputCell


@dataclass(frozen=True)
class ReorgBranchTxs:  # pylint: disable=too-many-instance-attributes
    """Deterministic old-fork and winning-chain transactions for `IDX-ST-02` / `IDX-ST-07`."""

    old_tx: Dict[str, Any]
    old_tx_hash: str
    tx_chain_1: Dict[str, Any]
    tx_chain_1_hash: str
    tx_chain_2: Dict[str, Any]
    tx_chain_2_hash: str
    blocker_tx: Dict[str, Any]
    blocker_tx_hash: str
    new_tx: Dict[str, Any]
    new_tx_hash: str


@dataclass(frozen=True)
class FilteredPhaseSpec:  # pylint: disable=too-many-instance-attributes
    """One controlled reorg phase under `block_filter` for `IDX-ST-03`."""

    name: str
    layout: Tuple[str, ...]
    fork_height: int
    guard_cell: Optional[InputCell]
    filtered_cells: Tuple[InputCell, ...]
    new_cell: InputCell
    tag_byte: int


@dataclass(frozen=True)
class FilteredReorgEnv:  # pylint: disable=too-many-instance-attributes
    """Prepared multi-phase `block_filter` reorg setup on a competing/target pair."""

    competing_node: CkbNode
    target_node: CkbNode
    contract: DeployedContract
    tracked_lock: Dict[str, str]
    aux_lock: Dict[str, str]
    setup_tx_hash: str
    sentinel: InputCell
    cell_x: InputCell
    phases: Tuple[FilteredPhaseSpec, ...]


@dataclass(frozen=True)
class PaginationReorgSetup:  # pylint: disable=too-many-instance-attributes
    """Prepared dual-node fork fixture for mid-pagination Reorg (`IDX-ST-06`)."""

    competing_node: CkbNode
    target_node: CkbNode
    tracked_lock: Dict[str, str]
    old_tx: Dict[str, Any]
    old_tx_hash: str
    blocker_tx: Dict[str, Any]
    new_tx: Dict[str, Any]
    ancestor: Dict[str, Any]


@dataclass(frozen=True)
class TruncateFixture:  # pylint: disable=too-many-instance-attributes
    """Prepared height-15 chain fixture for `truncate` stall testing (`IDX-ST-04`)."""

    contract: DeployedContract
    tracked_lock: Dict[str, str]
    cell_f2: InputCell
    hash_10: str
    old_hash_15: str
    tx_u_hash: str
    cap_with_u: Dict[str, Any]


def _make_search_key(
    script: Dict[str, str],
    script_type: str = "lock",
    search_mode: str = "exact",
    grouped: Optional[bool] = None,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {
        "script": script,
        "script_type": script_type,
        "script_search_mode": search_mode,
    }
    if grouped is not None:
        key["group_by_transaction"] = grouped
    return key


def _commit_tx(rpc: Any, tx_dict: Dict[str, Any]) -> Tuple[str, int, int]:
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    expected_hash = calc_tx_hash(tx_dict)
    assert (
        tx_hash == expected_hash
    ), f"send_transaction hash mismatch: {tx_hash} != {expected_hash}"
    tx_resp = mine_tx_to_state(rpc, tx_hash, "committed")
    status = tx_resp["tx_status"]
    return tx_hash, int(status["block_number"], 16), int(status["tx_index"], 16)


def _as_template_tx(tx_dict: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "hash": calc_tx_hash(tx_dict),
        "data": tx_dict,
        "cycles": None,
        "depends": None,
        "required": False,
    }


def _mine_template_block(
    rpc: Any,
    transactions: Sequence[Dict[str, Any]] = (),
    proposals: Sequence[str] = (),
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Deterministically mine one block with explicit transactions and proposals."""
    parent = rpc.get_tip_header()

    def _fresh_template() -> Optional[Dict[str, Any]]:
        tmpl = rpc.get_block_template()
        if isinstance(tmpl, dict) and tmpl.get("parent_hash") == parent["hash"]:
            return tmpl
        return None

    template = wait_until(
        _fresh_template,
        timeout=timeout,
        interval=0.05,
        desc=f"block template for parent {parent['number']}",
    )
    tx_templates = [_as_template_tx(tx_dict) for tx_dict in transactions]
    template["transactions"] = deepcopy(tx_templates)
    template["proposals"] = list(proposals)
    template["uncles"] = []
    template["current_time"] = hex(
        max(int(template["current_time"], 16), int(parent["timestamp"], 16) + 1)
    )
    block_hash = rpc.generate_block_with_template(template)
    block = rpc.get_block(block_hash)
    assert [tx["hash"] for tx in block["transactions"][1:]] == [
        item["hash"] for item in tx_templates
    ], "Mined block transactions mismatch expected templates"
    assert block["header"]["parent_hash"] == parent["hash"]
    assert int(block["header"]["number"], 16) == int(parent["number"], 16) + 1
    return block["header"]


def _sync_target_to_source(
    source_node: CkbNode,
    target_node: CkbNode,
    wait_target_indexer: bool = True,
    timeout: float = 25.0,
) -> Tuple[int, str]:
    """Connect `target_node` to `source_node` and wait for chain & target indexer sync."""
    src_rpc = source_node.getClient()
    dst_rpc = target_node.getClient()
    tip_header = src_rpc.get_tip_header()
    target_height = int(tip_header["number"], 16)
    target_hash = tip_header["hash"].lower()

    dst_rpc.add_node(source_node.get_peer_id(), source_node.get_peer_address())
    deadline = time.monotonic() + timeout

    def _chain_synced() -> bool:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            header_resp = dst_rpc.call_full(
                "get_tip_header", [], timeout=min(0.5, remaining)
            )
            header = header_resp.get("result")
            if (
                not isinstance(header, dict)
                or int(header["number"], 16) != target_height
                or header["hash"].lower() != target_hash
            ):
                return False
            pool_resp = dst_rpc.call_full(
                "tx_pool_info", [], timeout=min(0.5, remaining)
            )
            pool = pool_resp.get("result")
            return (
                isinstance(pool, dict)
                and int(pool["tip_number"], 16) == target_height
                and pool["tip_hash"].lower() == target_hash
            )
        except requests.RequestException:
            return False

    wait_until(
        _chain_synced,
        timeout=timeout,
        interval=0.05,
        desc=f"target chain sync to #{target_height}",
    )
    if wait_target_indexer:
        wait_for_indexer_tip(dst_rpc, target_height, target_hash, timeout=timeout)
    return target_height, target_hash


def _disconnect_pair(node_a: CkbNode, node_b: CkbNode, timeout: float = 15.0) -> None:
    """Disable networking on both ends and wait until peer tables are completely empty."""
    rpc_a = node_a.getClient()
    rpc_b = node_b.getClient()
    rpc_a.set_network_active(False)
    rpc_b.set_network_active(False)
    rpc_a.remove_node(node_b.get_peer_id())
    rpc_b.remove_node(node_a.get_peer_id())
    wait_until(
        lambda: not rpc_a.get_peers() and not rpc_b.get_peers(),
        timeout=timeout,
        interval=0.05,
        desc="disconnect peer pair before fork",
    )


def _reconnect_and_sync(
    source_node: CkbNode,
    target_node: CkbNode,
    timeout: float = 25.0,
) -> Tuple[int, str]:
    """Re-enable networking on both ends and sync `target_node` onto `source_node`."""
    source_node.getClient().set_network_active(True)
    target_node.getClient().set_network_active(True)
    return _sync_target_to_source(
        source_node, target_node, wait_target_indexer=True, timeout=timeout
    )


def _build_always_success_tx(
    inputs: Sequence[InputCell],
    outputs: Sequence[OutputSpec],
    contract: DeployedContract,
) -> Dict[str, Any]:
    """Construct an unsigned transaction guarded solely by `always_success`."""
    return build_transfer_tx(
        TxBuildParams(
            inputs=inputs,
            fee=DEFAULT_TX_FEE,
            outputs=outputs,
            cell_deps=[contract.cell_dep],
            sign=False,
        )
    )


def _build_funded_setup_tx(
    funding_cell: InputCell,
    specs: Sequence[OutputSpec],
    deps: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Build a signed funding transaction emitting `specs` plus a trailing change cell."""
    total_out = sum(spec.capacity for spec in specs)
    change_cap = funding_cell.capacity - total_out - DEFAULT_TX_FEE
    all_outputs = list(specs) + [OutputSpec(change_cap, funding_cell.lock)]
    return build_transfer_tx(
        TxBuildParams(
            inputs=[funding_cell],
            fee=DEFAULT_TX_FEE,
            outputs=all_outputs,
            cell_deps=deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _capture_full_snapshot(
    rpc: Any, backend: str, search_key: Dict[str, Any]
) -> Dict[str, Any]:
    """Capture normalized 4-method snapshot (`tip`, `cells`, `transactions`, `capacity`)."""
    asserter = IndexerAsserter(rpc, backend=backend)
    tip = assert_indexer_tip_schema(rpc.get_indexer_tip(), allow_null=False)
    cells = asserter.collect_all_pages(
        "get_cells", IndexerQuerySpec(search_key, "asc", 2, backend)
    )
    grouped_key = {**search_key, "group_by_transaction": True}
    grouped_txs = asserter.collect_all_pages(
        "get_transactions", IndexerQuerySpec(grouped_key, "asc", 2, backend)
    )
    normalized_txs = [{**row, "cells": sorted(row["cells"])} for row in grouped_txs]
    cap = assert_cells_capacity_schema(
        rpc.get_cells_capacity(search_key), allow_null=(backend == "rich_indexer")
    )
    return {
        "tip": tip,
        "cells": cells,
        "transactions": normalized_txs,
        "capacity": cap,
    }


def _launch_competing_and_target(
    node_factory: Callable[..., CkbNode],
    prefix: str,
    backend: str,
) -> Tuple[CkbNode, CkbNode]:
    competing_node = node_factory(
        spec=IndexerNodeSpec(
            backend="none",
            name=f"{prefix}_comp_{backend}",
            premine_blocks=0,
            wait_indexer=False,
        )
    )
    target_node = node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"{prefix}_tgt_{backend}",
            premine_blocks=0,
        )
    )
    return competing_node, target_node


def _build_reorg_branch_txs(cells: ReorgFixtureCells) -> ReorgBranchTxs:
    """Build deterministic old-fork and winning-chain txs from seeded `ReorgFixtureCells`."""
    contract = cells.contract
    old_tx = _build_always_success_tx(
        [cells.cell_x, cells.cell_g],
        [
            OutputSpec(
                cells.cell_x.capacity + cells.cell_g.capacity - DEFAULT_TX_FEE,
                cells.tracked_lock,
                cells.shared_type,
                "0xaa01",
            )
        ],
        contract,
    )
    tx_chain_1 = _build_always_success_tx(
        [cells.cell_chain],
        [
            OutputSpec(
                cells.cell_chain.capacity - DEFAULT_TX_FEE,
                cells.tracked_lock,
                None,
                "0xcc01",
            )
        ],
        contract,
    )
    mid_cell = make_output_cell_input(tx_chain_1, 0)
    tx_chain_2 = _build_always_success_tx(
        [mid_cell],
        [
            OutputSpec(
                mid_cell.capacity - DEFAULT_TX_FEE,
                cells.tracked_lock,
                None,
                "0xcc02",
            )
        ],
        contract,
    )
    blocker_tx = _build_always_success_tx(
        [cells.cell_g],
        [
            OutputSpec(
                cells.cell_g.capacity - DEFAULT_TX_FEE,
                cells.aux_lock,
                None,
                "0xbb01",
            )
        ],
        contract,
    )
    new_tx = _build_always_success_tx(
        [cells.cell_n],
        [
            OutputSpec(
                cells.cell_n.capacity - DEFAULT_TX_FEE,
                cells.tracked_lock,
                None,
                "0xdd01",
            )
        ],
        contract,
    )
    return ReorgBranchTxs(
        old_tx=old_tx,
        old_tx_hash=calc_tx_hash(old_tx),
        tx_chain_1=tx_chain_1,
        tx_chain_1_hash=calc_tx_hash(tx_chain_1),
        tx_chain_2=tx_chain_2,
        tx_chain_2_hash=calc_tx_hash(tx_chain_2),
        blocker_tx=blocker_tx,
        blocker_tx_hash=calc_tx_hash(blocker_tx),
        new_tx=new_tx,
        new_tx_hash=calc_tx_hash(new_tx),
    )


def _prepare_reorg_fixture(
    competing_node: CkbNode,
    target_node: CkbNode,
) -> Tuple[ReorgFixtureCells, ReorgBranchTxs, Dict[str, Any]]:
    """Seed cells & proposals before common ancestor, sync pair, and disconnect."""
    comp_rpc = competing_node.getClient()
    dev_ctx = discover_dev_context(comp_rpc)
    contract = deploy_always_success(comp_rpc, dev_ctx.account1_cell, dev_ctx)

    tracked_lock = make_script(contract.type_hash, "type", "0x4201")
    aux_lock = make_script(contract.type_hash, "type", "0x4202")
    shared_type = make_script(contract.type_hash, "type", "0x1f4a9a")
    setup_tx = _build_funded_setup_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, tracked_lock, None, "0x01"),
            OutputSpec(250 * _CKB, tracked_lock, shared_type, "0x02"),
            OutputSpec(300 * _CKB, tracked_lock, None, "0x03"),
            OutputSpec(150 * _CKB, aux_lock, None, "0x04"),
            OutputSpec(350 * _CKB, tracked_lock, None, "0x05"),
            OutputSpec(400 * _CKB, aux_lock, None, "0x06"),
        ],
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    setup_tx_hash, _, _ = _commit_tx(comp_rpc, setup_tx)

    cells = ReorgFixtureCells(
        contract=contract,
        dev_ctx=dev_ctx,
        tracked_lock=tracked_lock,
        aux_lock=aux_lock,
        shared_type=shared_type,
        setup_tx_hash=setup_tx_hash,
        sentinel=make_output_cell_input(setup_tx, 0),
        sentinel_typed=make_output_cell_input(setup_tx, 1),
        cell_x=make_output_cell_input(setup_tx, 2),
        cell_g=make_output_cell_input(setup_tx, 3),
        cell_chain=make_output_cell_input(setup_tx, 4),
        cell_n=make_output_cell_input(setup_tx, 5),
    )
    branches = _build_reorg_branch_txs(cells)
    proposals = [
        proposal_short_id(tx_hash)
        for tx_hash in (
            branches.old_tx_hash,
            branches.tx_chain_1_hash,
            branches.tx_chain_2_hash,
            branches.blocker_tx_hash,
            branches.new_tx_hash,
        )
    ]
    _mine_template_block(comp_rpc, proposals=proposals)
    ancestor = _mine_template_block(comp_rpc)
    _sync_target_to_source(competing_node, target_node, wait_target_indexer=True)
    _disconnect_pair(competing_node, target_node)
    return cells, branches, ancestor


def _execute_controlled_reorg(
    competing_node: CkbNode,
    target_node: CkbNode,
    branches: ReorgBranchTxs,
    ancestor: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Mine competing forks on disconnected pair, reconnect, and return `(old_tip, new_tip)`."""
    comp_rpc = competing_node.getClient()
    tgt_rpc = target_node.getClient()

    old_tip = _mine_template_block(
        tgt_rpc,
        transactions=[branches.old_tx, branches.tx_chain_1, branches.tx_chain_2],
    )
    wait_for_indexer_tip(
        tgt_rpc, int(old_tip["number"], 16), old_tip["hash"], timeout=15.0
    )

    assert (
        comp_rpc.get_tip_header()["hash"] == ancestor["hash"]
    ), "Old fork leaked to competing node before reconnect"
    _mine_template_block(comp_rpc, transactions=[branches.blocker_tx, branches.new_tx])
    new_tip = _mine_template_block(comp_rpc)
    assert int(new_tip["number"], 16) > int(old_tip["number"], 16)

    _reconnect_and_sync(competing_node, target_node)
    return old_tip, new_tip


def _assert_filtered_indexed_state(
    rpc: Any,
    backend: str,
    lock_script: Dict[str, str],
    expected_out_points: Sequence[Tuple[str, int]],
    expected_tx_hashes: Sequence[str],
) -> None:
    """Assert exact live cells, grouped txs, and capacity under `block_filter`."""
    key = _make_search_key(lock_script, "lock", "exact")
    snapshot = _capture_full_snapshot(rpc, backend, key)

    actual_ops = [
        (cell["out_point"]["tx_hash"], int(cell["out_point"]["index"], 16))
        for cell in snapshot["cells"]
    ]
    assert set(actual_ops) == set(expected_out_points), (
        f"[{backend}] filtered live cells mismatch: "
        f"actual={sorted(actual_ops)} != expected={sorted(expected_out_points)}"
    )
    assert len(actual_ops) == len(expected_out_points), "Duplicate cells in snapshot"

    actual_tx_hashes = [row["tx_hash"] for row in snapshot["transactions"]]
    assert set(actual_tx_hashes) == set(expected_tx_hashes), (
        f"[{backend}] filtered txs mismatch: "
        f"actual={sorted(actual_tx_hashes)} != expected={sorted(expected_tx_hashes)}"
    )
    assert len(actual_tx_hashes) == len(expected_tx_hashes), "Duplicate txs in snapshot"

    expected_sum = sum(
        int(cell["output"]["capacity"], 16) for cell in snapshot["cells"]
    )
    cap = snapshot["capacity"]
    assert cap is not None, "Sentinel cell must keep capacity non-null"
    assert int(cap["capacity"], 16) == expected_sum
    assert {
        "block_hash": cap["block_hash"],
        "block_number": cap["block_number"],
    } == snapshot["tip"]


def _build_filtered_phases(
    cells: Sequence[InputCell], base_height: int
) -> Tuple[FilteredPhaseSpec, ...]:
    """Compute exact fork heights & phase descriptors for all 4 PR #5300 rollback layouts."""
    height_1 = base_height + 3
    height_2 = height_1 + 4
    height_3 = height_2 + 6
    height_4 = height_3 + 5
    return (
        FilteredPhaseSpec(
            "single_filtered", ("filtered",), height_1, None, (cells[4],), cells[10], 1
        ),
        FilteredPhaseSpec(
            "three_filtered",
            ("filtered", "filtered", "filtered"),
            height_2,
            None,
            (cells[5], cells[6], cells[7]),
            cells[11],
            2,
        ),
        FilteredPhaseSpec(
            "indexed_then_filtered",
            ("indexed", "filtered"),
            height_3,
            cells[2],
            (cells[8],),
            cells[12],
            3,
        ),
        FilteredPhaseSpec(
            "filtered_then_indexed",
            ("filtered", "indexed"),
            height_4,
            cells[3],
            (cells[9],),
            cells[13],
            4,
        ),
    )


def _build_block_filter_expr(phases: Sequence[FilteredPhaseSpec]) -> str:
    filtered_heights = sorted(
        phase.fork_height + offset
        for phase in phases
        for offset, kind in enumerate(phase.layout)
        if kind == "filtered"
    )
    return " && ".join(
        f'block.header.number.to_uint() != "{hex(height)}".to_uint()'
        for height in filtered_heights
    )


def _prepare_filtered_reorg_env(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> FilteredReorgEnv:
    """Prepare a 2-node pair with exact `block_filter` heights for all 4 PR #5300 layouts."""
    competing_node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend="none",
            name=f"st03_comp_{backend}",
            premine_blocks=0,
            wait_indexer=False,
        )
    )
    comp_rpc = competing_node.getClient()
    dev_ctx = discover_dev_context(comp_rpc)
    contract = deploy_always_success(comp_rpc, dev_ctx.account1_cell, dev_ctx)
    tracked_lock = make_script(contract.type_hash, "type", "0x5300")
    aux_lock = make_script(contract.type_hash, "type", "0x5301")

    specs = [
        OutputSpec(200 * _CKB, tracked_lock, None, "0x00"),
        OutputSpec(250 * _CKB, tracked_lock, None, "0x01"),
        OutputSpec(150 * _CKB, aux_lock, None, "0x10"),
        OutputSpec(150 * _CKB, aux_lock, None, "0x11"),
        *[OutputSpec(150 * _CKB, aux_lock, None, f"0x2{i}") for i in range(6)],
        *[OutputSpec(180 * _CKB, aux_lock, None, f"0x3{i}") for i in range(4)],
    ]
    setup_tx = _build_funded_setup_tx(
        contract.change_cell, specs, [dev_ctx.secp256k1_dep_group, contract.cell_dep]
    )
    setup_tx_hash, _, _ = _commit_tx(comp_rpc, setup_tx)
    cells = [make_output_cell_input(setup_tx, idx) for idx in range(len(specs))]
    phases = _build_filtered_phases(cells, comp_rpc.get_tip_block_number())

    target_node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"st03_tgt_{backend}",
            premine_blocks=0,
            block_filter=_build_block_filter_expr(phases),
        )
    )
    _sync_target_to_source(competing_node, target_node, wait_target_indexer=True)
    return FilteredReorgEnv(
        competing_node=competing_node,
        target_node=target_node,
        contract=contract,
        tracked_lock=tracked_lock,
        aux_lock=aux_lock,
        setup_tx_hash=setup_tx_hash,
        sentinel=cells[0],
        cell_x=cells[1],
        phases=phases,
    )


def _build_filtered_phase_txs(
    env: FilteredReorgEnv, phase: FilteredPhaseSpec
) -> Tuple[
    Optional[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]
]:
    """Construct `(old_tx, filtered_txs, blocker_tx, new_tx)` for one `IDX-ST-03` phase."""
    old_tx: Optional[Dict[str, Any]] = None
    if "indexed" in phase.layout:
        assert phase.guard_cell is not None
        old_tx = _build_always_success_tx(
            [env.cell_x, phase.guard_cell],
            [
                OutputSpec(
                    env.cell_x.capacity + phase.guard_cell.capacity - DEFAULT_TX_FEE,
                    env.tracked_lock,
                    None,
                    f"0xaa{phase.tag_byte:02x}",
                )
            ],
            env.contract,
        )
    filtered_txs = [
        _build_always_success_tx(
            [cell],
            [
                OutputSpec(
                    cell.capacity - DEFAULT_TX_FEE,
                    env.tracked_lock,
                    None,
                    f"0xf{phase.tag_byte:01x}{idx:02x}",
                )
            ],
            env.contract,
        )
        for idx, cell in enumerate(phase.filtered_cells)
    ]
    blocker_inputs = (
        [phase.guard_cell] if phase.guard_cell is not None else []
    ) + list(phase.filtered_cells)
    blocker_tx = _build_always_success_tx(
        blocker_inputs,
        [
            OutputSpec(
                sum(cell.capacity for cell in blocker_inputs) - DEFAULT_TX_FEE,
                env.aux_lock,
                None,
                f"0xbb{phase.tag_byte:02x}",
            )
        ],
        env.contract,
    )
    new_tx = _build_always_success_tx(
        [phase.new_cell],
        [
            OutputSpec(
                phase.new_cell.capacity - DEFAULT_TX_FEE,
                env.tracked_lock,
                None,
                f"0xdd{phase.tag_byte:02x}",
            )
        ],
        env.contract,
    )
    return old_tx, filtered_txs, blocker_tx, new_tx


def _mine_filtered_old_fork(
    tgt_rpc: Any,
    phase: FilteredPhaseSpec,
    old_tx: Optional[Dict[str, Any]],
    filtered_txs: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    flt_iter = iter(filtered_txs)
    old_tip: Dict[str, Any] = {}
    for offset, kind in enumerate(phase.layout):
        tx_to_mine = old_tx if kind == "indexed" else next(flt_iter)
        assert tx_to_mine is not None
        old_tip = _mine_template_block(tgt_rpc, transactions=[tx_to_mine])
        assert int(old_tip["number"], 16) == phase.fork_height + offset
        wait_for_indexer_tip(
            tgt_rpc, int(old_tip["number"], 16), old_tip["hash"], timeout=15.0
        )
    return old_tip


def _run_filtered_phase(
    env: FilteredReorgEnv,
    backend: str,
    phase: FilteredPhaseSpec,
    expected_ops: List[Tuple[str, int]],
    expected_txs: List[str],
) -> None:
    """Execute one filtered-block reorg phase and assert zero-leak rollback."""
    comp_rpc = env.competing_node.getClient()
    tgt_rpc = env.target_node.getClient()
    old_tx, filtered_txs, blocker_tx, new_tx = _build_filtered_phase_txs(env, phase)
    old_tx_hash = calc_tx_hash(old_tx) if old_tx is not None else None

    _mine_template_block(
        comp_rpc,
        proposals=[
            proposal_short_id(calc_tx_hash(tx))
            for tx in (
                ([old_tx] if old_tx is not None else [])
                + filtered_txs
                + [blocker_tx, new_tx]
            )
        ],
    )
    ancestor = _mine_template_block(comp_rpc)
    assert int(ancestor["number"], 16) == phase.fork_height - 1

    _sync_target_to_source(
        env.competing_node, env.target_node, wait_target_indexer=True
    )
    _disconnect_pair(env.competing_node, env.target_node)

    old_tip = _mine_filtered_old_fork(tgt_rpc, phase, old_tx, filtered_txs)
    _assert_filtered_indexed_state(
        tgt_rpc,
        backend,
        env.tracked_lock,
        (
            [op for op in expected_ops if op != (env.cell_x.tx_hash, env.cell_x.index)]
            + [(old_tx_hash, 0)]
            if old_tx_hash is not None
            else list(expected_ops)
        ),
        expected_txs + ([old_tx_hash] if old_tx_hash is not None else []),
    )

    assert comp_rpc.get_tip_header()["hash"] == ancestor["hash"]
    _mine_template_block(comp_rpc, transactions=[blocker_tx])
    for _ in range(len(phase.layout) - 1):
        _mine_template_block(comp_rpc)
    assert int(
        _mine_template_block(comp_rpc, transactions=[new_tx])["number"], 16
    ) > int(old_tip["number"], 16)

    _reconnect_and_sync(env.competing_node, env.target_node)
    new_tx_hash = calc_tx_hash(new_tx)
    expected_ops.append((new_tx_hash, 0))
    expected_txs.append(new_tx_hash)
    _assert_filtered_indexed_state(
        tgt_rpc, backend, env.tracked_lock, expected_ops, expected_txs
    )
    assert (
        tgt_rpc.get_live_cell(hex(env.cell_x.index), env.cell_x.tx_hash)["status"]
        == "live"
    ), f"[{backend}][{phase.name}] cell X must be restored live after rollback"


def _seed_simple_lifecycle_chain(
    rpc: Any, lock_arg: str
) -> Tuple[DeployedContract, Dict[str, str], InputCell, InputCell]:
    """Deploy `always_success` and commit create + spend transactions on one node."""
    dev_ctx = discover_dev_context(rpc)
    contract = deploy_always_success(rpc, dev_ctx.account1_cell, dev_ctx)
    tracked_lock = make_script(contract.type_hash, "type", lock_arg)
    type_tag = make_script(contract.type_hash, "type", "0x7701")
    deps = [dev_ctx.secp256k1_dep_group, contract.cell_dep]

    create_tx = _build_funded_setup_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, tracked_lock, None, "0x1122"),
            OutputSpec(250 * _CKB, tracked_lock, type_tag, "0x3344"),
            OutputSpec(300 * _CKB, tracked_lock, None, "0x5566"),
        ],
        deps,
    )
    _commit_tx(rpc, create_tx)
    cell_0 = make_output_cell_input(create_tx, 0)
    cell_1 = make_output_cell_input(create_tx, 1)
    cell_2 = make_output_cell_input(create_tx, 2)

    spend_tx = _build_always_success_tx(
        [cell_0],
        [OutputSpec(cell_0.capacity - DEFAULT_TX_FEE, tracked_lock, None, "0x7788")],
        contract,
    )
    _commit_tx(rpc, spend_tx)
    tip = rpc.get_tip_header()
    wait_for_indexer_tip(rpc, int(tip["number"], 16), tip["hash"], timeout=15.0)
    return contract, tracked_lock, cell_1, cell_2


def _prepare_truncate_fixture(rpc: Any, backend: str) -> TruncateFixture:
    """Mine a 15-block chain with cell U created between heights 11..15."""
    dev_ctx = discover_dev_context(rpc)
    contract = deploy_always_success(rpc, dev_ctx.account1_cell, dev_ctx)
    tracked_lock = make_script(contract.type_hash, "type", "0x5704")
    aux_lock = make_script(contract.type_hash, "type", "0x5705")

    base_tx = _build_funded_setup_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, tracked_lock, None, "0x01"),
            OutputSpec(300 * _CKB, aux_lock, None, "0x02"),
            OutputSpec(350 * _CKB, aux_lock, None, "0x03"),
        ],
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    _commit_tx(rpc, base_tx)
    cell_f1 = make_output_cell_input(base_tx, 1)

    mine_empty_blocks(rpc, 10 - rpc.get_tip_block_number())
    hash_10 = rpc.get_block_hash("0xa")

    tx_u_hash, u_height, _ = _commit_tx(
        rpc,
        _build_always_success_tx(
            [cell_f1],
            [
                OutputSpec(
                    cell_f1.capacity - DEFAULT_TX_FEE, tracked_lock, None, "0xdead04"
                )
            ],
            contract,
        ),
    )
    assert 11 <= u_height <= 15
    if u_height < 15:
        mine_empty_blocks(rpc, 15 - u_height)
    old_hash_15 = rpc.get_block_hash("0xf")
    wait_for_indexer_tip(rpc, 15, old_hash_15, timeout=15.0)

    spec = IndexerQuerySpec(
        _make_search_key(tracked_lock, "lock", "exact"), "asc", 20, backend
    )
    IndexerAsserter(rpc, backend=backend).assert_inv_idx_07_recovery_matches_oracle(
        [spec], expected_tip_number=15
    )
    cap_with_u = rpc.get_cells_capacity(spec.search_key)
    assert cap_with_u is not None
    return TruncateFixture(
        contract=contract,
        tracked_lock=tracked_lock,
        cell_f2=make_output_cell_input(base_tx, 2),
        hash_10=hash_10,
        old_hash_15=old_hash_15,
        tx_u_hash=tx_u_hash,
        cap_with_u=cap_with_u,
    )


def _prepare_pagination_reorg_setup(
    node_factory: Callable[..., CkbNode],
    backend: str,
) -> PaginationReorgSetup:
    """Seed a disconnected pair ready for mid-pagination Reorg (`IDX-ST-06`)."""
    competing_node, target_node = _launch_competing_and_target(
        node_factory, "st06", backend
    )
    comp_rpc = competing_node.getClient()
    dev_ctx = discover_dev_context(comp_rpc)
    contract = deploy_always_success(comp_rpc, dev_ctx.account1_cell, dev_ctx)
    tracked_lock = make_script(contract.type_hash, "type", "0x5706")
    aux_lock = make_script(contract.type_hash, "type", "0x5707")

    setup_tx = _build_funded_setup_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, tracked_lock, None, "0x00"),
            OutputSpec(600 * _CKB, aux_lock, None, "0x01"),
            OutputSpec(500 * _CKB, aux_lock, None, "0x02"),
        ],
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    _commit_tx(comp_rpc, setup_tx)
    old_fund = make_output_cell_input(setup_tx, 1)

    old_tx = _build_always_success_tx(
        [old_fund],
        [
            OutputSpec(150 * _CKB, tracked_lock, None, "0xa1"),
            OutputSpec(150 * _CKB, tracked_lock, None, "0xa2"),
            OutputSpec(
                old_fund.capacity - 300 * _CKB - DEFAULT_TX_FEE,
                tracked_lock,
                None,
                "0xa3",
            ),
        ],
        contract,
    )
    blocker_tx = _build_always_success_tx(
        [old_fund],
        [OutputSpec(old_fund.capacity - DEFAULT_TX_FEE, aux_lock, None, "0xb1")],
        contract,
    )
    new_tx = _build_always_success_tx(
        [make_output_cell_input(setup_tx, 2)],
        [
            OutputSpec(200 * _CKB, tracked_lock, None, "0xc1"),
            OutputSpec(
                500 * _CKB - 200 * _CKB - DEFAULT_TX_FEE,
                tracked_lock,
                None,
                "0xc2",
            ),
        ],
        contract,
    )
    _mine_template_block(
        comp_rpc,
        proposals=[
            proposal_short_id(calc_tx_hash(tx)) for tx in (old_tx, blocker_tx, new_tx)
        ],
    )
    ancestor = _mine_template_block(comp_rpc)
    _sync_target_to_source(competing_node, target_node, wait_target_indexer=True)
    _disconnect_pair(competing_node, target_node)
    return PaginationReorgSetup(
        competing_node=competing_node,
        target_node=target_node,
        tracked_lock=tracked_lock,
        old_tx=old_tx,
        old_tx_hash=calc_tx_hash(old_tx),
        blocker_tx=blocker_tx,
        new_tx=new_tx,
        ancestor=ancestor,
    )


def _sigkill_under_active_mining(node: CkbNode) -> None:
    """Mine blocks in a background thread, deliver SIGKILL mid-flight, and wait for exit."""
    rpc = node.getClient()
    mining_started = threading.Event()
    stop_mining = threading.Event()

    def _mine_loop() -> None:
        while not stop_mining.is_set():
            try:
                rpc.call("generate_block", [], try_count=1, timeout=1.0, verbose=False)
                mining_started.set()
            except Exception:  # pylint: disable=broad-exception-caught
                return

    miner_thread = threading.Thread(target=_mine_loop, daemon=True)
    miner_thread.start()
    try:
        assert mining_started.wait(
            timeout=10.0
        ), "Background block burst failed to start"
        assert node.ckb_pid > 0, f"Invalid child PID: {node.ckb_pid}"
        os.kill(node.ckb_pid, signal.SIGKILL)

        def _rpc_unreachable() -> bool:
            try:
                rpc.call_full("get_tip_block_number", [], timeout=0.3)
                return False
            except requests.RequestException:
                return True

        wait_until(
            _rpc_unreachable,
            timeout=10.0,
            interval=0.05,
            desc="node RPC stops after SIGKILL",
        )
    finally:
        stop_mining.set()
        miner_thread.join(timeout=10.0)


# ---------------------------------------------------------------------------
# 1. IDX-OUT-02 & IDX-OUT-32: Empty unindexed store returns null -> syncs block 0
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-OUT-02
# TEST-MAP: IDX-OUT-32
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-OUT-02", "IDX-OUT-32")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_empty_store_tip_and_capacity_return_null_then_sync_genesis(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Empty unindexed store returns HTTP 200 `null` for tip & capacity, then syncs block 0."""
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"out02_out32_{backend}",
            premine_blocks=0,
            init_tip_hash=_FUTURE_INIT_TIP_HASH,
            wait_indexer=False,
        )
    )
    rpc = node.getClient()
    genesis_key = _make_search_key(
        discover_dev_context(rpc).account1_cell.lock, "lock", "exact"
    )
    unmatched_key = _make_search_key(
        make_script(_UNMATCHED_CODE_HASH, "type", "0x"), "lock", "exact"
    )

    assert assert_jsonrpc_result(rpc.call_full("get_indexer_tip", [])) is None
    assert (
        assert_jsonrpc_result(rpc.call_full("get_cells_capacity", [genesis_key]))
        is None
    )
    assert (
        assert_jsonrpc_result(rpc.call_full("get_cells_capacity", [unmatched_key]))
        is None
    )
    cells_page = assert_cells_page_schema(
        assert_jsonrpc_result(
            rpc.call_full("get_cells", [genesis_key, "asc", "0x10", None])
        ),
        with_data=True,
        backend=backend,
    )
    assert cells_page["objects"] == []

    # Remove init_tip_hash on the still-empty store and restart to index genesis block 0.
    managed = node.indexer_managed
    managed.stop(save_logs=False, clean=False)
    config = toml.load(node.ckb_toml_path)
    config.get("indexer_v2", {}).pop("init_tip_hash", None)
    Path(node.ckb_toml_path).write_text(toml.dumps(config), encoding="utf-8")

    managed.restart_in_place(wait_indexer=True)
    genesis_hash = rpc.get_block_hash("0x0")
    assert assert_indexer_tip_synced(rpc, 0, genesis_hash) == {
        "block_hash": genesis_hash,
        "block_number": "0x0",
    }

    IndexerAsserter(rpc, backend=backend).assert_inv_idx_02_cells_and_capacity(
        scan_chain_oracle(rpc, max_height=0),
        IndexerQuerySpec(genesis_key, "asc", 100, backend),
    )


# ---------------------------------------------------------------------------
# 2. IDX-ST-01: Event-driven watch_new_block sync catch-up (create & spend)
# ---------------------------------------------------------------------------


def _wait_initial_syncing_finished(
    node: CkbNode, backend: str, timeout: float = 15.0
) -> None:
    """Wait until `ckb_indexer_sync` finishes initial_syncing and subscribes `watch_new_block`."""
    log_path = Path(node.ckb_dir) / "node.log"
    wait_until(
        lambda: log_path.is_file()
        and "initial_syncing finished"
        in log_path.read_text(encoding="utf-8", errors="replace"),
        timeout=timeout,
        desc=f"[{backend}] initial_syncing finished before watch_new_block test",
    )


def _commit_tx_synced_per_block(
    rpc: Any, tx_dict: Dict[str, Any], timeout: float = 10.0
) -> Tuple[str, int, int]:
    """Commit `tx_dict` one block per stage, awaiting indexer catch-up after each block."""
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    assert tx_hash == calc_tx_hash(tx_dict)
    tx_resp: Dict[str, Any] = {}
    for stage in ("gap", "proposed", "committed"):
        wait_tx_pool_synced(rpc)
        tx_resp = mine_tx_to_state(rpc, tx_hash, stage)
        tip = rpc.get_tip_header()
        wait_for_indexer_tip(rpc, int(tip["number"], 16), tip["hash"], timeout=timeout)
    status = tx_resp["tx_status"]
    return tx_hash, int(status["block_number"], 16), int(status["tx_index"], 16)


# TEST-MAP: IDX-ST-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-01")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_sync_catchup_and_realtime_watch_new_block(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Indexer catches up in real time via `watch_new_block` across block 0, create, & spend.

    Advances each committed tx stage one block at a time (waiting for indexer catch-up per
    block) so `poll_interval=60` deterministically verifies real-time `watch_new_block`
    wakeups without tripping CKB v0.211.0's `util/indexer-sync/src/lib.rs:238-246`
    lost-wakeup bug when multiple blocks are mined in a single burst.
    """
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"st01_{backend}",
            premine_blocks=0,
            poll_interval=60,
        )
    )
    rpc = node.getClient()
    asserter = IndexerAsserter(rpc, backend=backend)
    assert asserter.assert_inv_idx_01_tip()["block_number"] == "0x0"
    _wait_initial_syncing_finished(node, backend)

    # Empty block #1 must catch up quickly via watch_new_block despite poll_interval=60.
    wait_for_indexer_tip(rpc, 1, _mine_template_block(rpc)["hash"], timeout=10.0)
    asserter.assert_inv_idx_01_tip()

    dev_ctx = discover_dev_context(rpc)
    contract = deploy_always_success(rpc, dev_ctx.account1_cell, dev_ctx)
    tracked_lock = make_script(contract.type_hash, "type", "0x5701")
    spec = IndexerQuerySpec(
        _make_search_key(tracked_lock, "lock", "exact"), "asc", 10, backend
    )

    create_tx = _build_funded_setup_tx(
        contract.change_cell,
        [
            OutputSpec(200 * _CKB, tracked_lock, None, "0x0102"),
            OutputSpec(300 * _CKB, tracked_lock, None, "0x0304"),
        ],
        [dev_ctx.secp256k1_dep_group, contract.cell_dep],
    )
    create_hash, create_height, _ = _commit_tx_synced_per_block(rpc, create_tx)
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [spec], expected_tip_number=create_height
    )

    cell_1 = make_output_cell_input(create_tx, 0)
    spend_hash, spend_height, _ = _commit_tx_synced_per_block(
        rpc,
        _build_always_success_tx(
            [cell_1],
            [
                OutputSpec(
                    cell_1.capacity - DEFAULT_TX_FEE, tracked_lock, None, "0x0506"
                )
            ],
            contract,
        ),
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [spec], expected_tip_number=spend_height
    )
    assert rpc.get_live_cell("0x0", create_hash)["status"] == "unknown"
    assert rpc.get_live_cell("0x0", spend_hash)["status"] == "live"


# ---------------------------------------------------------------------------
# 3. IDX-ST-02: Dual-node controlled Reorg full rollback (both backends)
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-ST-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-02")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_dual_node_controlled_reorg_full_rollback_and_shared_type(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Symmetric Reorg rollback recovers spent X, chained spend, & shared type_script (#1f4a9a)."""
    competing_node, target_node = _launch_competing_and_target(
        indexer_custom_node_factory, "st02", backend
    )
    cells, branches, ancestor = _prepare_reorg_fixture(competing_node, target_node)
    tgt_rpc = target_node.getClient()
    asserter = IndexerAsserter(tgt_rpc, backend=backend)

    lock_spec = IndexerQuerySpec(
        _make_search_key(cells.tracked_lock, "lock", "exact"), "asc", 10, backend
    )
    type_spec = IndexerQuerySpec(
        _make_search_key(cells.shared_type, "type", "exact"), "asc", 10, backend
    )

    # Old fork: X->Y (shared type_script) + same-block chained spend C_chain->M_mid->M_final.
    old_tip = _mine_template_block(
        tgt_rpc,
        transactions=[branches.old_tx, branches.tx_chain_1, branches.tx_chain_2],
    )
    wait_for_indexer_tip(
        tgt_rpc, int(old_tip["number"], 16), old_tip["hash"], timeout=15.0
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [lock_spec, type_spec], expected_tip_number=int(old_tip["number"], 16)
    )
    assert {
        cell["out_point"]["tx_hash"]
        for cell in asserter.collect_all_pages("get_cells", type_spec)
    } == {cells.setup_tx_hash, branches.old_tx_hash}

    # Winning chain on competing node overtakes and triggers Reorg.
    assert competing_node.getClient().get_tip_header()["hash"] == ancestor["hash"]
    _mine_template_block(
        competing_node.getClient(), transactions=[branches.blocker_tx, branches.new_tx]
    )
    new_tip = _mine_template_block(competing_node.getClient())
    _reconnect_and_sync(competing_node, target_node)

    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [lock_spec, type_spec], expected_tip_number=int(new_tip["number"], 16)
    )
    assert {
        (cell["out_point"]["tx_hash"], int(cell["out_point"]["index"], 16))
        for cell in asserter.collect_all_pages("get_cells", lock_spec)
    } == {
        (cells.sentinel.tx_hash, cells.sentinel.index),
        (cells.sentinel_typed.tx_hash, cells.sentinel_typed.index),
        (cells.cell_x.tx_hash, cells.cell_x.index),
        (cells.cell_chain.tx_hash, cells.cell_chain.index),
        (branches.new_tx_hash, 0),
    }
    assert [
        cell["out_point"] for cell in asserter.collect_all_pages("get_cells", type_spec)
    ] == [
        {
            "tx_hash": cells.sentinel_typed.tx_hash,
            "index": hex(cells.sentinel_typed.index),
        }
    ], f"[{backend}] shared type_script must survive rollback (#1f4a9a)"

    # Continue indexing by spending restored X -> Z on the winning chain.
    spend_x_hash, _, _ = _commit_tx(
        competing_node.getClient(),
        _build_always_success_tx(
            [cells.cell_x],
            [
                OutputSpec(
                    cells.cell_x.capacity - DEFAULT_TX_FEE,
                    cells.tracked_lock,
                    None,
                    "0xee01",
                )
            ],
            cells.contract,
        ),
    )
    final_height, _ = _sync_target_to_source(
        competing_node, target_node, wait_target_indexer=True
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [lock_spec, type_spec], expected_tip_number=final_height
    )
    assert tgt_rpc.get_live_cell("0x0", spend_x_hash)["status"] == "live"
    assert (
        tgt_rpc.get_live_cell(hex(cells.cell_x.index), cells.cell_x.tx_hash)["status"]
        == "unknown"
    )


# ---------------------------------------------------------------------------
# 4. IDX-ST-03: Filtered blocks rollback (PR #5300 symmetric across both backends)
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-ST-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-03")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_filtered_blocks_single_consecutive_and_mixed_rollback(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """PR #5300 symmetric rollback: single/3 filtered, both mixed orders, & spend restored X."""
    env = _prepare_filtered_reorg_env(indexer_custom_node_factory, backend)
    expected_ops = [
        (env.sentinel.tx_hash, env.sentinel.index),
        (env.cell_x.tx_hash, env.cell_x.index),
    ]
    expected_txs = [env.setup_tx_hash]

    _assert_filtered_indexed_state(
        env.target_node.getClient(),
        backend,
        env.tracked_lock,
        expected_ops,
        expected_txs,
    )

    for phase in env.phases:
        _run_filtered_phase(env, backend, phase, expected_ops, expected_txs)

    # Spend restored X -> Z after all 4 filtered-block rollback patterns succeed.
    spend_tx = _build_always_success_tx(
        [env.cell_x],
        [
            OutputSpec(
                env.cell_x.capacity - DEFAULT_TX_FEE,
                env.tracked_lock,
                None,
                "0x53ff",
            )
        ],
        env.contract,
    )
    spend_hash, _, _ = _commit_tx(env.competing_node.getClient(), spend_tx)
    _sync_target_to_source(
        env.competing_node, env.target_node, wait_target_indexer=True
    )

    final_ops = [
        op for op in expected_ops if op != (env.cell_x.tx_hash, env.cell_x.index)
    ] + [(spend_hash, 0)]
    _assert_filtered_indexed_state(
        env.target_node.getClient(),
        backend,
        env.tracked_lock,
        final_ops,
        expected_txs + [spend_hash],
    )


# ---------------------------------------------------------------------------
# 5. IDX-ST-04: truncate stall (FIND-IDX-09) & auto-rollback after old_tip + 1
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-ST-04
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-IDX-09")
@pytest.mark.atomic_ids("IDX-ST-04")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_truncate_stalls_with_ghost_cells_then_heals_after_old_tip_plus_one(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Lock `FIND-IDX-09` (`util/indexer-sync/src/lib.rs:150-182,285-292`) full lifecycle.

    Current CKB behavior: `try_loop_sync()` only probes `get_block_by_number(tip_number + 1)`.
    After `truncate(hash_10)` from `old_tip=15`, both RocksDB Indexer and RichIndexer remain
    stalled at `(15, old_hash_15)` serving ghost cell `U` (even while new chain blocks 11..15
    are mined), until block `16 (old_tip + 1)` triggers parent-hash mismatch cascade rollback.
    When upstream fixes `FIND-IDX-09`, indexer tip should roll back immediately to height 10.
    """
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"st04_{backend}",
            premine_blocks=0,
            poll_interval=1,
        )
    )
    rpc = node.getClient()
    fix = _prepare_truncate_fixture(rpc, backend)
    asserter = IndexerAsserter(rpc, backend=backend)
    spec = IndexerQuerySpec(
        _make_search_key(fix.tracked_lock, "lock", "exact"), "asc", 20, backend
    )

    # Truncate main chain back to height 10 and clear pool so tx_u cannot re-enter.
    rpc.truncate(fix.hash_10)
    rpc.clear_tx_pool()
    assert rpc.get_tip_block_number() == 10
    assert rpc.get_tip_header()["hash"] == fix.hash_10
    assert rpc.get_live_cell("0x0", fix.tx_u_hash)["status"] == "unknown"

    # Stall #1 (height 10): indexer stays at old_tip=15 serving ghost cell U.
    expected_stalled_tip = {"block_hash": fix.old_hash_15, "block_number": "0xf"}
    assert rpc.get_indexer_tip() == expected_stalled_tip
    assert any(
        cell["out_point"] == {"tx_hash": fix.tx_u_hash, "index": "0x0"}
        for cell in asserter.collect_all_pages("get_cells", spec)
    ), f"[{backend}] expected ghost cell U during FIND-IDX-09 stall"
    assert rpc.get_cells_capacity(spec.search_key) == fix.cap_with_u

    # Replacement chain 11..15 creates cell V and fires 5 watch_new_block notifications.
    tx_v = _build_always_success_tx(
        [fix.cell_f2],
        [
            OutputSpec(
                fix.cell_f2.capacity - DEFAULT_TX_FEE,
                fix.tracked_lock,
                None,
                "0xbeef04",
            )
        ],
        fix.contract,
    )
    tx_v_hash, v_height, _ = _commit_tx(rpc, tx_v)
    assert 11 <= v_height <= 15
    if v_height < 15:
        mine_empty_blocks(rpc, 15 - v_height)
    assert rpc.get_tip_block_number() == 15
    assert rpc.get_block_hash("0xf") != fix.old_hash_15

    # Stall #2 (replacement height 15 == old_tip): indexer STILL stalls at old_hash_15.
    assert rpc.get_indexer_tip() == expected_stalled_tip
    stalled_ops = {
        (cell["out_point"]["tx_hash"], int(cell["out_point"]["index"], 16))
        for cell in asserter.collect_all_pages("get_cells", spec)
    }
    assert (fix.tx_u_hash, 0) in stalled_ops and (tx_v_hash, 0) not in stalled_ops

    # Block 16 (old_tip + 1) triggers cascade rollback 15->10 and re-appends 11..16.
    header_16 = _mine_template_block(rpc)
    assert int(header_16["number"], 16) == 16
    wait_for_indexer_tip(rpc, 16, header_16["hash"], timeout=15.0)

    asserter.assert_inv_idx_07_recovery_matches_oracle([spec], expected_tip_number=16)
    healed_ops = {
        (cell["out_point"]["tx_hash"], int(cell["out_point"]["index"], 16))
        for cell in asserter.collect_all_pages("get_cells", spec)
    }
    assert (fix.tx_u_hash, 0) not in healed_ops, "Ghost cell U must be purged at 16"
    assert (tx_v_hash, 0) in healed_ops, "Replacement cell V must be indexed at 16"


# ---------------------------------------------------------------------------
# 6. IDX-ST-06: Mid-pagination Reorg cursor safety (both backends)
# ---------------------------------------------------------------------------


def _assert_stale_cursors_canonical(
    tgt_rpc: Any,
    backend: str,
    setup: PaginationReorgSetup,
    cursors: Tuple[str, str],
    new_tip_height: int,
) -> None:
    """Replay old-fork cell & tx cursors in both orders and assert zero ghost leakage."""
    oracle = scan_chain_oracle(tgt_rpc, max_height=new_tip_height)
    canonical_tx_hashes = {rec.tx_hash for rec in oracle.tx_history}
    asserter = IndexerAsserter(tgt_rpc, backend=backend)

    for order in ("asc", "desc"):
        cell_page = assert_cells_page_schema(
            assert_jsonrpc_result(
                tgt_rpc.call_full(
                    "get_cells",
                    [
                        _make_search_key(setup.tracked_lock, "lock", "exact"),
                        order,
                        "0x10",
                        cursors[0],
                    ],
                )
            ),
            with_data=True,
            backend=backend,
        )
        for cell in cell_page["objects"]:
            op_key = (
                cell["out_point"]["tx_hash"],
                int(cell["out_point"]["index"], 16),
            )
            assert op_key in oracle.live_cells
            assert cell["out_point"]["tx_hash"] != setup.old_tx_hash
        asserter.assert_inv_idx_04_live_cell_cross_check(cell_page["objects"])

        tx_page = assert_transactions_page_schema(
            assert_jsonrpc_result(
                tgt_rpc.call_full(
                    "get_transactions",
                    [
                        _make_search_key(
                            setup.tracked_lock, "lock", "exact", grouped=True
                        ),
                        order,
                        "0x10",
                        cursors[1],
                    ],
                )
            ),
            grouped=True,
            backend=backend,
        )
        for entry in tx_page["objects"]:
            assert entry["tx_hash"] in canonical_tx_hashes
            assert entry["tx_hash"] != setup.old_tx_hash


# TEST-MAP: IDX-ST-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-06")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_mid_pagination_reorg_old_cursor_returns_only_canonical_cells(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """Replaying an old-fork pagination cursor after Reorg never crashes or leaks ghosts."""
    setup = _prepare_pagination_reorg_setup(indexer_custom_node_factory, backend)
    tgt_rpc = setup.target_node.getClient()

    old_tip = _mine_template_block(tgt_rpc, transactions=[setup.old_tx])
    wait_for_indexer_tip(
        tgt_rpc, int(old_tip["number"], 16), old_tip["hash"], timeout=15.0
    )

    page1_cells = assert_cells_page_schema(
        tgt_rpc.get_cells(
            _make_search_key(setup.tracked_lock, "lock", "exact"), "asc", "0x2", None
        ),
        with_data=True,
        backend=backend,
    )
    assert len(page1_cells["objects"]) == 2
    assert page1_cells["objects"][1]["out_point"]["tx_hash"] == setup.old_tx_hash

    page1_txs = assert_transactions_page_schema(
        tgt_rpc.get_transactions(
            _make_search_key(setup.tracked_lock, "lock", "exact", grouped=True),
            "asc",
            "0x2",
            None,
        ),
        grouped=True,
        backend=backend,
    )
    assert len(page1_txs["objects"]) == 2
    assert page1_txs["objects"][1]["tx_hash"] == setup.old_tx_hash

    comp_rpc = setup.competing_node.getClient()
    assert comp_rpc.get_tip_header()["hash"] == setup.ancestor["hash"]
    _mine_template_block(comp_rpc, transactions=[setup.blocker_tx, setup.new_tx])
    new_tip = _mine_template_block(comp_rpc)
    _reconnect_and_sync(setup.competing_node, setup.target_node)

    _assert_stale_cursors_canonical(
        tgt_rpc,
        backend,
        setup,
        (page1_cells["last_cursor"], page1_txs["last_cursor"]),
        int(new_tip["number"], 16),
    )


# ---------------------------------------------------------------------------
# 7. IDX-ST-07: Graceful SIGTERM restart persistence & incremental sync
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-ST-07
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-07")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_graceful_sigterm_restart_preserves_reorg_state_and_incremental_sync(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """SIGTERM restart preserves post-reorg 4-method snapshot byte-for-byte & continues sync."""
    competing_node, target_node = _launch_competing_and_target(
        indexer_custom_node_factory, "st07", backend
    )
    cells, branches, ancestor = _prepare_reorg_fixture(competing_node, target_node)
    _, new_tip = _execute_controlled_reorg(
        competing_node, target_node, branches, ancestor
    )

    tgt_rpc = target_node.getClient()
    lock_key = _make_search_key(cells.tracked_lock, "lock", "exact")
    before_snapshot = _capture_full_snapshot(tgt_rpc, backend, lock_key)
    toml_before = Path(target_node.ckb_toml_path).read_bytes()

    target_node.indexer_managed.restart_in_place(wait_indexer=True)
    assert Path(target_node.ckb_toml_path).read_bytes() == toml_before
    assert _capture_full_snapshot(tgt_rpc, backend, lock_key) == before_snapshot

    asserter = IndexerAsserter(tgt_rpc, backend=backend)
    lock_spec = IndexerQuerySpec(lock_key, "asc", 10, backend)
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [lock_spec], expected_tip_number=int(new_tip["number"], 16)
    )

    spend_hash, _, _ = _commit_tx(
        competing_node.getClient(),
        _build_always_success_tx(
            [cells.cell_x],
            [
                OutputSpec(
                    cells.cell_x.capacity - DEFAULT_TX_FEE,
                    cells.tracked_lock,
                    None,
                    "0x5707",
                )
            ],
            cells.contract,
        ),
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [lock_spec],
        expected_tip_number=_sync_target_to_source(
            competing_node, target_node, wait_target_indexer=True
        )[0],
    )
    assert tgt_rpc.get_live_cell("0x0", spend_hash)["status"] == "live"


# ---------------------------------------------------------------------------
# 8. IDX-ST-08 (L2): SIGKILL crash recovery consistency (both backends)
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-ST-08
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-ST-08")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_sigkill_crash_recovery_consistency(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """SIGKILL mid-sync recovers cleanly via RocksDB WAL / SQLite journal & matches Oracle."""
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"st08_{backend}",
            premine_blocks=0,
        )
    )
    rpc = node.getClient()
    contract, tracked_lock, cell_c1, _ = _seed_simple_lifecycle_chain(rpc, "0x5708")

    _sigkill_under_active_mining(node)

    node.indexer_managed.restart_in_place(wait_indexer=True)
    wait_tx_pool_synced(rpc, timeout=25.0)
    asserter = IndexerAsserter(rpc, backend=backend)
    spec = IndexerQuerySpec(
        _make_search_key(tracked_lock, "lock", "exact"), "asc", 20, backend
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [spec], expected_tip_number=rpc.get_tip_block_number()
    )

    post_tx = _build_always_success_tx(
        [cell_c1],
        [OutputSpec(cell_c1.capacity - DEFAULT_TX_FEE, tracked_lock, None, "0x5708ff")],
        contract,
    )
    post_hash, post_height, _ = _commit_tx(rpc, post_tx)
    wait_for_indexer_tip(
        rpc, post_height, rpc.get_block_hash(hex(post_height)), timeout=15.0
    )
    asserter.assert_inv_idx_07_recovery_matches_oracle(
        [spec], expected_tip_number=post_height
    )
    assert rpc.get_live_cell("0x0", post_hash)["status"] == "live"


# ---------------------------------------------------------------------------
# 9. IDX-ST-09: ckb reset-data --indexer / --rich-indexer wipe & rebuild
# ---------------------------------------------------------------------------


# TEST-MAP: IDX-ST-09
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-ST-09")
@pytest.mark.parametrize("backend", _BACKENDS)
def test_reset_data_wipes_indexer_only_and_rebuilds_from_genesis(
    indexer_custom_node_factory: Callable[..., CkbNode],
    backend: str,
) -> None:
    """`ckb reset-data` deletes only target indexer dir, keeps `data/db`, and rebuilds cleanly."""
    node = indexer_custom_node_factory(
        spec=IndexerNodeSpec(
            backend=backend,
            name=f"st09_{backend}",
            premine_blocks=0,
        )
    )
    rpc = node.getClient()
    _, tracked_lock, _, _ = _seed_simple_lifecycle_chain(rpc, "0x5709")

    lock_key = _make_search_key(tracked_lock, "lock", "exact")
    before_snapshot = _capture_full_snapshot(rpc, backend, lock_key)
    tip_before = int(before_snapshot["tip"]["block_number"], 16)
    assert tip_before >= 3

    managed = node.indexer_managed
    managed.stop(save_logs=False, clean=False)

    ckb_dir = Path(node.ckb_dir)
    chain_db_dir = ckb_dir / "data" / "db"
    target_store_dir = (
        ckb_dir / "data" / "indexer" / ("store" if backend == "indexer" else "sqlite")
    )
    assert chain_db_dir.is_dir() and target_store_dir.exists()

    reset_flag = "--indexer" if backend == "indexer" else "--rich-indexer"
    reset_res = subprocess.run(
        ["./ckb", "reset-data", reset_flag, "--force"],
        cwd=str(ckb_dir),
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert reset_res.returncode == 0, (
        f"ckb reset-data {reset_flag} failed (rc={reset_res.returncode}): "
        f"stdout={reset_res.stdout!r}, stderr={reset_res.stderr!r}"
    )
    assert not target_store_dir.exists()
    assert chain_db_dir.is_dir() and any(chain_db_dir.iterdir())

    managed.restart_in_place(wait_indexer=True)
    assert rpc.get_tip_block_number() == tip_before
    assert _capture_full_snapshot(rpc, backend, lock_key) == before_snapshot

    IndexerAsserter(rpc, backend=backend).assert_inv_idx_07_recovery_matches_oracle(
        [IndexerQuerySpec(lock_key, "asc", 20, backend)],
        expected_tip_number=tip_before,
    )
