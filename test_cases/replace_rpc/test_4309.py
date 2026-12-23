"""Legacy HTTP GET 405 regression (#4309) decoupled onto `light_dev_node`.

Full 10-method Net RPC protocol framing and HTTP method rejection coverage lives
in `test_cases/net_v2/test_net_params_and_protocol.py` (`NET-IN-01`).
"""

from typing import Iterator

import pytest
import requests

from framework.light_fixture import LightNodeOptions, light_dev_node
from framework.test_node import CkbNode


@pytest.fixture(scope="module", name="rpc_4309_node")
def fixture_rpc_4309_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Single 0-block lightweight dev node with dynamic ports."""
    options = LightNodeOptions(
        name="replace_rpc_4309",
        premine_blocks=0,
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


class Test4309:  # pylint: disable=too-few-public-methods
    """Smoke check for HTTP GET rejection on JSON-RPC endpoint (#4309)."""

    def test_4309(self, rpc_4309_node: CkbNode) -> None:
        """https://github.com/nervosnetwork/ckb/issues/4309"""
        payload = '{"id": 42, "jsonrpc": "2.0", "method": "sync_state", "params": []}'
        resp = requests.get(
            rpc_4309_node.rpcUrl,
            headers={"Content-Type": "application/json"},
            data=payload,
            timeout=5,
        )
        assert resp.status_code == 405
        assert (
            "Used HTTP Method is not allowed. POST or OPTIONS is required" in resp.text
        )
