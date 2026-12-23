"""Legacy `get_cells` filter-mode regression suite decoupled onto lightweight dual nodes.

Replaces the legacy 2-node 1,100-block `node_fixture.get_cluster_indexer` and
`ckb-cli` contract helpers with isolated 15-block `indexer_light_node` backends
and pure-Python transaction construction, fixes `FIND-IDX-15`, and reconciles
full out-point sets, capacities, data, and block anchors across both backends.
"""

from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    deploy_always_success,
    make_script,
)
from framework.helper.tx_pool_builder import (
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
    mine_tx_to_state,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
)
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    connect_and_sync_indexer_pair,
    indexer_light_node,
)


@dataclass(frozen=True)
class _SeededCell:
    """Metadata for a uniquely identifiable seeded test cell."""

    tx_hash: str
    index: int
    block_number: str
    tx_index: str
    type_args: str
    output_data: str
    capacity_hex: str

    def as_tuple(self) -> Tuple[str, str, str, str, str, str, str]:
        return (
            self.tx_hash,
            hex(self.index),
            self.block_number,
            self.tx_index,
            self.type_args,
            self.output_data,
            self.capacity_hex,
        )


@pytest.fixture(scope="module", name="get_cells_pair")
def fixture_get_cells_pair(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[CkbNode, CkbNode]]:
    """Synced lightweight RocksDB Indexer + SQLite RichIndexer pair (15 blocks)."""
    with ExitStack() as stack:
        indexer_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="indexer",
                    name="rpc_get_cells_idx",
                    premine_blocks=DEFAULT_PREMINE_BLOCKS,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        rich_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="rich_indexer",
                    name="rpc_get_cells_rich",
                    premine_blocks=0,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_and_sync_indexer_pair(indexer_node, rich_node)
        yield (indexer_node, rich_node)


