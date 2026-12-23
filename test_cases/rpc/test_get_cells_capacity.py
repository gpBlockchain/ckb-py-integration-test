"""Legacy `get_cells_capacity` filter-mode suite decoupled onto lightweight dual nodes.

Replaces the legacy 2-node 1,100-block `node_fixture.get_cluster_indexer` and
`ckb-cli` contract helpers with isolated 15-block `indexer_light_node` backends
and pure-Python transaction construction, fixes `FIND-IDX-15`, and reconciles
distinct capacities, full out-point sets, and tip anchors on both backends.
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
class _SeededCapCell:
    """Metadata for a capacity-distinguishable seeded cell."""

    tx_hash: str
    index: int
    output_data: str
    capacity: int

    def out_point_key(self) -> Tuple[str, str]:
        return (self.tx_hash, hex(self.index))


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


def _seed_typed_cells(
    indexer_node: CkbNode, rich_node: CkbNode
) -> Tuple[str, Dict[str, _SeededCapCell]]:
    """Deploy `always_success` (TYPE_ID) and commit distinct-capacity typed cells."""
    client = indexer_node.getClient()
    ctx = discover_dev_context(client)
    contract = deploy_always_success(
        client, ctx.account1_cell, ctx, private_key=ACCOUNT_PRIVATE_1
    )
    type_script = make_script(contract.type_hash, "type", "0x02")
    # Distinct capacities ensure every filter mode sums to a unique Shannon total.
    specs: List[Tuple[str, str, int]] = [
        ("d0101", "0x0101", 150),
        ("d0199", "0x0199", 210),
        ("d0202", "0x0202", 260),
        ("d0303", "0x0303", 320),
        ("dff_tail", "0xffff00000000ffff", 410),
    ]
    outputs = [
        OutputSpec(
            cap_ckb * SHANNON_PER_CKB,
            dict(ctx.account1_cell.lock),
            type_script,
            data,
        )
        for _, data, cap_ckb in specs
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
    mine_tx_to_state(client, tx_hash, "committed")
    connect_and_sync_indexer_pair(indexer_node, rich_node)

    seeded = {
        label: _SeededCapCell(
            tx_hash=tx_hash,
            index=idx,
            output_data=data,
            capacity=cap_ckb * SHANNON_PER_CKB,
        )
        for idx, (label, data, cap_ckb) in enumerate(specs)
    }
    return contract.type_hash, seeded


def _assert_capacity_parity(
    nodes: Tuple[CkbNode, CkbNode],
    search_key: Dict[str, Any],
    expected_cells: Sequence[_SeededCapCell],
) -> None:
    """Assert `get_cells`, `get_cells_capacity`, and tip anchors match on both backends."""
    expected_ops = {cell.out_point_key() for cell in expected_cells}
    expected_data = {cell.out_point_key(): cell.output_data for cell in expected_cells}
    expected_total = sum(cell.capacity for cell in expected_cells)

    for node in nodes:
        client = node.getClient()
        tip_header = client.get_tip_header()
        cells_ret = assert_jsonrpc_result(
            client.call_full("get_cells", [search_key, "asc", "0xff", None])
        )
        actual_ops = [
            (obj["out_point"]["tx_hash"], obj["out_point"]["index"])
            for obj in cells_ret["objects"]
        ]
        assert len(actual_ops) == len(
            set(actual_ops)
        ), f"Duplicate cells returned on {node.rpcUrl}: {actual_ops}"
        assert set(actual_ops) == expected_ops
        for obj in cells_ret["objects"]:
            op_key = (obj["out_point"]["tx_hash"], obj["out_point"]["index"])
            assert obj["output_data"] == expected_data[op_key]

        cap_ret = assert_jsonrpc_result(
            client.call_full("get_cells_capacity", [search_key])
        )
        assert int(cap_ret["capacity"], 16) == expected_total
        assert (
            sum(int(obj["output"]["capacity"], 16) for obj in cells_ret["objects"])
            == expected_total
        )
        assert cap_ret["block_number"] == tip_header["number"]
        assert cap_ret["block_hash"] == tip_header["hash"]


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
        codehash, seeded = _seed_typed_cells(indexer_node, rich_node)

        # prefix "0x01" aggregates two distinct cells (150 + 210 = 360 CKB)
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x01", "prefix"),
            [seeded["d0101"], seeded["d0199"]],
        )
        # prefix "0x02" hits only d0202 (260 CKB)
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x02", "prefix"),
            [seeded["d0202"]],
        )
        # exact "0x0303" hits only d0303 (320 CKB)
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x0303", "exact"),
            [seeded["d0303"]],
        )
        # partial "0x00000000ffff" hits only dff_tail (410 CKB)
        _assert_capacity_parity(
            get_cells_capacity_pair,
            _make_search_key(codehash, "0x00000000ffff", "partial"),
            [seeded["dff_tail"]],
        )

        # script_search_mode: partial is rejected (-1200) by plain RocksDB Indexer
        partial_key = _make_search_key(codehash, "0x00000000ffff", "partial")
        partial_key["script_search_mode"] = "partial"
        err_resp = indexer_node.getClient().call_full(
            "get_cells_capacity", [partial_key]
        )
        assert_jsonrpc_error(
            err_resp,
            -1200,
            "CKB indexer doesn't support search_key.script_search_mode "
            "partial search mode",
        )
