"""Legacy `get_transactions` search-mode suite decoupled onto lightweight dual nodes.

Replaces the legacy 2-node 1,100-block `node_fixture.get_cluster_indexer` and
`ckb-cli` contract helpers with isolated 15-block `indexer_light_node` backends
and pure-Python transaction construction, removes the unused dead helper, and
fixes the `FIND-IDX-15` silent pass bug where missing `pytest.raises` allowed
an unexpected success to pass.
"""

from contextlib import ExitStack
from typing import Iterator, List, Tuple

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
    make_output_cell_input,
    mine_tx_to_state,
)
from framework.light_fixture import DEFAULT_PREMINE_BLOCKS
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    connect_and_sync_indexer_pair,
    indexer_light_node,
)


@pytest.fixture(scope="module", name="get_transactions_pair")
def fixture_get_transactions_pair(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[CkbNode, CkbNode]]:
    """Synced lightweight RocksDB Indexer + SQLite RichIndexer pair (15 blocks)."""
    with ExitStack() as stack:
        indexer_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="indexer",
                    name="rpc_get_txs_idx",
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
                    name="rpc_get_txs_rich",
                    premine_blocks=0,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_and_sync_indexer_pair(indexer_node, rich_node)
        yield (indexer_node, rich_node)


def _commit_typed_outputs(
    client: object,
    funding_cell: object,
    outputs: List[OutputSpec],
    deps: List[dict],
) -> Tuple[str, dict]:
    """Build, submit, and commit a signed tx carrying `outputs` plus a change cell."""
    change_cap = (
        funding_cell.capacity - sum(spec.capacity for spec in outputs) - DEFAULT_TX_FEE
    )
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[funding_cell],
            fee=DEFAULT_TX_FEE,
            outputs=outputs + [OutputSpec(change_cap, dict(funding_cell.lock))],
            cell_deps=deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(tx_dict, "passthrough")
    mine_tx_to_state(client, tx_hash, "committed")
    return tx_hash, tx_dict


def _seed_typed_transactions(
    indexer_node: CkbNode, rich_node: CkbNode
) -> Tuple[str, str]:
    """Deploy `always_success` (TYPE_ID) and commit typed transactions in pure Python."""
    client = indexer_node.getClient()
    ctx = discover_dev_context(client)
    contract = deploy_always_success(
        client, ctx.account1_cell, ctx, private_key=ACCOUNT_PRIVATE_1
    )
    type_script = make_script(contract.type_hash, "type", "0x02")
    cell_cap = 200 * SHANNON_PER_CKB
    deps = [ctx.secp256k1_dep_group, contract.cell_dep]

    first_invoke_hash, first_tx = _commit_typed_outputs(
        client,
        contract.change_cell,
        [OutputSpec(cell_cap, dict(ctx.account1_cell.lock), type_script, "0x0101")],
        deps,
    )
    more_data = [f"0x{i:02x}{i:02x}" for i in range(2, 10)] + ["0xffff00000000ffff"]
    more_outputs = [
        OutputSpec(cell_cap, dict(ctx.account1_cell.lock), type_script, data)
        for data in more_data
    ]
    _commit_typed_outputs(
        client, make_output_cell_input(first_tx, 1), more_outputs, deps
    )
    connect_and_sync_indexer_pair(indexer_node, rich_node)
    return contract.type_hash, first_invoke_hash


def _query_first_tx_block_numbers(
    nodes: Tuple[CkbNode, ...], codehash: str, args: str, search_mode: str
) -> List[str]:
    """Query `get_transactions` across `nodes` and return first `block_number`s."""
    results: List[str] = []
    search_key = {
        "script": {"code_hash": codehash, "hash_type": "type", "args": args},
        "script_type": "type",
        "script_search_mode": search_mode,
    }
    for node in nodes:
        ret = node.getClient().get_transactions(search_key, "asc", "0xff", None)
        results.append(ret["objects"][0]["block_number"])
    return results


class TestGetTransactions:  # pylint: disable=too-few-public-methods
    """Legacy `get_transactions` search-mode and filter rejection regression checks."""

    def test_get_transactions(
        self, get_transactions_pair: Tuple[CkbNode, CkbNode]
    ) -> None:
        indexer_node, rich_node = get_transactions_pair
        codehash, first_invoke_hash = _seed_typed_transactions(indexer_node, rich_node)
        first_tx_info = indexer_node.getClient().get_transaction(first_invoke_hash)
        expected_block = first_tx_info["tx_status"]["block_number"]

        # prefix search mode on both backends
        assert _query_first_tx_block_numbers(
            get_transactions_pair, codehash, "0x02", "prefix"
        ) == [expected_block, expected_block]

        # exact search mode on both backends
        assert _query_first_tx_block_numbers(
            get_transactions_pair, codehash, "0x02", "exact"
        ) == [expected_block, expected_block]

        # partial search mode on RichIndexer
        assert _query_first_tx_block_numbers(
            (rich_node,), codehash, "0x02", "partial"
        ) == [expected_block]

        # filter.output_data is unsupported by plain RocksDB Indexer across all modes
        for filter_mode in ("prefix", "exact", "partial"):
            search_key = {
                "script": {"code_hash": codehash, "hash_type": "type", "args": "0x02"},
                "script_type": "type",
                "script_search_mode": "exact",
                "filter": {
                    "output_data": "0x02",
                    "output_data_filter_mode": filter_mode,
                },
            }
            with pytest.raises(Exception) as exc_info:
                indexer_node.getClient().get_transactions(
                    search_key, "asc", "0xff", None
                )
            assert (
                "Invalid params doesn't support search_key.filter.output_data parameter"
            ) in str(exc_info.value), f"Unexpected exception: {exc_info.value}"
