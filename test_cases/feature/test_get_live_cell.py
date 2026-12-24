"""Feature `get_live_cell` lifecycle regression tests on `light_dev_node`."""

from typing import Any, Dict, Iterator, List, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
    make_output_cell_input,
    mine_block,
    mine_tx_to_state,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode

LiveCellEnv = Tuple[CkbNode, DevGenesisContext, List[InputCell]]


def _build_self_transfer(
    ctx: DevGenesisContext,
    input_cell: InputCell,
    transfer_ckb: int,
    fee: int,
) -> Dict[str, Any]:
    transfer_cap = transfer_ckb * SHANNON_PER_CKB
    change_cap = input_cell.capacity - transfer_cap - fee
    return build_transfer_tx(
        TxBuildParams(
            inputs=[input_cell],
            fee=fee,
            outputs=[
                OutputSpec(transfer_cap, dict(input_cell.lock)),
                OutputSpec(change_cap, dict(input_cell.lock)),
            ],
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


@pytest.fixture(scope="module", name="live_cell_env")
def fixture_live_cell_env(request: pytest.FixtureRequest) -> Iterator[LiveCellEnv]:
    """Single lightweight dev node with 4 independent pre-split UTXOs (zero ckb-cli)."""
    options = LightNodeOptions(
        name="feature_get_live_cell",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        ckb_config_overrides={"ckb_tx_pool_max_tx_pool_size": "180_000"},
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        client = node.getClient()
        ctx = discover_dev_context(client)
        fee = 10_000
        slice_cap = 200_000 * SHANNON_PER_CKB
        slice_count = 4
        change_cap = ctx.account1_cell.capacity - slice_cap * slice_count - fee
        split_outputs = [
            OutputSpec(slice_cap, dict(ctx.account1_cell.lock))
            for _ in range(slice_count)
        ] + [OutputSpec(change_cap, dict(ctx.account1_cell.lock))]
        split_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[ctx.account1_cell],
                fee=fee,
                outputs=split_outputs,
                cell_deps=[ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        split_hash = client.send_transaction(split_tx, "passthrough")
        mine_tx_to_state(client, split_hash, "committed")
        funding_cells = [
            make_output_cell_input(split_tx, idx) for idx in range(slice_count)
        ]
        yield (node, ctx, funding_cells)


class TestGetLiveCell:
    """Feature tests for `get_live_cell` pool visibility and CKB #5269 `block_hash`."""

    def test_get_live_cell_with_unspend(self, live_cell_env: LiveCellEnv) -> None:
        """A chain cell spent only in the tx-pool remains live when pool is excluded."""
        node, ctx, funding_cells = live_cell_env
        client = node.getClient()
        tx = _build_self_transfer(ctx, funding_cells.pop(0), transfer_ckb=100, fee=1500)
        tx_hash = client.send_transaction(tx, "passthrough")

        transaction = client.get_transaction(tx_hash)
        prev_out = transaction["transaction"]["inputs"][0]["previous_output"]
        result = client.get_live_cell_with_include_tx_pool(
            prev_out["index"], prev_out["tx_hash"]
        )
        assert result["status"] == "live"

    def test_get_live_cell_with_spend(self, live_cell_env: LiveCellEnv) -> None:
        """A chain cell spent by a pending tx reports unknown when `include_tx_pool=True`."""
        node, ctx, funding_cells = live_cell_env
        client = node.getClient()
        father_tx = _build_self_transfer(
            ctx, funding_cells.pop(0), transfer_ckb=100_000, fee=10_000
        )
        father_tx_hash = client.send_transaction(father_tx, "passthrough")
        father_out_cell = make_output_cell_input(father_tx, 0)
        father_prev = father_tx["inputs"][0]["previous_output"]

        for idx in range(3):
            fee = 10_000 + idx * 5_000
            child_tx = build_transfer_tx(
                TxBuildParams(
                    inputs=[father_out_cell],
                    fee=fee,
                    outputs=[
                        OutputSpec(
                            father_out_cell.capacity - fee,
                            dict(father_out_cell.lock),
                        )
                    ],
                    cell_deps=[ctx.secp256k1_dep_group],
                    private_key=ACCOUNT_PRIVATE_1,
                )
            )
            client.test_tx_pool_accept(child_tx, "passthrough")
            client.send_transaction(child_tx, "passthrough")
            transaction = client.get_transaction(father_tx_hash)
            prev_out = transaction["transaction"]["inputs"][0]["previous_output"]
            assert prev_out == father_prev
            result = client.get_live_cell_with_include_tx_pool(
                prev_out["index"],
                prev_out["tx_hash"],
                include_tx_pool=True,
            )
            assert result["status"] == "unknown"
            assert result["block_hash"] is None

    def test_get_live_cell_block_hash(self, live_cell_env: LiveCellEnv) -> None:
        """Verify CKB #5269 `block_hash` semantics across a cell lifecycle."""
        node, ctx, funding_cells = live_cell_env
        client = node.getClient()
        tx = _build_self_transfer(ctx, funding_cells.pop(0), transfer_ckb=100, fee=1500)
        tx_hash = client.send_transaction(tx, "passthrough")
        transaction = client.get_transaction(tx_hash)
        previous_output = transaction["transaction"]["inputs"][0]["previous_output"]

        # TP-RPC-LIVE-CELL-001: a pool-only cell is unknown unless the pool is included.
        pending_output_without_pool = client.get_live_cell("0x0", tx_hash)
        assert pending_output_without_pool["status"] == "unknown"
        assert pending_output_without_pool["cell"] is None
        assert pending_output_without_pool["block_hash"] is None

        # TP-RPC-LIVE-CELL-002: an uncommitted live cell has no containing block.
        pending_output = client.get_live_cell_with_include_tx_pool(
            "0x0", tx_hash, include_tx_pool=True
        )
        assert pending_output["status"] == "live"
        assert pending_output["cell"] is not None
        assert pending_output["block_hash"] is None

        # TP-RPC-LIVE-CELL-003: a committed live cell reports its creation block.
        committed = mine_tx_to_state(client, tx_hash, "committed")
        creation_block_hash = committed["tx_status"]["block_hash"]
        committed_output = client.get_live_cell("0x0", tx_hash)
        assert committed_output["status"] == "live"
        assert committed_output["cell"] is not None
        assert committed_output["block_hash"] == creation_block_hash

        # TP-RPC-LIVE-CELL-004: omitting cell data must not omit block_hash.
        committed_output_without_data = client.get_live_cell(
            "0x0", tx_hash, with_data=False
        )
        assert committed_output_without_data["status"] == "live"
        assert committed_output_without_data["cell"] is not None
        assert committed_output_without_data["cell"]["data"] is None
        assert committed_output_without_data["block_hash"] == creation_block_hash

        # The returned hash remains the creation block after the chain tip advances.
        mine_block(client)
        assert client.get_tip_header()["hash"] != creation_block_hash
        assert client.get_live_cell("0x0", tx_hash)["block_hash"] == creation_block_hash

        # TP-RPC-LIVE-CELL-005: spent and nonexistent cells have no block_hash.
        spent_input = client.get_live_cell(
            previous_output["index"], previous_output["tx_hash"]
        )
        assert spent_input["status"] == "unknown"
        assert spent_input["cell"] is None
        assert spent_input["block_hash"] is None

        unknown_output = client.get_live_cell("0xffff", tx_hash)
        assert unknown_output["status"] == "unknown"
        assert unknown_output["cell"] is None
        assert unknown_output["block_hash"] is None
