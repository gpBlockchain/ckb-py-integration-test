"""Legacy multi-listen TCP/WS regression (#4889) decoupled onto `light_dev_node`.

Full `[network].listen_addresses` and `reuse_tcp_with_ws` matrix coverage
(including `false` contrast and port-conflict startup failure) lives in
`test_cases/net_v2/test_net_rpc_and_node_configs.py` (`NET-CFG-06`).
"""

import pytest

from framework.light_fixture import LightNodeOptions, find_free_port, light_dev_node


class TestListenAddress:  # pylint: disable=too-few-public-methods
    """Smoke check for multi-TCP `listen_addresses` with `reuse_tcp_with_ws`."""

    def test_listen_address(self, request: pytest.FixtureRequest) -> None:
        """Verify two TCP listen addresses with `reuse_tcp_with_ws=true` expose 4 addresses.

        Regression reference: fix multi-listen with tcp bind (#4889).
        """
        port_a = find_free_port("127.0.0.1")
        port_b = find_free_port("127.0.0.1")
        while port_b == port_a:
            port_b = find_free_port("127.0.0.1")

        options = LightNodeOptions(
            name="config_listen_address",
            premine_blocks=0,
            p2p_port=port_a,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_listen_addresses": [
                    f"/ip4/0.0.0.0/tcp/{port_a}",
                    f"/ip4/0.0.0.0/tcp/{port_b}",
                ],
                "ckb_network_reuse_tcp_with_ws": "true",
            },
        )
        with light_dev_node(
            options=options, keep_logs_on_error=True, request=request
        ) as node:
            local_node_info = node.getClient().local_node_info()
            assert len(local_node_info["addresses"]) == 4
