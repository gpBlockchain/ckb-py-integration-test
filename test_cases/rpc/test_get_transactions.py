"""Legacy `get_transactions` search-mode suite decoupled onto lightweight dual nodes.

Replaces the legacy 2-node 1,100-block `node_fixture.get_cluster_indexer` and
`ckb-cli` contract helpers with isolated 15-block `indexer_light_node` backends
and pure-Python transaction construction, removes the unused dead helper, fixes
`FIND-IDX-15`, and verifies full `(tx_hash, block_number, io_type, io_index)`
multisets across `exact`, `prefix`, and `partial` modes on both backends.
"""

from collections import Counter
from contextlib import ExitStack
from typing import Dict, Iterator, List, Sequence, Tuple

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

TxIoRecord = Tuple[str, str, str, str]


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


def _commit_single_typed_tx(
    client: object,
    funding_cell: object,
    output_spec: OutputSpec,
    deps: List[dict],
) -> Tuple[TxIoRecord, object]:
    """Commit one single-typed-output tx and return `(TxIoRecord, next_change_cell)`."""
    change_cap = funding_cell.capacity - output_spec.capacity - DEFAULT_TX_FEE
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[funding_cell],
            fee=DEFAULT_TX_FEE,
            outputs=[output_spec, OutputSpec(change_cap, dict(funding_cell.lock))],
            cell_deps=deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(tx_dict, "passthrough")
    tx_info = mine_tx_to_state(client, tx_hash, "committed")
    record = (tx_hash, tx_info["tx_status"]["block_number"], "output", "0x0")
    return record, make_output_cell_input(tx_dict, 1)


def _seed_typed_transactions(
    indexer_node: CkbNode, rich_node: CkbNode
) -> Tuple[str, Dict[str, TxIoRecord]]:
    """Seed 3 distinct blocks with overlapping `args` (`0x02`, `0x02aa`, `0xaa02bb`)."""
    client = indexer_node.getClient()
    ctx = discover_dev_context(client)
    contract = deploy_always_success(
        client, ctx.account1_cell, ctx, private_key=ACCOUNT_PRIVATE_1
    )
    deps = [ctx.secp256k1_dep_group, contract.cell_dep]
    tx_specs = [
        ("exact_02", "0x02", "0x0101", 150),
        ("prefix_02aa", "0x02aa", "0x0202", 200),
        ("partial_aa02bb", "0xaa02bb", "0x0303", 250),
    ]
    funding = contract.change_cell
    records: Dict[str, TxIoRecord] = {}
    for label, type_args, data, cap_ckb in tx_specs:
        output_spec = OutputSpec(
            cap_ckb * SHANNON_PER_CKB,
            dict(ctx.account1_cell.lock),
            make_script(contract.type_hash, "type", type_args),
            data,
        )
        record, funding = _commit_single_typed_tx(client, funding, output_spec, deps)
        records[label] = record
    connect_and_sync_indexer_pair(indexer_node, rich_node)
    return contract.type_hash, records


def _assert_transactions_multiset(
    nodes: Sequence[CkbNode],
    codehash: str,
    search_mode: str,
    expected_records: Sequence[TxIoRecord],
) -> None:
    """Assert full `(tx_hash, block_number, io_type, io_index)` multiset on each node."""
    search_key = {
        "script": {"code_hash": codehash, "hash_type": "type", "args": "0x02"},
        "script_type": "type",
        "script_search_mode": search_mode,
    }
    expected_counter = Counter(expected_records)
    for node in nodes:
        resp = node.getClient().call_full(
            "get_transactions", [search_key, "asc", "0xff", None]
        )
        result = assert_jsonrpc_result(resp)
        actual_records = [
            (obj["tx_hash"], obj["block_number"], obj["io_type"], obj["io_index"])
            for obj in result["objects"]
        ]
        assert Counter(actual_records) == expected_counter, (
            f"get_transactions({search_mode}) mismatch on {node.rpcUrl}: "
            f"actual={actual_records}, expected={list(expected_records)}"
        )


class TestGetTransactions:  # pylint: disable=too-few-public-methods
    """Legacy `get_transactions` search-mode and filter rejection regression checks."""

    def test_get_transactions(
        self, get_transactions_pair: Tuple[CkbNode, CkbNode]
    ) -> None:
        indexer_node, rich_node = get_transactions_pair
        codehash, records = _seed_typed_transactions(indexer_node, rich_node)

        # exact matches only `0x02` on both backends
        _assert_transactions_multiset(
            get_transactions_pair,
            codehash,
            "exact",
            [records["exact_02"]],
        )
        # prefix matches `0x02` + `0x02aa` on both backends
        _assert_transactions_multiset(
            get_transactions_pair,
            codehash,
            "prefix",
            [records["exact_02"], records["prefix_02aa"]],
        )
        # partial matches `0x02` + `0x02aa` + `0xaa02bb` on RichIndexer
        _assert_transactions_multiset(
            (rich_node,),
            codehash,
            "partial",
            [records["exact_02"], records["prefix_02aa"], records["partial_aa02bb"]],
        )

        # filter.output_data is strictly rejected (-1200) by plain RocksDB Indexer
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
            err_resp = indexer_node.getClient().call_full(
                "get_transactions", [search_key, "asc", "0xff", None]
            )
            assert_jsonrpc_error(
                err_resp,
                -1200,
                "Invalid params doesn't support search_key.filter.output_data parameter",
            )
