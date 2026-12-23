"""Legacy `get_cells_capacity` filter-mode suite decoupled onto lightweight dual nodes.

Replaces the legacy 2-node 1,100-block `node_fixture.get_cluster_indexer` and
`ckb-cli` contract helpers with isolated 15-block `indexer_light_node` backends
and pure-Python transaction construction, and fixes the `FIND-IDX-15` silent
pass bug where missing `pytest.raises` allowed an unexpected success to pass.
"""

from contextlib import ExitStack
from typing import Any, Dict, Iterator, Tuple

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
from framework.light_fixture import DEFAULT_PREMINE_BLOCKS
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    connect_and_sync_indexer_pair,
    indexer_light_node,
)


@pytest.fixture(scope="module", name="get_cells_capacity_pair")
def fixture_get_cells_capacity_pair(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[CkbNode, CkbNode]]:
    """Synced lightweight RocksDB Indexer + SQLite RichIndexer pair (15 blocks)."""
    with ExitStack() as stack:
        indexer_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="indexer",
                    name="rpc_get_cells_cap_idx",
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
                    name="rpc_get_cells_cap_rich",
                    premine_blocks=0,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_and_sync_indexer_pair(indexer_node, rich_node)
        yield (indexer_node, rich_node)


def _seed_typed_cells(indexer_node: CkbNode, rich_node: CkbNode) -> str:
    """Deploy `always_success` (TYPE_ID) and commit 10 typed data cells in pure Python."""
    client = indexer_node.getClient()
    ctx = discover_dev_context(client)
    contract = deploy_always_success(
        client, ctx.account1_cell, ctx, private_key=ACCOUNT_PRIVATE_1
    )
    type_script = make_script(contract.type_hash, "type", "0x02")
    cell_cap = 200 * SHANNON_PER_CKB
    data_items = [f"0x{i:02x}{i:02x}" for i in range(1, 10)] + ["0xffff00000000ffff"]
    outputs = [
        OutputSpec(cell_cap, dict(ctx.account1_cell.lock), type_script, data)
        for data in data_items
    ]
    change_cap = (
        contract.change_cell.capacity - cell_cap * len(outputs) - DEFAULT_TX_FEE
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
    mine_tx_to_state(client, tx_hash, "committed")
    connect_and_sync_indexer_pair(indexer_node, rich_node)
    return contract.type_hash


def _assert_capacity_parity(
    nodes: Tuple[CkbNode, CkbNode],
    search_key: Dict[str, Any],
    expected_data: str,
) -> None:
    """Assert `get_cells` data and dual-backend `get_cells_capacity` parity."""
    indexer_node, rich_node = nodes
    cells_ret = indexer_node.getClient().get_cells(search_key, "asc", "0xff", None)
    cap_indexer = indexer_node.getClient().get_cells_capacity(search_key)
    cap_rich = rich_node.getClient().get_cells_capacity(search_key)
    assert cells_ret["objects"][0]["output_data"] == expected_data
    assert (
        cap_rich["capacity"]
        == cap_indexer["capacity"]
        == cells_ret["objects"][0]["output"]["capacity"]
    )


def _make_search_key(
    codehash: str, output_data: str, filter_mode: str
) -> Dict[str, Any]:
    return {
        "script": {"code_hash": codehash, "hash_type": "type", "args": "0x02"},
        "script_type": "type",
        "filter": {
            "output_data": output_data,
            "output_data_filter_mode": filter_mode,
        },
    }


class TestGetCellsCapacity:  # pylint: disable=too-few-public-methods
    """Legacy `get_cells_capacity` output_data filter-mode regression checks."""

    def test_get_cells_capacity_output_data_filter_mode(
        self, get_cells_capacity_pair: Tuple[CkbNode, CkbNode]
    ) -> None:
        indexer_node, rich_node = get_cells_capacity_pair
        codehash = _seed_typed_cells(indexer_node, rich_node)

        # output_data_filter_mode: prefix / exact / partial
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x01", "prefix"),
            "0x0101",
        )
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x02", "prefix"),
            "0x0202",
        )
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x0303", "exact"),
            "0x0303",
        )
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x00000000ffff", "partial"),
            "0xffff00000000ffff",
        )

        # script_search_mode: partial is rejected by plain RocksDB Indexer
        partial_key = _make_search_key(codehash, "0x00000000ffff", "partial")
        partial_key["script_search_mode"] = "partial"
        with pytest.raises(Exception) as exc_info:
            indexer_node.getClient().get_cells_capacity(partial_key)
        assert (
            "CKB indexer doesn't support search_key.script_search_mode "
            "partial search mode"
        ) in str(exc_info.value), f"Unexpected exception: {exc_info.value}"