def _seed_typed_cells(
    indexer_node: CkbNode, rich_node: CkbNode
) -> Tuple[str, Dict[str, _SeededCell]]:
    """Deploy `always_success` (TYPE_ID) and commit distinguishable typed cells."""
    client = indexer_node.getClient()
    ctx = discover_dev_context(client)
    contract = deploy_always_success(
        client, ctx.account1_cell, ctx, private_key=ACCOUNT_PRIVATE_1
    )
    # Distinct (label, type_args, data, capacity_ckb) so every filter & search mode
    # hits a strictly unique out-point/capacity set.
    specs: List[Tuple[str, str, str, int]] = [
        ("exact_0101", "0x02", "0x0101", 150),
        ("exact_0202", "0x02", "0x0202", 200),
        ("exact_0303", "0x02", "0x0303", 250),
        ("exact_0404", "0x02", "0x0404", 300),
        ("exact_ff_tail", "0x02", "0xffff00000000ffff", 350),
        ("prefix_ext_0101", "0x02aa", "0x0101", 400),
        ("partial_mid_0202", "0xaa02bb", "0x0202", 450),
    ]
    outputs = [
        OutputSpec(
            cap_ckb * SHANNON_PER_CKB,
            dict(ctx.account1_cell.lock),
            make_script(contract.type_hash, "type", type_args),
            data,
        )
        for _, type_args, data, cap_ckb in specs
    ]
    change_cap = (
        contract.change_cell.capacity
        - sum(spec.capacity for spec in outputs)
        - DEFAULT_TX_FEE
    )
    outputs.append(OutputSpec(change_cap, dict(ctx.account1_cell.lock)))
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=outputs,
            cell_deps=[ctx.secp256k1_dep_group, contract.cell_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(tx_dict, "passthrough")
    tx_info = mine_tx_to_state(client, tx_hash, "committed")
    connect_and_sync_indexer_pair(indexer_node, rich_node)

    block_number = tx_info["tx_status"]["block_number"]
    tx_index = tx_info["tx_status"]["tx_index"]
    seeded = {
        label: _SeededCell(
            tx_hash=tx_hash,
            index=idx,
            block_number=block_number,
            tx_index=tx_index,
            type_args=type_args,
            output_data=data,
            capacity_hex=hex(cap_ckb * SHANNON_PER_CKB),
        )
        for idx, (label, type_args, data, cap_ckb) in enumerate(specs)
    }
    return contract.type_hash, seeded


def _assert_cells_exact_on_nodes(
    nodes: Sequence[CkbNode],
    search_key: Dict[str, Any],
    expected_cells: Sequence[_SeededCell],
) -> None:
    """Assert exact deduplicated `(out_point, block, tx_idx, args, data, cap)` on nodes."""
    expected_tuples = [cell.as_tuple() for cell in expected_cells]
    expected_set = set(expected_tuples)
    for node in nodes:
        resp = node.getClient().call_full(
            "get_cells", [search_key, "asc", "0xff", None]
        )
        result = assert_jsonrpc_result(resp)
        actual_tuples = [
            (
                obj["out_point"]["tx_hash"],
                obj["out_point"]["index"],
                obj["block_number"],
                obj["tx_index"],
                obj["output"]["type"]["args"],
                obj["output_data"],
                obj["output"]["capacity"],
            )
            for obj in result["objects"]
        ]
        assert len(actual_tuples) == len(
            set(actual_tuples)
        ), f"Duplicate cells returned on {node.rpcUrl}: {actual_tuples}"
        assert set(actual_tuples) == expected_set, (
            f"Cells mismatch on {node.rpcUrl}: "
            f"actual={actual_tuples}, expected={expected_tuples}"
        )


def _make_search_key(
    codehash: str,
    output_data: str,
    output_data_filter_mode: str,
    script_search_mode: str = "",
) -> Dict[str, Any]:
    """Build a `get_cells` search key for type script `args="0x02"`."""
    search_key: Dict[str, Any] = {
        "script": {"code_hash": codehash, "hash_type": "type", "args": "0x02"},
        "script_type": "type",
        "filter": {
            "output_data": output_data,
            "output_data_filter_mode": output_data_filter_mode,
        },
    }
    if script_search_mode:
        search_key["script_search_mode"] = script_search_mode
    return search_key


class TestGetCells:  # pylint: disable=too-few-public-methods
    """Legacy `get_cells` output_data & script_search_mode regression checks."""

    def test_get_cells_output_data_filter_mode(
        self, get_cells_pair: Tuple[CkbNode, CkbNode]
    ) -> None:
        indexer_node, rich_node = get_cells_pair
        codehash, seeded = _seed_typed_cells(indexer_node, rich_node)

        # Default script_search_mode is prefix (`0x02` matches `0x02` & `0x02aa`)
        _assert_cells_exact_on_nodes(
            get_cells_pair,
            _make_search_key(codehash, "0x01", "prefix"),
            [seeded["exact_0101"], seeded["prefix_ext_0101"]],
        )
        _assert_cells_exact_on_nodes(
            get_cells_pair,
            _make_search_key(codehash, "0x02", "prefix"),
            [seeded["exact_0202"]],
        )
        _assert_cells_exact_on_nodes(
            get_cells_pair,
            _make_search_key(codehash, "0x0303", "exact"),
            [seeded["exact_0303"]],
        )
        _assert_cells_exact_on_nodes(
            get_cells_pair,
            _make_search_key(codehash, "0x00000000ffff", "partial"),
            [seeded["exact_ff_tail"]],
        )

        # Explicit script_search_mode: prefix vs exact distinguishable via `0x02aa`
        _assert_cells_exact_on_nodes(
            get_cells_pair,
            _make_search_key(codehash, "0x01", "prefix", "prefix"),
            [seeded["exact_0101"], seeded["prefix_ext_0101"]],
        )
        _assert_cells_exact_on_nodes(
            get_cells_pair,
            _make_search_key(codehash, "0x01", "prefix", "exact"),
            [seeded["exact_0101"]],
        )

        # script_search_mode: partial succeeds on RichIndexer (adds `0xaa02bb`)
        # and is strictly rejected (-1200) by plain RocksDB Indexer
        partial_key = _make_search_key(codehash, "0x02", "prefix", "partial")
        _assert_cells_exact_on_nodes(
            (rich_node,),
            partial_key,
            [seeded["exact_0202"], seeded["partial_mid_0202"]],
        )
        idx_err_resp = indexer_node.getClient().call_full(
            "get_cells", [partial_key, "asc", "0xff", None]
        )
        assert_jsonrpc_error(
            idx_err_resp,
            -1200,
            "Invalid params the CKB indexer doesn't support "
            "search_key.script_search_mode partial search mode",
        )
