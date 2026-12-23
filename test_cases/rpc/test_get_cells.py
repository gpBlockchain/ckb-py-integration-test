"""Legacy `get_cells` filter-mode regression suite decoupled onto lightweight dual nodes.

Replaces the legacy 2-node 1,100-block `node_fixture.get_cluster_indexer` and
`ckb-cli` contract helpers with isolated 15-block `indexer_light_node` backends
and pure-Python transaction construction, and fixes the `FIND-IDX-15` silent
pass bug where missing `pytest.raises` allowed an unexpected success to pass.
"""

from contextlib import ExitStack
from typing import Any, Dict, Iterator, List, Tuple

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


def _query_output_data(
    nodes: Tuple[CkbNode, CkbNode], search_key: Dict[str, Any]
) -> List[str]:
    """Query `get_cells` on both backends and collect the first matching `output_data`."""
    results: List[str] = []
    for node in nodes:
        ret = node.getClient().get_cells(search_key, "asc", "0xff", None)
        results.append(ret["objects"][0]["output_data"])
    return results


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
        codehash = _seed_typed_cells(indexer_node, rich_node)

        # output_data_filter_mode: prefix
        assert _query_output_data(
            get_cells_pair, _make_search_key(codehash, "0x01", "prefix")
        ) == ["0x0101", "0x0101"]
        assert _query_output_data(
            get_cells_pair, _make_search_key(codehash, "0x02", "prefix")
        ) == ["0x0202", "0x0202"]

        # output_data_filter_mode: exact
        assert _query_output_data(
            get_cells_pair, _make_search_key(codehash, "0x0303", "exact")
        ) == ["0x0303", "0x0303"]

        # output_data_filter_mode: partial
        assert _query_output_data(
            get_cells_pair, _make_search_key(codehash, "0x00000000ffff", "partial")
        ) == ["0xffff00000000ffff", "0xffff00000000ffff"]

        # script_search_mode: prefix
        assert _query_output_data(
            get_cells_pair, _make_search_key(codehash, "0x01", "prefix", "prefix")
        ) == ["0x0101", "0x0101"]

        # script_search_mode: exact
        assert _query_output_data(
            get_cells_pair, _make_search_key(codehash, "0x02", "prefix", "exact")
        ) == ["0x0202", "0x0202"]

        # script_search_mode: partial is rejected by plain RocksDB Indexer
        partial_key = _make_search_key(codehash, "0x02", "prefix", "partial")
        with pytest.raises(Exception) as exc_info:
            indexer_node.getClient().get_cells(partial_key, "asc", "0xff", None)
        assert (
            "Invalid params the CKB indexer doesn't support "
            "search_key.script_search_mode partial search mode"
        ) in str(exc_info.value), f"Unexpected exception: {exc_info.value}"
