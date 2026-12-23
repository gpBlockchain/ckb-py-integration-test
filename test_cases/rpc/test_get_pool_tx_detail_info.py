"""Legacy `get_pool_tx_detail_info` smoke test decoupled onto `light_dev_node`."""

from typing import Iterator

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode


@pytest.fixture(scope="module", name="pool_detail_node")
def fixture_pool_detail_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Single lightweight dev node pre-mined to 15 blocks (replaces 4-node 1,100-block fixture)."""
    options = LightNodeOptions(
        name="rpc_pool_tx_detail",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=True,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


class TestGetPoolTxDetailInfo:
    """Smoke check for `get_pool_tx_detail_info` immediately after submission."""

    def test_get_pooltx_info(self, pool_detail_node: CkbNode) -> None:
        client = pool_detail_node.getClient()
        ctx = discover_dev_context(client)
        fee = 10_000
        transfer_cap = 140 * SHANNON_PER_CKB
        change_cap = ctx.account1_cell.capacity - transfer_cap - fee
        tx = build_transfer_tx(
            TxBuildParams(
                inputs=[ctx.account1_cell],
                fee=fee,
                outputs=[
                    OutputSpec(transfer_cap, dict(ctx.account1_cell.lock)),
                    OutputSpec(change_cap, dict(ctx.account1_cell.lock)),
                ],
                cell_deps=[ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        tx_hash = client.send_transaction(tx, "passthrough")
        pooltx_info = client.get_pool_tx_detail_info(tx_hash)
        assert pooltx_info["entry_status"] == "pending"
