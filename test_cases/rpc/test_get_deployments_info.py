"""Legacy `get_deployments_info` smoke test decoupled onto `light_dev_node`."""

from typing import Iterator

import pytest

from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import assert_wire_hex_uint


@pytest.fixture(scope="module", name="deployments_node")
def fixture_deployments_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Single lightweight dev node (replaces 4-node 1,100-block `node_fixture`)."""
    options = LightNodeOptions(
        name="rpc_get_deployments_info",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


class TestGetDeploymentsInfo:
    """Legacy `get_deployments_info` regression check migrated off heavy `node_fixture`."""

    def test_threshold_is_hex(self, deployments_node: CkbNode) -> None:
        """Verify light_client deployment threshold denom/numer are strict hex uints (3/4).

        https://github.com/nervosnetwork/ckb/pull/3980/files
        """
        deployments_info = deployments_node.getClient().get_deployments_info()
        threshold = deployments_info["deployments"]["light_client"]["threshold"]
        assert assert_wire_hex_uint(threshold["denom"], "threshold.denom") == 4
        assert assert_wire_hex_uint(threshold["numer"], "threshold.numer") == 3
