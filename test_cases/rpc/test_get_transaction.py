"""Legacy `get_transaction` smoke suite decoupled onto `light_dev_node` (1 node, 15 blocks)."""

from typing import Iterator, List, Tuple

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
    mine_tx_to_state,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode


def _send_self_transfer(
    node: CkbNode,
    ctx: DevGenesisContext,
    input_cell: InputCell,
) -> str:
    """Submit a 140-CKB self-transfer built in pure Python (zero ckb-cli dependency)."""
    fee = 10_000
    transfer_cap = 140 * SHANNON_PER_CKB
    change_cap = input_cell.capacity - transfer_cap - fee
    tx = build_transfer_tx(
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
    return node.getClient().send_transaction(tx, "passthrough")


@pytest.fixture(scope="module", name="get_tx_env")
def fixture_get_tx_env(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[CkbNode, DevGenesisContext, List[InputCell]]]:
    """Single lightweight dev node with pre-split independent funding cells."""
    options = LightNodeOptions(
        name="rpc_get_transaction",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=True,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        client = node.getClient()
        ctx = discover_dev_context(client)
        fee = 10_000
        slice_cap = 1_000 * SHANNON_PER_CKB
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


class TestGetTransaction:
    """Legacy `get_transaction` regression checks migrated off heavy `node_fixture`."""

    def test_query_tx_only_commit_is_true(
        self, get_tx_env: Tuple[CkbNode, DevGenesisContext, List[InputCell]]
    ) -> None:
        """Verify `only_committed=True` vs `False` across pending, proposed, and committed.

        https://github.com/nervosnetwork/ckb/pull/3963
        """
        node, ctx, funding_cells = get_tx_env
        client = node.getClient()
        tx_hash = _send_self_transfer(node, ctx, funding_cells.pop(0))

        # pending tx
        response_enable_commit = client.get_transaction(tx_hash, None, True)
        response = client.get_transaction(tx_hash, None, False)
        assert response["tx_status"]["status"] == "pending"
        assert response_enable_commit["tx_status"]["status"] == "unknown"

        # proposed tx
        mine_tx_to_state(client, tx_hash, "proposed")
        response_enable_commit = client.get_transaction(tx_hash, None, True)
        response = client.get_transaction(tx_hash, None, False)
        assert response["tx_status"]["status"] == "proposed"
        assert response_enable_commit["tx_status"]["status"] == "unknown"

        # committed tx
        mine_tx_to_state(client, tx_hash, "committed")
        response_enable_commit = client.get_transaction(tx_hash, None, True)
        response = client.get_transaction(tx_hash, None, False)
        assert response_enable_commit["tx_status"]["status"] == "committed"
        assert response["tx_status"]["status"] == "committed"

    def test_query_tx_without_only_commit(
        self, get_tx_env: Tuple[CkbNode, DevGenesisContext, List[InputCell]]
    ) -> None:
        """Verify omitted `only_committed` defaults to `False`."""
        node, ctx, funding_cells = get_tx_env
        client = node.getClient()
        tx_hash = _send_self_transfer(node, ctx, funding_cells.pop(0))

        response_use_default = client.get_transaction(tx_hash)
        response = client.get_transaction(tx_hash, None, False)
        assert response["tx_status"]["status"] == "pending"
        assert response_use_default["tx_status"]["status"] == "pending"
        mine_tx_to_state(client, tx_hash, "committed")

    def test_tx_status_with_cell_base_tx(
        self, get_tx_env: Tuple[CkbNode, DevGenesisContext, List[InputCell]]
    ) -> None:
        """Verify cellbase tx status includes tip block_number and block_hash.

        https://github.com/nervosnetwork/ckb/pull/4283
        """
        node, _, _ = get_tx_env
        client = node.getClient()
        tip_number = client.get_tip_block_number()
        block = client.get_block_by_number(hex(tip_number))
        tx = client.get_transaction(block["transactions"][0]["hash"])
        assert tx["tx_status"]["block_number"] == hex(tip_number)
        assert tx["tx_status"]["block_hash"] == block["header"]["hash"]

    def test_tx_status_normal_tx(
        self, get_tx_env: Tuple[CkbNode, DevGenesisContext, List[InputCell]]
    ) -> None:
        """Verify committed normal tx status matches canonical block hash."""
        node, ctx, funding_cells = get_tx_env
        client = node.getClient()
        tx_hash = _send_self_transfer(node, ctx, funding_cells.pop(0))

        response_use_default = client.get_transaction(tx_hash)
        response = client.get_transaction(tx_hash, None, False)
        assert response["tx_status"]["status"] == "pending"
        assert response_use_default["tx_status"]["status"] == "pending"
        mine_tx_to_state(client, tx_hash, "committed")
        tx = client.get_transaction(tx_hash)
        block_hash = client.get_block_hash(tx["tx_status"]["block_number"])
        assert block_hash == tx["tx_status"]["block_hash"]
