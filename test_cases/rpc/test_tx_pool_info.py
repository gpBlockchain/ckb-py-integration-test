"""Legacy `tx_pool_info` smoke test decoupled onto `light_dev_node` (1 node, 15 blocks)."""

from typing import Iterator

import pytest

from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode


@pytest.fixture(scope="module", name="pool_info_node")
def fixture_pool_info_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Single lightweight dev node pre-mined to 15 blocks (replaces 2-node 1,100-block fixture)."""
    options = LightNodeOptions(
        name="rpc_tx_pool_info",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=True,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


class TestTxPoolInfo:
    """Smoke check for `tx_pool_info` on an idle single dev node."""

    def test_tx_pool_info(self, pool_info_node: CkbNode) -> None:
        pool_info = pool_info_node.getClient().tx_pool_info()
        assert pool_info["verify_queue_size"] == "0x0"
